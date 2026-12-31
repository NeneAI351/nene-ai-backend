"""Four-day cloud recovery for explicitly verified downloads.

Default OFF. Only new, complete, owner-scoped photos and full videos. Never
charges a wallet, deletes a phone file or calls generation providers.
"""
from __future__ import annotations
import asyncio, logging, os, re, uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from botocore.exceptions import ClientError
import database, media_storage
from auth import get_authenticated_user_id
from rate_limits import enforce_rate_limit

router=APIRouter(prefix="/api/storage",tags=["media-retention"])
log=logging.getLogger("nene-ai.retention")
POLICY="download-only-4d-v1"
Kind=Literal["video","photo","story"]
SHA=re.compile(r"^[a-f0-9]{64}$")
_ready=False
# The production feature is explicitly prospective; an erroneous older
# cutover cannot make historical productions eligible.
PRODUCTION_MIN_CUTOVER=datetime(2026,12,31,1,20,tzinfo=timezone.utc)

def cutoff():
    try:
        value=datetime.fromisoformat(os.getenv("NENE_MEDIA_RETENTION_CUTOVER_UTC","").replace("Z","+00:00"))
        return value.astimezone(timezone.utc) if value.tzinfo else None
    except (TypeError,ValueError):return None

def environment():
    value=os.getenv("NENE_ENV","").strip().lower()
    if value:return value
    # Hosted legacy configuration is production only for the two existing
    # NENE AI runtime services. Never change global environment settings.
    if os.getenv("RENDER_SERVICE_ID") in ("srv-daffnvdg1s2s73eclr9g","srv-dbj24t67bikc73e76i60"):
        return "production"
    return ""

def pilot_owner():
    try:return str(uuid.UUID(os.getenv("NENE_MEDIA_RETENTION_PILOT_OWNER_ID","")))
    except (ValueError,AttributeError,TypeError):return None

def configured():
    start=cutoff()
    if os.getenv("NENE_MEDIA_RETENTION_ENABLED","").lower()!="true" or not start or not database.database_configured():
        return False
    if environment()=="staging":return True
    if environment()!="production" or start<PRODUCTION_MIN_CUTOVER:return False
    mode=os.getenv("NENE_MEDIA_RETENTION_PRODUCTION_MODE","").lower()
    # Default OFF, and a valid exact owner is mandatory for the initial pilot.
    return mode=="all" or (mode=="pilot" and bool(pilot_owner()))

def enabled():return configured() and _ready

def allowed_owner(owner):
    if not enabled():return False
    if environment()=="staging":return True
    if os.getenv("NENE_MEDIA_RETENTION_PRODUCTION_MODE","").lower()=="all":return True
    return str(owner)==pilot_owner()

def cleanup_enabled():
    return enabled() and os.getenv("NENE_MEDIA_RETENTION_CLEANUP_ENABLED","").lower()=="true"

SCHEMA="""
CREATE TABLE IF NOT EXISTS media_retention_intents(
 user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 kind TEXT NOT NULL CHECK(kind IN ('video','photo','story')),
 creation_id UUID NOT NULL,
 object_key TEXT NOT NULL UNIQUE,
 size_bytes BIGINT NOT NULL CHECK(size_bytes>0),
 sha256 TEXT NOT NULL CHECK(sha256 ~ '^[a-f0-9]{64}$'),
 etag TEXT NOT NULL CHECK(length(etag)>0),
 confirmed_at TIMESTAMPTZ NOT NULL,
 delete_after TIMESTAMPTZ NOT NULL CHECK(delete_after=confirmed_at+INTERVAL '96 hours'),
 state TEXT NOT NULL CHECK(state IN ('scheduled','cancelled','deleting','purged','blocked')),
 hold_until TIMESTAMPTZ,
 PRIMARY KEY(user_id,kind,creation_id)
);
CREATE TABLE IF NOT EXISTS media_retention_receipts(
 id UUID PRIMARY KEY,user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 kind TEXT NOT NULL CHECK(kind IN ('video','photo','story')),creation_id UUID NOT NULL,
 FOREIGN KEY(user_id,kind,creation_id) REFERENCES media_retention_intents(user_id,kind,creation_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS media_retention_due_idx ON media_retention_intents(delete_after) WHERE state IN ('scheduled','deleting');
ALTER TABLE media_retention_intents ENABLE ROW LEVEL SECURITY;
ALTER TABLE media_retention_receipts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON media_retention_intents,media_retention_receipts FROM PUBLIC;
DO $$ BEGIN
 IF EXISTS(SELECT 1 FROM pg_roles WHERE rolname='anon') THEN
  REVOKE ALL ON media_retention_intents,media_retention_receipts FROM anon;
 END IF;
 IF EXISTS(SELECT 1 FROM pg_roles WHERE rolname='authenticated') THEN
  REVOKE ALL ON media_retention_intents,media_retention_receipts FROM authenticated;
 END IF;
END $$;
"""

async def load_existing_schema():
    """Runtime role checks only; never run DDL when migrations are disabled."""
    global _ready
    _ready=False
    if database._pool is None:return
    try:
        row=await database.fetch_one("""
          SELECT coalesce(has_table_privilege(current_user,to_regclass('public.media_retention_intents'),'SELECT'),false)
             AND coalesce(has_table_privilege(current_user,to_regclass('public.media_retention_intents'),'INSERT'),false)
             AND coalesce(has_table_privilege(current_user,to_regclass('public.media_retention_intents'),'UPDATE'),false)
             AND coalesce(has_table_privilege(current_user,to_regclass('public.media_retention_receipts'),'SELECT'),false)
             AND coalesce(has_table_privilege(current_user,to_regclass('public.media_retention_receipts'),'INSERT'),false)
             AND EXISTS(SELECT 1 FROM pg_class WHERE oid=to_regclass('public.media_retention_intents') AND relrowsecurity)
             AND EXISTS(SELECT 1 FROM pg_class WHERE oid=to_regclass('public.media_retention_receipts') AND relrowsecurity)
             AS present
        """)
        _ready=bool(row and row["present"])
        log.info("Media recovery state: schema_ready=%s scheduling=%s cleanup=%s",_ready,enabled(),cleanup_enabled())
    except Exception:
        log.warning("Media recovery schema check deferred; scheduling and removal remain disabled.")


async def initialize_schema():
    global _ready
    if database._pool is None:return
    if not configured():
        # Disabling new schedules/removal must NOT hide records of already
        # expired creations or allow them to become new generation inputs.
        r=await database.fetch_one("SELECT to_regclass('public.media_retention_intents') IS NOT NULL AND to_regclass('public.media_retention_receipts') IS NOT NULL AS present")
        _ready=bool(r and r["present"])
        return
    # API and worker may start simultaneously, so serialize schema setup.
    async with database._pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('nene-media-retention-schema-v1',0))")
            await conn.execute(SCHEMA)
    _ready=True

@dataclass(frozen=True)
class Asset:
    owner:str;kind:str;id:str;key:str;created:datetime;completed:datetime

def uuid_string(value):return str(uuid.UUID(str(value)))

async def lookup(conn,owner,kind,cid):
    if kind=="video":
        query="""SELECT result->>'object_key' AS key,created_at AS created,completed_at AS completed
                  FROM generations WHERE id=%s AND user_id=%s AND status='succeeded'
                  AND generation_type IN ('text-to-video','image-to-video','audio-to-video','lip-sync')
                  AND (result->>'removed_from_library') IS DISTINCT FROM 'true'"""
    elif kind=="photo":
        query="""SELECT q.result_key AS key,q.expires_at-INTERVAL '15 minutes' AS created,l.created_at AS completed
                  FROM photo_design_quotes q JOIN credit_ledger l ON l.user_id=q.user_id
                  AND l.operation_key='photo-design:'||q.id::text AND l.entry_type='photo_design_charge'
                  WHERE q.id=%s AND q.user_id=%s AND q.result_key IS NOT NULL"""
    elif kind=="story":
        query="""SELECT s.final_object_key AS key,s.created_at AS created,j.updated_at AS completed
                  FROM story_projects s JOIN story_assembly_jobs j ON j.story_id=s.id AND j.user_id=s.user_id
                  AND j.status='succeeded' AND j.output_object_key=s.final_object_key
                  WHERE s.id=%s AND s.user_id=%s AND s.status='completed' ORDER BY j.updated_at DESC LIMIT 1"""
    else:return None
    r=await (await conn.execute(query,(cid,owner))).fetchone()
    if not r or not r["key"] or not r["created"] or not r["completed"]:return None
    try:
        prefix,mid,end=r["key"].split("/")
        if kind in ("video","story"):
            if prefix!="generations" or uuid_string(mid)!=mid or end!="video.mp4" or (kind=="video" and mid!=cid):return None
        else:
            aid,ext=end.rsplit(".",1)
            if prefix!="source-images" or mid!=owner or uuid_string(aid)!=aid or ext not in ("jpg","png","webp"):return None
    except (ValueError,AttributeError,TypeError):return None
    return Asset(owner,kind,cid,r["key"],r["created"],r["completed"])

def eligible(a):
    start=cutoff()
    return bool(a and start and a.created>=start and a.completed>=a.created)

def metadata(key):
    """Trusted server upload digest, byte size and ETag. Missing fields fail closed."""
    cfg=media_storage._storage_config()
    try:
        r=media_storage._client().head_object(Bucket=cfg["bucket"],Key=key)
    except ClientError as e:
        if e.response.get("ResponseMetadata",{}).get("HTTPStatusCode")==404 or e.response.get("Error",{}).get("Code") in {"NoSuchKey","NotFound","404"}:return None
        raise
    size=r.get("ContentLength"); digest=(r.get("Metadata") or {}).get("sha256","");etag=r.get("ETag","")
    if type(size) is not int or not 0<size<=media_storage.MAX_VIDEO_BYTES or not SHA.fullmatch(digest) or not isinstance(etag,str) or not etag:
        return False
    return size,digest,etag

async def owner_fence(conn,owner,exclusive=False):
    fn="pg_try_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
    r=await (await conn.execute("SELECT "+fn+"(hashtextextended(%s,0)) AS locked",("account-lifecycle:"+owner,))).fetchone()
    if exclusive and not r["locked"]:return False
    account=await (await conn.execute("SELECT status FROM users WHERE id=%s",(owner,))).fetchone()
    return bool(account and account["status"]=="active")

async def protected(conn,a):
    # Paid backup is not active today. If a backup registry is installed in
    # future, STOP automatic removal until that writer shares the same fence.
    backup=await (await conn.execute("SELECT to_regclass('public.cloud_backup_items') IS NOT NULL AS present")).fetchone()
    if backup["present"]:return True
    # Reference checks are deliberately conservative. Retain even finished
    # dependent works, story scenes, character/profile references, or uncertain use.
    aid=a.key.split("/")[-1].rsplit(".",1)[0] if a.kind=="photo" else a.id
    r=await (await conn.execute("""SELECT EXISTS(
       SELECT 1 FROM story_scenes WHERE generation_id::text=%s OR result_object_key=%s
       UNION ALL SELECT 1 FROM generations WHERE request->>'source_image_id' IN (%s,%s) OR request->>'source_video_id' IN (%s,%s)
       UNION ALL SELECT 1 FROM story_projects WHERE final_generation_id::text=%s
         OR (final_object_key=%s AND id::text<>%s)
         OR strpos(character_lock::text,%s)>0 OR strpos(character_lock::text,%s)>0
       UNION ALL SELECT 1 FROM photo_design_quotes WHERE source_key=%s
       UNION ALL SELECT 1 FROM media_assets WHERE object_key=%s AND deleted_at IS NULL
       UNION ALL SELECT 1 FROM characters WHERE strpos(profile::text,%s)>0 OR strpos(profile::text,%s)>0 OR strpos(COALESCE(reference_asset_url,''),%s)>0
      ) AS protected""",(a.id,a.key,a.id,aid,a.id,aid,a.id,a.key,a.id,a.key,aid,a.key,a.key,a.key,aid,a.key))).fetchone()
    return bool(r["protected"])

class RequestAsset(BaseModel):
    model_config=ConfigDict(extra="forbid")
    kind:Kind
    creation_id:uuid.UUID

class Confirmation(RequestAsset):
    size:int=Field(gt=0,le=500*1024*1024,strict=True)
    sha256:str=Field(pattern=r"^[a-f0-9]{64}$")
    consent:Literal[True]
    policy_version:Literal["download-only-4d-v1"]
    download_receipt_id:uuid.UUID
    save_method:Literal["android_verified_download","user_reopened_download"]
    @field_validator("consent",mode="before")
    @classmethod
    def explicit(cls,value):
        if value is not True:raise ValueError("Explicit consent required")
        return value

async def state_for(owner,kind,cid,conn=None):
    if not _ready:return None
    q="SELECT state,delete_after FROM media_retention_intents WHERE user_id=%s AND kind=%s AND creation_id=%s"
    params=(owner,kind,cid)
    if conn is not None:return await (await conn.execute(q,params)).fetchone()
    return await database.fetch_one(q,params)

async def states_for(owner,kind,ids):
    if not _ready or not ids:return {}
    rows=await database.fetch_all("SELECT creation_id::text,state,delete_after FROM media_retention_intents WHERE user_id=%s AND kind=%s AND creation_id=ANY(%s::uuid[])",(owner,kind,list(ids)))
    return {r["creation_id"]:r for r in rows}

async def require_available(owner,kind,cid,conn=None):
    r=await state_for(owner,kind,cid,conn)
    if r and r["state"] in ("deleting","purged"):
        raise HTTPException(410,"Online recovery has ended. Use the copy saved on your device.")
    return r

async def can_reference(conn,owner,cid):
    """Called inside existing owner lifecycle lock before reserving credits."""
    r=await state_for(owner,"video",cid,conn)
    return not r or r["state"] not in ("deleting","purged")

def require_feature(owner):
    if not allowed_owner(owner):raise HTTPException(503,"Online recovery is not active. Your downloaded file is unchanged.")

@router.get("/status")
async def status(owner:str=Depends(get_authenticated_user_id)):
    return {"device_retention_enabled":allowed_owner(owner),"recovery_days":4,"cloud_backup_enabled":False}

@router.get("/eligible/{kind}/{creation_id}")
async def eligibility(kind:Kind,creation_id:uuid.UUID,request:Request,owner:str=Depends(get_authenticated_user_id)):
    if not allowed_owner(owner):return {"eligible":False}
    await enforce_rate_limit(request,bucket="device-only-eligible",limit=30,window_seconds=60)
    try:
        async with database._pool.connection() as conn:
            a=await lookup(conn,owner,kind,str(creation_id))
            if not eligible(a) or await protected(conn,a):return {"eligible":False}
            r=await state_for(owner,kind,str(creation_id),conn)
            if r and r["state"] in ("deleting","purged"):return {"eligible":False}
        return {"eligible":bool(await asyncio.to_thread(metadata,a.key))}
    except Exception:return {"eligible":False}

@router.post("/device-only")
async def schedule(body:Confirmation,request:Request,owner:str=Depends(get_authenticated_user_id)):
    require_feature(owner)
    await enforce_rate_limit(request,bucket="device-only-confirm",limit=20,window_seconds=60)
    cid=str(body.creation_id);receipt=str(body.download_receipt_id)
    async with database._pool.connection() as conn:
      async with conn.transaction():
        if not await owner_fence(conn,owner):raise HTTPException(403,"Account is not active.")
        # Serialize schedules/cancellations for one account, while holding worker fence.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",("retention-intents:"+owner,))
        a=await lookup(conn,owner,body.kind,cid)
        if not eligible(a) or await protected(conn,a):raise HTTPException(409,"This creation is protected from automatic removal.")
        try:meta=await asyncio.to_thread(metadata,a.key)
        except Exception:meta=None
        if not meta or meta[:2]!=(body.size,body.sha256):raise HTTPException(409,"The verified download did not match the complete cloud file.")
        previous=await (await conn.execute("SELECT * FROM media_retention_intents WHERE user_id=%s AND kind=%s AND creation_id=%s FOR UPDATE",(owner,a.kind,cid))).fetchone()
        used=await (await conn.execute("SELECT user_id::text,kind,creation_id::text FROM media_retention_receipts WHERE id=%s",(receipt,))).fetchone()
        if used and (used["user_id"],used["kind"],used["creation_id"])!=(owner,a.kind,cid):raise HTTPException(409,"This receipt belongs to a different creation.")
        if previous:
            if (previous["object_key"],previous["size_bytes"],previous["sha256"],previous["etag"])!=(a.key,*meta):raise HTTPException(409,"Cloud file identity changed.")
            if previous["state"]=="scheduled":return {"state":"scheduled","delete_after":previous["delete_after"]}
            if previous["state"] in ("deleting","purged","blocked") or used:raise HTTPException(409,"This recovery window cannot be started again.")
        r=await (await conn.execute("""INSERT INTO media_retention_intents(user_id,kind,creation_id,object_key,size_bytes,sha256,etag,confirmed_at,delete_after,state)
          VALUES(%s,%s,%s,%s,%s,%s,%s,now(),now()+interval '96 hours','scheduled')
          ON CONFLICT(user_id,kind,creation_id) DO UPDATE SET confirmed_at=EXCLUDED.confirmed_at,delete_after=EXCLUDED.delete_after,state='scheduled',hold_until=NULL
          RETURNING state,delete_after""",(owner,a.kind,cid,a.key,*meta))).fetchone()
        await conn.execute("INSERT INTO media_retention_receipts(id,user_id,kind,creation_id) VALUES(%s,%s,%s,%s)",(receipt,owner,a.kind,cid))
        return r

@router.post("/cancel-expiry")
async def cancel(body:RequestAsset,request:Request,owner:str=Depends(get_authenticated_user_id)):
    if not _ready:return {"state":"not_scheduled"}
    await enforce_rate_limit(request,bucket="device-only-cancel",limit=20,window_seconds=60)
    async with database._pool.connection() as conn:
      async with conn.transaction():
        if not await owner_fence(conn,owner):raise HTTPException(403,"Account is not active.")
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",("retention-intents:"+owner,))
        r=await (await conn.execute("""UPDATE media_retention_intents SET state='cancelled'
          WHERE user_id=%s AND kind=%s AND creation_id=%s AND state IN ('scheduled','blocked') RETURNING state""",(owner,body.kind,str(body.creation_id)))).fetchone()
        return r or {"state":"not_scheduled"}

@router.get("/intents")
async def intents(owner:str=Depends(get_authenticated_user_id)):
    if not _ready:return {"items":[]}
    return {"items":await database.fetch_all("""SELECT kind,creation_id::text,state,delete_after
      FROM media_retention_intents WHERE user_id=%s ORDER BY confirmed_at DESC LIMIT 1000""",(owner,))}

def delete_exact(key):
    cfg=media_storage._storage_config()
    media_storage._client().delete_object(Bucket=cfg["bucket"],Key=key)
    return metadata(key) is None

async def validated(conn,r):
    a=await lookup(conn,r["user_id"],r["kind"],r["creation_id"])
    return a if (eligible(a) and a.key==r["object_key"] and not await protected(conn,a)) else None

async def process_one(owner,kind,cid,*,dry_run=True):
    if not cleanup_enabled() and not dry_run:return "disabled"
    if not allowed_owner(owner):return "disabled"
    params=(owner,kind,cid)
    async with database._pool.connection() as conn:
      async with conn.transaction():
        # Existing provider and assembly workers already hold the shared
        # account lifecycle lock across the upload. Cleanup takes it exclusively.
        if not await owner_fence(conn,owner,True):return "busy"
        r=await (await conn.execute("""SELECT *,user_id::text,creation_id::text,
          delete_after<=now() AND (hold_until IS NULL OR hold_until<=now()) AS due
          FROM media_retention_intents WHERE user_id=%s AND kind=%s AND creation_id=%s FOR UPDATE""",params)).fetchone()
        if not r or not r["due"] or r["state"] not in ("scheduled","deleting"):return "not_due"
        a=await validated(conn,r)
        if not a:
            if not dry_run and r["state"]=="scheduled":
                await conn.execute("UPDATE media_retention_intents SET state='blocked' WHERE user_id=%s AND kind=%s AND creation_id=%s",params)
            return "protected"
        v=await asyncio.to_thread(metadata,a.key)
        expected=(r["size_bytes"],r["sha256"],r["etag"])
        if r["state"]=="scheduled":
            if v!=expected:
                if not dry_run:await conn.execute("UPDATE media_retention_intents SET state='blocked' WHERE user_id=%s AND kind=%s AND creation_id=%s",params)
                return "integrity_blocked"
            if dry_run:return "would_purge"
            await conn.execute("UPDATE media_retention_intents SET state='deleting' WHERE user_id=%s AND kind=%s AND creation_id=%s",params)
        elif dry_run:return "claimed"
    # Commit durable claim first. All new dependent requests reject deleting/purged.
    async with database._pool.connection() as conn:
      async with conn.transaction():
        if not await owner_fence(conn,owner,True):return "busy"
        r=await (await conn.execute("""SELECT *,user_id::text,creation_id::text,delete_after<=now() AS due
          FROM media_retention_intents WHERE user_id=%s AND kind=%s AND creation_id=%s FOR UPDATE""",params)).fetchone()
        if not r or r["state"]!="deleting" or not r["due"]:return "not_due"
        a=await validated(conn,r)
        if not a:return "protected"
        v=await asyncio.to_thread(metadata,a.key)
        if v is not None:
            if v!=(r["size_bytes"],r["sha256"],r["etag"]):return "integrity_blocked"
            if not await asyncio.to_thread(delete_exact,a.key):return "retry"
        # Missing is reconciled only after a durable claim and exact identity checks.
        await conn.execute("UPDATE media_retention_intents SET state='purged' WHERE user_id=%s AND kind=%s AND creation_id=%s",params)
        return "purged"

async def cleanup_loop(stop):
    while not stop.is_set():
        if cleanup_enabled():
            try:
                rows=await database.fetch_all("""SELECT user_id::text,kind,creation_id::text FROM media_retention_intents
                 WHERE state IN ('scheduled','deleting') AND delete_after<=now() AND (hold_until IS NULL OR hold_until<=now())
                 AND (%s::uuid IS NULL OR user_id=%s::uuid)
                 ORDER BY delete_after LIMIT 10""",(pilot_owner() if environment()=="production" and os.getenv("NENE_MEDIA_RETENTION_PRODUCTION_MODE","").lower()=="pilot" else None,)*2)
                for r in rows:
                    try:await process_one(r["user_id"],r["kind"],r["creation_id"],dry_run=False)
                    except Exception:log.warning("Media recovery retry deferred.")
            except Exception:log.warning("Media recovery scan deferred.")
        try:await asyncio.wait_for(stop.wait(),timeout=60)
        except asyncio.TimeoutError:pass
