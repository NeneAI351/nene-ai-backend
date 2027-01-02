
def valid_output(owner,movie,fp,seconds):
    import uuid
    from movie_storage_s3 import output_prefix
    attempt=str(uuid.uuid4());digest='a'*64
    prefix=output_prefix(owner,movie,fp,attempt,digest)
    return {'version':1,'owner_id':owner,'movie_id':movie,'source_fingerprint':fp,'attempt':attempt,'sha256':digest,'size_bytes':1024,'duration_seconds':seconds,'video_frames':seconds*24,'chunks':[{'index':0,'offset':0,'length':1024,'sha256':digest,'key':prefix+'/chunk-000.bin'}]}

"""Disposable PostgreSQL test of actual Story reservations; no provider or payment calls."""
import os,asyncio
from decimal import Decimal
import pytest
if os.getenv('NENE_PRIVATE_MOVIE_TEST')!='1':pytest.skip('private movie runner only',allow_module_level=True)
import database,story_store,movie_studio as movie,generation_store,generation_worker
from test_generation_service_postgres import generation_service_db,_user_with_credits
def plan(key,minutes=10):
    return movie.PlanInput(title='Private movie test',story_prompt='A lantern in a safe fictional scene.',minutes=minutes,idempotency_key=key,scene_prompts=[f'Scene {i}' for i in range(minutes*2)])
async def wallet(owner):
    return await database.fetch_one('SELECT available_credits,reserved_credits,lifetime_consumed FROM wallets WHERE user_id=%s',(owner,))
async def setup(monkeypatch):
    for k,v in {'NENE_DURABLE_GENERATION_CREATE_ENABLED':'true','NENE_MAGIC_HOUR_VIDEO_ENABLED':'true','MAGIC_HOUR_API_KEY':'test-only','NENE_MAGIC_HOUR_CREDIT_USD':'0.0025','ALLOWED_MEDIA_HOSTS':'videos.magichour.ai'}.items():monkeypatch.setenv(k,v)
    await story_store.initialize_story_schema();await movie.initialize_schema()
async def settle(owner,failed_one=False):
    rows=await database.fetch_all("SELECT id::text FROM generations WHERE user_id=%s AND status='queued'",(owner,))
    for i,row in enumerate(rows):
        gid=row['id'];await generation_store.begin_submission(owner,gid)
        await generation_store.attach_provider_job(owner,gid,'magic-hour','fixture-'+gid)
        if failed_one and i==0:await generation_store.transition_generation(owner,gid,'failed',error={'code':'fixture_failure'})
        else:await generation_store.transition_generation(owner,gid,'succeeded',result={'object_key':f'generations/{gid}/video.mp4'})
        terminal=await generation_worker._load_generation(gid)
        await generation_worker._settle_terminal(terminal);await generation_worker._settle_terminal(terminal)
    return len(rows)
@pytest.mark.asyncio
async def test_parent_hour(generation_service_db,monkeypatch):
    await setup(monkeypatch);assert not movie.enabled()
    price=movie._price();owner=await _user_with_credits(str(price*120));other=await _user_with_credits('0')
    draft=await movie.create_plan(owner,plan('parent-hour',60))
    assert await movie.create_plan(owner,plan('parent-hour',60))==draft
    with pytest.raises(ValueError):await movie.create_plan(owner,plan('parent-hour',5))
    mid=draft['id'];assert (await wallet(owner))['available_credits']==price*120
    body=movie.ConfirmInput(quote_credits=draft['total_credits'],idempotency_key='confirm-hour')
    assert await movie.confirm(other,mid,body) is None
    confirmed,duplicate=await asyncio.gather(movie.confirm(owner,mid,body),movie.confirm(owner,mid,body))
    assert confirmed==duplicate and confirmed['status']=='queued'
    for c in range(12):
        await movie.advance_one();await movie.advance_one()
        rows=await database.fetch_all("SELECT id::text FROM generations WHERE user_id=%s",(owner,))
        assert len(rows)==10*(c+1)
        assert (await wallet(owner))['reserved_credits']==price*10
        if c==0:
            child=(await database.fetch_one("SELECT story_id::text FROM movie_studio_chapters WHERE movie_id=%s AND chapter_index=0",(mid,)))['story_id']
            assert not await story_store.delete_story(owner,child)
            assert await story_store.get_story(owner,child) is None
            with pytest.raises(ValueError):await story_store.generate_selected_scenes(owner,child,[{'scene_index':0,'credit_limit':price}])
            assert not await story_store.link_scene_generation(owner,child,0,rows[-1]['id'])
        assert await settle(owner)==10
        await movie.advance_one()
    row=await database.fetch_one('SELECT * FROM movie_studio_movies WHERE id=%s',(mid,))
    assert row['status']=='ready_for_assembly' and row['completed_chapters']==12 and row['completed_scenes']==120
    assert len(row['source_manifest'])==120
    w=await wallet(owner);assert w['available_credits']==w['reserved_credits']==0 and w['lifetime_consumed']==price*120
    assert not await movie.advance_one()
    import json,hashlib
    from pathlib import Path
    async with database._pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(Path('movie_assembly_queue.sql').read_text())
            await conn.execute(Path('movie_dispatch.sql').read_text())
            manifest=row['source_manifest']
            fp=hashlib.sha256(json.dumps(manifest,sort_keys=True,separators=(',',':')).encode()).hexdigest()
            result=valid_output(owner,mid,fp,3600)
            await conn.execute("INSERT INTO movie_assembly_jobs(movie_id,owner_id,source_manifest,source_fingerprint,state,result_manifest) VALUES(%s,%s,%s::jsonb,%s,'succeeded',%s::jsonb)",(mid,owner,json.dumps(manifest),fp,json.dumps(result)))
    assert not await movie.publish_verified_output(other,mid,fp,result)
    assert not await movie.publish_verified_output(owner,mid,'b'*64,result)
    assert not await movie.publish_verified_output(owner,mid,fp,{'different':True})
    assert await movie.publish_verified_output(owner,mid,fp,result)
    assert await movie.publish_verified_output(owner,mid,fp,result)
    assert (await database.fetch_one('SELECT status FROM movie_studio_movies WHERE id=%s',(mid,)))['status']=='completed'
@pytest.mark.asyncio
async def test_pause_cancel_and_fail(generation_service_db,monkeypatch):
    await setup(monkeypatch);price=movie._price();owner=await _user_with_credits(str(price*20))
    draft=await movie.create_plan(owner,plan('parent-pause'));mid=draft['id']
    body=movie.ConfirmInput(quote_credits=draft['total_credits'],idempotency_key='confirm-pause')
    with pytest.raises(ValueError):await movie.confirm(owner,mid,movie.ConfirmInput(quote_credits=1,idempotency_key='wrong-price'))
    await movie.confirm(owner,mid,body);await movie.advance_one();assert await settle(owner)==10
    await movie.advance_one();monkeypatch.setattr(movie,'_price',lambda:price+1);await movie.advance_one()
    row=await database.fetch_one('SELECT * FROM movie_studio_movies WHERE id=%s',(mid,))
    assert row['status']=='paused' and row['reason']=='price_changed' and row['completed_scenes']==10
    assert (await wallet(owner))['reserved_credits']==0
    await movie.cancel(owner,mid);monkeypatch.setattr(movie,'_price',lambda:price)
    owner2=await _user_with_credits(str(price*20));failed=await movie.create_plan(owner2,plan('parent-fail'))
    fmid=failed['id'];await movie.confirm(owner2,fmid,movie.ConfirmInput(quote_credits=failed['total_credits'],idempotency_key='confirm-fail'))
    await movie.advance_one();assert await settle(owner2,True)==10;await movie.advance_one()
    assert (await database.fetch_one('SELECT status FROM movie_studio_movies WHERE id=%s',(fmid,)))['status']=='failed'
    w=await wallet(owner2);assert w['reserved_credits']==0 and w['lifetime_consumed']==9*price
    owner3=await _user_with_credits(str(price*20));cancelled=await movie.create_plan(owner3,plan('parent-cancel'))
    cmid=cancelled['id'];await movie.confirm(owner3,cmid,movie.ConfirmInput(quote_credits=cancelled['total_credits'],idempotency_key='confirm-cancel'))
    await movie.advance_one();assert (await movie.cancel(owner3,cmid))['status']=='cancelling'
    await movie.advance_one();assert await settle(owner3)==10;await movie.advance_one()
    assert (await database.fetch_one('SELECT status FROM movie_studio_movies WHERE id=%s',(cmid,)))['status']=='cancelled'
    assert (await wallet(owner3))['lifetime_consumed']==10*price
@pytest.mark.asyncio
async def test_owner_api_routes(generation_service_db,monkeypatch):
    from fastapi import FastAPI
    import httpx
    await setup(monkeypatch);owner=await _user_with_credits(str(movie._price()*10));other=await _user_with_credits('0')
    server=FastAPI();server.include_router(movie.router)
    server.dependency_overrides[movie.get_authenticated_user_id]=lambda:owner
    async def no_rate(*args,**kwargs):pass
    monkeypatch.setattr(movie,'enforce_rate_limit',no_rate)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server),base_url='http://local') as client:
        assert (await client.get('/api/movie-studio/status')).json()['available'] is False
        p=plan('owner-api-plan',5).model_dump(mode='json')
        assert (await client.post('/api/movie-studio/plans',json=p)).status_code==503
        monkeypatch.setenv('NENE_MOVIE_STUDIO_ENABLED','true');monkeypatch.setenv('NENE_MOVIE_STUDIO_WORKER_ENABLED','true')
        assert (await client.get('/api/movie-studio/status')).json()['available'] is False
        monkeypatch.setenv('NENE_MOVIE_STUDIO_DELIVERY_READY','true')
        assert (await client.get('/api/movie-studio/status')).json()['available'] is False
        from pathlib import Path
        async with database._pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(Path('movie_assembly_queue.sql').read_text())
                await conn.execute(Path('movie_dispatch.sql').read_text())
        await movie.load_existing_schema()
        monkeypatch.setenv('NENE_MOVIE_STUDIO_ASSEMBLY_BRIDGE_ENABLED','true')
        assert (await client.get('/api/movie-studio/status')).json()['available'] is True
        r=await client.post('/api/movie-studio/plans',json=p);assert r.status_code==201,r.text
        result=r.json()['movie'];mid=result['id']
        assert len((await client.get('/api/movie-studio/movies')).json()['movies'])==1
        server.dependency_overrides[movie.get_authenticated_user_id]=lambda:other
        assert (await client.get('/api/movie-studio/movies/'+mid)).status_code==404
        assert (await client.post('/api/movie-studio/movies/'+mid+'/cancel')).status_code==404
        assert (await client.get('/api/movie-studio/movies')).json()['movies']==[]
        server.dependency_overrides[movie.get_authenticated_user_id]=lambda:owner
        r=await client.post('/api/movie-studio/movies/'+mid+'/confirm',json={'idempotency_key':'owner-api-confirm','quote_credits':result['total_credits']})
        assert r.status_code==202,r.text
        assert (await client.get('/api/movie-studio/movies/'+mid)).json()['movie']['status']=='queued'
        assert (await client.post('/api/movie-studio/movies/'+mid+'/cancel')).json()['movie']['status']=='cancelled'
@pytest.mark.asyncio
async def test_parent_insufficient_and_unknown(generation_service_db,monkeypatch):
    await setup(monkeypatch);price=movie._price();owner=await _user_with_credits(str(price*9))
    draft=await movie.create_plan(owner,plan('insufficient',5))
    body=movie.ConfirmInput(quote_credits=draft['total_credits'],idempotency_key='insufficient-confirm')
    with pytest.raises(movie.InsufficientCredits):await movie.confirm(owner,draft['id'],body)
    assert (await wallet(owner))['reserved_credits']==0
    assert not await movie.advance_one()
    owner2=await _user_with_credits(str(price*20));draft=await movie.create_plan(owner2,plan('unknown-fixture'))
    body=movie.ConfirmInput(quote_credits=draft['total_credits'],idempotency_key='unknown-confirm')
    await movie.confirm(owner2,draft['id'],body);await movie.advance_one()
    g=await database.fetch_one("SELECT id::text FROM generations WHERE user_id=%s ORDER BY id LIMIT 1",(owner2,))
    await generation_store.begin_submission(owner2,g['id']);await generation_store.mark_submission_unknown(owner2,g['id'])
    assert await settle(owner2)==9
    await movie.advance_one();await movie.advance_one()
    row=await database.fetch_one("SELECT status,completed_scenes FROM movie_studio_movies WHERE id=%s",(draft['id'],))
    assert row['status']=='generating' and row['completed_scenes']==0
    assert (await wallet(owner2))['reserved_credits']==price
    assert len(await database.fetch_all("SELECT id FROM generations WHERE user_id=%s",(owner2,)))==10

@pytest.mark.asyncio
async def test_assembly_bridge_admission_cancellation_and_terminal(generation_service_db,monkeypatch):
    import json,uuid
    from pathlib import Path
    from movie_studio_assembly_bridge import admit_one,reflect_terminal_one,publish_success_one
    from movie_assembly_queue import fingerprint
    await setup(monkeypatch)
    async with database._pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(Path('movie_assembly_queue.sql').read_text())
            await conn.execute(Path('movie_dispatch.sql').read_text())
    monkeypatch.setenv('NENE_MOVIE_STUDIO_ASSEMBLY_BRIDGE_ENABLED','true')
    owner=await _user_with_credits('0');other=await _user_with_credits('0')
    async def ready(key):
        draft=await movie.create_plan(owner,plan(key,5))
        mid=draft['id'];sid=str(uuid.uuid4())
        sources=[{'story_id':sid,'scene_index':i,'generation_id':str(uuid.uuid4()),'result_storage_key':f'fixture/{i}.mp4'} for i in range(10)]
        await database.execute("UPDATE movie_studio_movies SET status='ready_for_assembly',completed_scenes=10,completed_chapters=1,source_manifest=%s::jsonb WHERE id=%s",(json.dumps(sources),mid))
        return mid,sources
    mid1,_=await ready('bridge-first')
    assert await admit_one()
    row=await database.fetch_one('SELECT state,owner_id::text FROM movie_assembly_jobs WHERE movie_id=%s',(mid1,))
    assert row['state']=='queued' and row['owner_id']==owner
    assert (await database.fetch_one('SELECT status FROM movie_studio_movies WHERE id=%s',(mid1,)))['status']=='assembling'
    mid2,sources2=await ready('bridge-second')
    assert not await admit_one()  # one active assembly per owner
    assert await movie.cancel(other,mid1) is None
    assert (await movie.cancel(owner,mid1))['status']=='cancelled'
    assert await admit_one()
    result=valid_output(owner,mid2,fingerprint(sources2),300)
    await database.execute("UPDATE movie_assembly_jobs SET state='succeeded',result_manifest=%s::jsonb WHERE movie_id=%s",(json.dumps(result),mid2))
    assert not await reflect_terminal_one()  # successful unverified worker output isn't published
    assert (await database.fetch_one('SELECT status FROM movie_studio_movies WHERE id=%s',(mid2,)))['status']=='assembling'
    assert await publish_success_one()
    assert not await publish_success_one()
    mid3,_=await ready('bridge-third')
    assert await admit_one()
    token=str(uuid.uuid4())
    await database.execute("UPDATE movie_assembly_jobs SET state='running',token=%s,lease_until=now()+interval '120 seconds' WHERE movie_id=%s",(token,mid3))
    pending=await movie.cancel(owner,mid3)
    assert pending['status']=='assembling' and pending['reason']=='assembly_cancel_requested'
    await database.execute("UPDATE movie_assembly_jobs SET state='cancelled',token=NULL,lease_until=NULL WHERE movie_id=%s",(mid3,))
    assert await reflect_terminal_one()
    assert (await database.fetch_one('SELECT status FROM movie_studio_movies WHERE id=%s',(mid3,)))['status']=='cancelled'
    assert (await wallet(owner))['available_credits']==(await wallet(owner))['reserved_credits']==0

@pytest.mark.asyncio
async def test_movie_erasure_guard_and_scope(generation_service_db,monkeypatch):
    from movie_lifecycle import try_active,remove_movie_rows
    from account_privacy import owned_prefixes
    from pathlib import Path
    from movie_studio_assembly_bridge import admit_one
    import json,uuid
    await setup(monkeypatch)
    async with database._pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(Path('movie_assembly_queue.sql').read_text())
            await conn.execute(Path('movie_dispatch.sql').read_text())
    owner=await _user_with_credits('0');other=await _user_with_credits('0')
    film=await movie.create_plan(owner,plan('erasure-movie',5));mid=film['id']
    another=await movie.create_plan(other,plan('erasure-other',5))
    sid=str(uuid.uuid4());sources=[{'story_id':sid,'scene_index':i,'generation_id':str(uuid.uuid4()),'result_storage_key':f'fixture/{i}.mp4'} for i in range(10)]
    await database.execute("UPDATE movie_studio_movies SET status='ready_for_assembly',completed_scenes=10,completed_chapters=1,source_manifest=%s::jsonb WHERE id=%s",(json.dumps(sources),mid))
    assert await admit_one()
    await database.execute("UPDATE users SET status='deleting' WHERE id=%s",(owner,))
    async with database._pool.connection() as conn:
        async with conn.transaction():
            assert not await try_active(conn,owner)
            await remove_movie_rows(conn,owner)
            assert await (await conn.execute("SELECT 1 FROM movie_assembly_jobs WHERE movie_id=%s",(mid,))).fetchone() is None
            # The other user has not been removed or modified.
            assert await (await conn.execute("SELECT 1 FROM movie_studio_movies WHERE user_id=%s AND id=%s",(other,another['id']))).fetchone()
    assert f'movie-studio/{owner}/' in owned_prefixes(owner,{}) and f'movie-checkpoints/{owner}/' in owned_prefixes(owner,{})
    assert f'movie-studio/{other}/' not in owned_prefixes(owner,{})

@pytest.mark.asyncio
async def test_movie_export_is_owner_scoped_and_omits_private_delivery_keys(generation_service_db,monkeypatch):
    from account_privacy import export_account_records
    await setup(monkeypatch)
    owner=await _user_with_credits('0');other=await _user_with_credits('0')
    one=await movie.create_plan(owner,plan('movie-export-one',5))
    await movie.create_plan(other,movie.PlanInput(title='OTHER_PRIVATE_MOVIE',story_prompt='OTHER_PRIVATE_PROMPT',minutes=5,idempotency_key='movie-export-other'))
    import json
    await database.execute("UPDATE movie_studio_movies SET output_manifest=%s::jsonb WHERE id=%s",(json.dumps({'size_bytes':123,'duration_seconds':300,'chunks':[{'key':'NEVER_EXPORT_STORAGE_KEY'}]}),one['id']))
    export=await export_account_records(owner)
    assert [x['id'] for x in export['records']['movie_projects']]==[one['id']]
    assert export['records']['movie_projects'][0]['output_size_bytes']=='123'
    assert 'NEVER_EXPORT_STORAGE_KEY' not in json.dumps(export,default=str)
    assert 'OTHER_PRIVATE_MOVIE' not in json.dumps(export,default=str)

@pytest.mark.asyncio
async def test_full_hour_sequential_scene_references(generation_service_db,monkeypatch):
    """Full 120-scene DB simulation; no provider requests. Test reference receipts stand in for worker."""
    import json,hashlib
    from pathlib import Path
    await setup(monkeypatch)
    async with database._pool.connection() as conn:
        async with conn.transaction():
            for p in ('movie_assembly_queue.sql','movie_dispatch.sql','movie_continuity.sql'):
                await conn.execute(Path(p).read_text())
    await movie.load_existing_schema()
    monkeypatch.setenv('NENE_MOVIE_STUDIO_CONTINUITY_ENABLED','true')
    price=movie._price();owner=await _user_with_credits(str(price*120))
    draft=await movie.create_plan(owner,plan('continuity-hour',60))
    mid=draft['id']
    await movie.confirm(owner,mid,movie.ConfirmInput(quote_credits=draft['total_credits'],idempotency_key='confirm-continuity-hour'))
    predecessor=None
    for i in range(120):
        # Scheduler waits for a private reference before reserving any subsequent scene.
        for _ in range(16):
            await movie.advance_one()
            found=await database.fetch_all("SELECT id::text,generation_type,request FROM generations WHERE user_id=%s AND status='queued'",(owner,))
            if found:break
            r=await database.fetch_one("SELECT predecessor_id::text,asset_id::text,state FROM movie_scene_references WHERE movie_id=%s AND owner_id=%s AND scene_index=%s",(mid,owner,i))
            if r and r['state']=='queued':
                assert i>0 and r['predecessor_id']==predecessor
                # Fixture mimics independently verified worker output. No real provider or storage.
                aid=r['asset_id']
                await database.execute("INSERT INTO media_assets(id,user_id,asset_type,object_key,content_type,size_bytes) VALUES(%s,%s,'source_image',%s,'image/jpeg',1024)",(aid,owner,f'source-images/{owner}/{aid}.jpg'))
                await database.execute("UPDATE movie_scene_references SET state='ready',source_sha256=%s,frame_sha256=%s WHERE movie_id=%s AND owner_id=%s AND scene_index=%s",('a'*64,'b'*64,mid,owner,i))
        assert len(found)==1,(i,found,await database.fetch_one('SELECT status,reason,completed_scenes,completed_chapters FROM movie_studio_movies WHERE id=%s',(mid,)),await database.fetch_all('SELECT scene_index,state,predecessor_id::text FROM movie_scene_references WHERE movie_id=%s ORDER BY scene_index DESC LIMIT 3',(mid,)))
        job=found[0];req=job['request'];req=json.loads(req) if isinstance(req,str) else req
        assert job['generation_type']==('text-to-video' if i==0 else 'image-to-video')
        if i:
            ref=await database.fetch_one("SELECT asset_id::text,predecessor_id::text FROM movie_scene_references WHERE movie_id=%s AND scene_index=%s",(mid,i))
            assert req['source_image_id']==ref['asset_id'] and ref['predecessor_id']==predecessor and req['aspect_ratio'] is None
        assert (await wallet(owner))['reserved_credits']==price
        await movie.advance_one() # replay while in progress cannot reserve a second scene
        assert (await wallet(owner))['reserved_credits']==price
        predecessor=job['id'];assert await settle(owner)==1
        assert (await wallet(owner))['lifetime_consumed']==price*(i+1)
    for _ in range(16):
        await movie.advance_one()
        row=await database.fetch_one('SELECT * FROM movie_studio_movies WHERE id=%s',(mid,))
        if row['status']=='ready_for_assembly':break
    assert row['status']=='ready_for_assembly' and row['completed_scenes']==120 and row['completed_chapters']==12
    assert len(row['source_manifest'])==120
    assert (await wallet(owner))['reserved_credits']==0
    assert (await database.fetch_one('SELECT count(*) AS n FROM movie_scene_references WHERE movie_id=%s',(mid,)))['n']==119

@pytest.mark.asyncio
async def test_continuity_cancel_stops_before_new_scene_reservation(generation_service_db,monkeypatch):
    from pathlib import Path
    await setup(monkeypatch)
    async with database._pool.connection() as conn:
        async with conn.transaction():
            for p in ('movie_assembly_queue.sql','movie_dispatch.sql','movie_continuity.sql'):
                await conn.execute(Path(p).read_text())
    await movie.load_existing_schema()
    monkeypatch.setenv('NENE_MOVIE_STUDIO_CONTINUITY_ENABLED','true')
    price=movie._price();owner=await _user_with_credits(str(price*10))
    draft=await movie.create_plan(owner,plan('continuity-cancel',5));mid=draft['id']
    await movie.confirm(owner,mid,movie.ConfirmInput(quote_credits=draft['total_credits'],idempotency_key='continuity-cancel-confirm'))
    for _ in range(16):
        await movie.advance_one()
        if await database.fetch_one("SELECT id FROM generations WHERE user_id=%s AND status='queued'",(owner,)):break
    assert await settle(owner)==1
    for _ in range(16):
        await movie.advance_one()
        if await database.fetch_one("SELECT state FROM movie_scene_references WHERE movie_id=%s AND scene_index=1",(mid,)):break
    assert (await wallet(owner))['reserved_credits']==0
    await movie.cancel(owner,mid)
    for _ in range(16):
        await movie.advance_one()
        row=await database.fetch_one("SELECT status FROM movie_studio_movies WHERE id=%s",(mid,))
        if row['status']=='cancelled':break
    assert row['status']=='cancelled'
    assert len(await database.fetch_all("SELECT id FROM generations WHERE user_id=%s",(owner,)))==1
    assert (await wallet(owner))['lifetime_consumed']==price
