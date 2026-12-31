"""Staging-only retention integration tests on disposable CI PostgreSQL.

All storage clients are in-memory synthetic adapters. No service credentials.
"""
import asyncio, os, uuid
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse
from unittest.mock import AsyncMock
import pytest, pytest_asyncio
from fastapi import HTTPException
import database, story_store, photo_design, wallet_store, media_retention as m
from botocore.exceptions import ClientError

def uid():return str(uuid.uuid4())
H="a"*64
ET='"test-etag"'
SIZE=100
def proof(kind,cid,**args):
    return m.Confirmation(**({"kind":kind,"creation_id":cid,"size":SIZE,"sha256":H,"consent":True,"policy_version":m.POLICY,"download_receipt_id":uid(),"save_method":"android_verified_download"}|args))

@pytest_asyncio.fixture
async def ctx(monkeypatch):
    url=os.getenv("DATABASE_URL","")
    if not url or urlparse(url).hostname not in ("localhost","127.0.0.1"):
        pytest.skip("Requires disposable localhost PostgreSQL")
    if database._pool is None:await database.start_database()
    await database.initialize_schema()
    await wallet_store.initialize_wallet_schema()
    await story_store.initialize_story_schema()
    await photo_design.initialize_schema()
    monkeypatch.setenv("NENE_ENV","staging")
    monkeypatch.setenv("NENE_MEDIA_RETENTION_ENABLED","true")
    monkeypatch.setenv("NENE_MEDIA_RETENTION_CLEANUP_ENABLED","true")
    monkeypatch.setenv("NENE_MEDIA_RETENTION_CUTOVER_UTC",(datetime.now(timezone.utc)-timedelta(days=1)).isoformat())
    monkeypatch.setattr(m,"_ready",False)
    await m.initialize_schema()
    monkeypatch.setattr(m,"enforce_rate_limit",AsyncMock())
    objects={};removed=[]
    def meta(key):return objects.get(key)
    def delete(key):
        removed.append(key);objects.pop(key,None);return True
    monkeypatch.setattr(m,"metadata",meta)
    monkeypatch.setattr(m,"delete_exact",delete)
    owner,other=uid(),uid()
    for u in [owner,other]:await database.execute("INSERT INTO users(id) VALUES(%s)",(u,))
    async def video(kind="text-to-video",old=False):
        cid=uid();key=f"generations/{cid}/video.mp4";objects[key]=(SIZE,H,ET)
        created=datetime.now(timezone.utc)-timedelta(days=3 if old else 0)
        await database.execute("""INSERT INTO generations(id,user_id,provider,generation_type,status,request,result,created_at,completed_at)
          VALUES(%s,%s,'mock',%s,'succeeded','{}',jsonb_build_object('object_key',%s::text),%s,now())""",(cid,owner,kind,key,created))
        return cid,key
    yield owner,other,objects,removed,video

async def due(owner,kind,cid):
    await database.execute("""UPDATE media_retention_intents SET confirmed_at=now()-interval '96 hours',delete_after=now()
       WHERE user_id=%s AND kind=%s AND creation_id=%s""",(owner,kind,cid))

@pytest.mark.asyncio
async def test_exact_timing_replay_owner_and_legacy(ctx):
    u,v,objects,removed,video=ctx
    cid,key=await video();body=proof("video",cid)
    first=await m.schedule(body,None,u)
    assert first==await m.schedule(body,None,u)
    r=await database.fetch_one("SELECT confirmed_at,delete_after FROM media_retention_intents WHERE creation_id=%s",(cid,))
    assert r["delete_after"]-r["confirmed_at"]==timedelta(days=4)
    assert await m.process_one(u,"video",cid,dry_run=False)=="not_due"
    legacy,_=await video(old=True)
    partial,_=await video("ai-video-edit")
    for bad in [proof("video",legacy),proof("video",partial),proof("video",cid,size=99),proof("video",cid,sha256="b"*64)]:
        with pytest.raises(HTTPException):await m.schedule(bad,None,u)
    with pytest.raises(HTTPException):await m.schedule(body,None,v)
    assert key in objects and not removed

@pytest.mark.asyncio
async def test_new_dependency_blocks_cleanup_and_expired_reference_rejected(ctx):
    u,v,objects,removed,video=ctx
    cid,key=await video();await m.schedule(proof("video",cid),None,u)
    dep=uid()
    await database.execute("""INSERT INTO generations(id,user_id,provider,generation_type,status,request)
      VALUES(%s,%s,'mock','lip-sync','queued',jsonb_build_object('source_video_id',%s::text))""",(dep,u,cid))
    await due(u,"video",cid)
    assert await m.process_one(u,"video",cid,dry_run=False)=="protected"
    assert key in objects
    other,path=await video();await m.schedule(proof("video",other),None,u);await due(u,"video",other)
    assert await m.process_one(u,"video",other,dry_run=False)=="purged"
    assert path not in objects
    async with database._pool.connection() as conn:
        assert not await m.can_reference(conn,u,other)
    assert not await story_store.link_scene_generation(u,uid(),0,other)
    with pytest.raises(HTTPException) as e:await m.require_available(u,"video",other)
    assert e.value.status_code==410

@pytest.mark.asyncio
async def test_cancel_and_durable_interruption(ctx,monkeypatch):
    u,v,objects,removed,video=ctx
    cid,key=await video();p=proof("video",cid);await m.schedule(p,None,u)
    assert (await m.cancel(m.RequestAsset(kind="video",creation_id=cid),None,u))["state"]=="cancelled"
    with pytest.raises(HTTPException):await m.schedule(p,None,u)
    await m.schedule(proof("video",cid),None,u);await due(u,"video",cid)
    original=m.delete_exact
    def interrupt(k):
        original(k);raise RuntimeError("simulated failure after remove")
    monkeypatch.setattr(m,"delete_exact",interrupt)
    with pytest.raises(RuntimeError):await m.process_one(u,"video",cid,dry_run=False)
    assert (await m.state_for(u,"video",cid))["state"]=="deleting"
    monkeypatch.setattr(m,"delete_exact",original)
    assert await m.process_one(u,"video",cid,dry_run=False)=="purged"
    assert await m.process_one(u,"video",cid,dry_run=False)=="not_due"
    assert removed==[key]

@pytest.mark.asyncio
async def test_new_photo_and_story_protected_old_and_dry_run(ctx):
    u,v,objects,removed,video=ctx
    cid=uid();key=f"source-images/{u}/{uid()}.png";objects[key]=(SIZE,H,ET)
    await database.execute("""INSERT INTO photo_design_quotes(id,user_id,source_key,prompt,credit_cost,result_key)
       VALUES(%s,%s,%s,'synthetic',30,%s)""",(cid,u,"source-test",key))
    await database.execute("""INSERT INTO credit_ledger(id,user_id,entry_type,amount,operation_key)
       VALUES(%s,%s,'photo_design_charge',-30,%s)""",(uid(),u,"photo-design:"+cid))
    assert (await m.schedule(proof("photo",cid),None,u))["state"]=="scheduled"
    await due(u,"photo",cid)
    assert await m.process_one(u,"photo",cid)=="would_purge"
    assert key in objects and not removed
    assert await m.process_one(u,"photo",cid,dry_run=False)=="purged"

    story,job=uid(),uid();path=f"generations/{job}/video.mp4";objects[path]=(SIZE,H,ET)
    await database.execute("""INSERT INTO story_projects(id,user_id,title,prompt,status,final_object_key)
      VALUES(%s,%s,'synthetic','synthetic','completed',%s)""",(story,u,path))
    await database.execute("""INSERT INTO story_assembly_jobs(id,story_id,user_id,status,idempotency_key,output_object_key)
      VALUES(%s,%s,%s,'succeeded',%s,%s)""",(job,story,u,uid(),path))
    assert (await m.schedule(proof("story",story),None,u))["state"]=="scheduled"
    await due(u,"story",story)
    assert await m.process_one(u,"story",story,dry_run=False)=="purged"
    assert removed==[key,path]

@pytest.mark.asyncio
async def test_shared_account_worker_fence_and_competing_cleanup(ctx):
    u,v,objects,removed,video=ctx
    cid,key=await video();await m.schedule(proof("video",cid),None,u);await due(u,"video",cid)
    async with database._pool.connection() as conn:
        async with conn.transaction():
            assert await m.owner_fence(conn,u)
            assert await m.process_one(u,"video",cid,dry_run=False)=="busy"
    results=await asyncio.gather(*(m.process_one(u,"video",cid,dry_run=False) for _ in range(2)))
    assert "purged" in results
    assert removed==[key]

def test_production_gate(monkeypatch):
    monkeypatch.delenv("NENE_MEDIA_RETENTION_PRODUCTION_MODE",raising=False)
    monkeypatch.setenv("NENE_ENV","production")
    monkeypatch.setenv("NENE_MEDIA_RETENTION_ENABLED","true")
    monkeypatch.setenv("NENE_MEDIA_RETENTION_CLEANUP_ENABLED","true")
    monkeypatch.setenv("NENE_MEDIA_RETENTION_CUTOVER_UTC","2026-12-31T00:00:00Z")
    assert not m.configured()
    assert not m.enabled() and not m.cleanup_enabled()


def test_production_activation_requires_explicit_scope_and_forward_cutover(monkeypatch):
    monkeypatch.setattr(m.database,"database_configured",lambda:True)
    monkeypatch.setattr(m,"_ready",True)
    monkeypatch.setenv("NENE_ENV","production")
    monkeypatch.setenv("NENE_MEDIA_RETENTION_ENABLED","true")
    monkeypatch.setenv("NENE_MEDIA_RETENTION_CUTOVER_UTC","2026-12-31T01:20:00Z")
    monkeypatch.delenv("NENE_MEDIA_RETENTION_PRODUCTION_MODE",raising=False)
    monkeypatch.delenv("NENE_MEDIA_RETENTION_PILOT_OWNER_ID",raising=False)
    monkeypatch.delenv("NENE_MEDIA_RETENTION_CLEANUP_ENABLED",raising=False)
    assert not m.enabled()
    monkeypatch.setenv("NENE_MEDIA_RETENTION_PRODUCTION_MODE","pilot")
    assert not m.enabled()
    owner=uid();other=uid()
    monkeypatch.setenv("NENE_MEDIA_RETENTION_PILOT_OWNER_ID",owner)
    assert m.enabled() and m.allowed_owner(owner) and not m.allowed_owner(other)
    assert not m.cleanup_enabled()
    monkeypatch.setenv("NENE_MEDIA_RETENTION_CLEANUP_ENABLED","true")
    assert m.cleanup_enabled()
    monkeypatch.setenv("NENE_MEDIA_RETENTION_CUTOVER_UTC","2026-12-30T23:59:59Z")
    assert not m.enabled()


@pytest.mark.asyncio
async def test_controlled_production_pilot_never_removes_other_accounts_or_when_paused(ctx,monkeypatch):
    u,v,objects,removed,video=ctx
    cid,key=await video()
    await m.schedule(proof("video",cid),None,u)
    await due(u,"video",cid)
    # Use a synthetic cutoff in the past only in disposable test database.
    monkeypatch.setattr(m,"PRODUCTION_MIN_CUTOVER",datetime.now(timezone.utc)-timedelta(days=2))
    monkeypatch.setenv("NENE_ENV","production")
    monkeypatch.setenv("NENE_MEDIA_RETENTION_PRODUCTION_MODE","pilot")
    monkeypatch.setenv("NENE_MEDIA_RETENTION_PILOT_OWNER_ID",v)
    assert (await m.status(u))["device_retention_enabled"] is False
    assert await m.process_one(u,"video",cid,dry_run=False)=="disabled"
    monkeypatch.setenv("NENE_MEDIA_RETENTION_PILOT_OWNER_ID",u)
    monkeypatch.setenv("NENE_MEDIA_RETENTION_CLEANUP_ENABLED","false")
    assert (await m.status(u))["device_retention_enabled"] is True
    assert await m.process_one(u,"video",cid,dry_run=False)=="disabled"
    assert await m.process_one(u,"video",cid,dry_run=True)=="would_purge"
    assert key in objects and not removed
    monkeypatch.setenv("NENE_MEDIA_RETENTION_CLEANUP_ENABLED","true")
    assert await m.process_one(u,"video",cid,dry_run=False)=="purged"
    # Disabling the feature and restarting does not lose expiry visibility.
    monkeypatch.setenv("NENE_MEDIA_RETENTION_ENABLED","false")
    monkeypatch.setattr(m,"_ready",False)
    await m.initialize_schema()
    assert m._ready and not m.enabled()
    assert (await m.state_for(u,"video",cid))["state"]=="purged"
    async with database._pool.connection() as conn:
        assert not await m.can_reference(conn,u,cid)


@pytest.mark.asyncio
async def test_separate_storage_migration_runtime_role_no_ddl(ctx,monkeypatch):
    u,v,objects,removed,video=ctx
    from pathlib import Path
    migration=Path("scripts/media_retention_schema.sql").read_text()
    # Test on the disposable DB only. Role has the production permission shape.
    await database.execute("""DO $$ BEGIN
        IF NOT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='nene_api') THEN CREATE ROLE nene_api NOLOGIN; END IF;
    END $$;""")
    await database.execute(migration)
    async with database._pool.connection() as conn:
      async with conn.transaction():
        await conn.execute("SET LOCAL ROLE nene_api")
        async def read(sql,params=()):
            return await (await conn.execute(sql,params)).fetchone()
        monkeypatch.setattr(database,"fetch_one",read)
        monkeypatch.setattr(m,"_ready",False)
        await m.load_existing_schema()
        assert m._ready
        assert (await read("SELECT count(*) AS n FROM media_retention_intents"))["n"]>=0
        assert (await read("SELECT NOT has_table_privilege(current_user,'public.media_retention_receipts','DELETE') AS restricted"))["restricted"]
