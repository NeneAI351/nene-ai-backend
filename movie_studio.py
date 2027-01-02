"""Private additive Movie Studio API and durable chapter orchestration.
Disabled by default. No external calls from HTTP routes or parent scheduler.
"""
from __future__ import annotations
import asyncio,json,logging,os,uuid
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal,Annotated
from fastapi import APIRouter,Depends,HTTPException,Request
from pydantic import BaseModel,ConfigDict,Field
from auth import get_authenticated_user_id
import database,story_store
from generation_service import InsufficientCredits
from paid_access import video_available
from pricing import quote
from movie_generation_plan import ALLOWED_MINUTES,build_generation_plan
from rate_limits import enforce_rate_limit
log=logging.getLogger(__name__)
router=APIRouter(prefix='/api/movie-studio',tags=['movie-studio'])
PROVIDER,MODEL,RESOLUTION='magic-hour','minimax-h3','480p'
_schema_ready=False
_assembly_schema_ready=False
_continuity_schema_ready=False
def _flag(name):return os.getenv(name,'').lower()=='true'
def enabled():return _flag('NENE_MOVIE_STUDIO_ENABLED')
def available():
    return enabled() and _flag('NENE_MOVIE_STUDIO_DELIVERY_READY') and _flag('NENE_MOVIE_STUDIO_WORKER_ENABLED') and _flag('NENE_DURABLE_GENERATION_CREATE_ENABLED') and _flag('NENE_MOVIE_STUDIO_ASSEMBLY_BRIDGE_ENABLED') and _schema_ready and _assembly_schema_ready and (not _flag('NENE_MOVIE_STUDIO_CONTINUITY_ENABLED') or (_continuity_schema_ready and not _flag('NENE_MOVIE_STUDIO_PARENT_LOOP_ON_API'))) and (os.getenv('NENE_ENV','').lower() not in ('production','prod') or (_flag('NENE_MOVIE_STUDIO_CONTINUITY_ENABLED') and _continuity_schema_ready)) and database.database_configured()
def _ensure():
    if not available():raise HTTPException(503,'Movie Studio is not available yet. No credits have been charged.')
def _price():
    p=Decimal(str(quote(PROVIDER,MODEL,RESOLUTION,30)['recommended_credits']))
    if not p.is_finite() or p<=0 or p.quantize(Decimal('.01'))!=p:raise ValueError('Movie pricing unavailable.')
    return p.quantize(Decimal('.01'))
def _json(v):return json.dumps(v,sort_keys=True,separators=(',',':'),ensure_ascii=False)
def _unjson(value):return json.loads(value) if isinstance(value,str) else value
async def initialize_schema():
    global _schema_ready
    async with database._pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(Path(__file__).with_name('movie_studio_parent_migration.sql').read_text())
    _schema_ready=True
    await load_assembly_schema()
async def load_assembly_schema():
    global _assembly_schema_ready,_continuity_schema_ready
    try:
        await database.fetch_one('SELECT movie_id,owner_id,source_fingerprint,state,source_manifest,result_manifest,cancelled FROM movie_assembly_jobs LIMIT 0')
        await database.fetch_one('SELECT movie_id,owner_id,source_fingerprint,chapter_index,manifest FROM movie_assembly_checkpoints LIMIT 0')
        await database.fetch_one('SELECT request_id,remote_run_id,state FROM movie_assembly_dispatch LIMIT 0')
    except Exception:
        _assembly_schema_ready=False
    else:
        _assembly_schema_ready=True
    try:
        await database.fetch_one('SELECT movie_id,owner_id,scene_index,predecessor_id,asset_id,state FROM movie_scene_references LIMIT 0')
    except Exception:_continuity_schema_ready=False
    else:_continuity_schema_ready=True
async def load_existing_schema():
    global _schema_ready
    try:
        await database.fetch_one('SELECT id,user_id,input,status,source_manifest,output_manifest FROM movie_studio_movies LIMIT 0')
        await database.fetch_one('SELECT movie_id,user_id,chapter_index,story_id,status FROM movie_studio_chapters LIMIT 0')
    except Exception:
        log.error('Movie Studio schema unavailable');_schema_ready=False
    else:_schema_ready=True
    await load_assembly_schema()
class PlanInput(BaseModel):
    model_config=ConfigDict(extra='forbid')
    title:str=Field(min_length=1,max_length=160)
    story_prompt:str=Field(min_length=1,max_length=4000)
    minutes:Literal[5,10,15,30,60]
    aspect_ratio:Literal['16:9','9:16']='16:9'
    style:str=Field(default='',max_length=500)
    character_notes:str=Field(default='',max_length=1000)
    voice_notes:str=Field(default='',max_length=500)
    scene_prompts:list[Annotated[str,Field(min_length=1,max_length=12000)]]|None=Field(default=None,max_length=120)
    idempotency_key:str=Field(min_length=8,max_length=128)
    mode:Literal['story']='story'
class ConfirmInput(BaseModel):
    model_config=ConfigDict(extra='forbid')
    quote_credits:Decimal=Field(gt=0,max_digits=12,decimal_places=2)
    idempotency_key:str=Field(min_length=8,max_length=128)
def outline(body):
    if not body.story_prompt.strip() or not body.title.strip():raise ValueError('Movie title and brief are required.')
    count=body.minutes*2
    phases=['establish the situation and main characters','develop the objective and introduce its obstacle','escalate conflict and consequences','turning point and decisive action','resolve the central conflict and close the story']
    if body.scene_prompts is not None:
        if len(body.scene_prompts)!=count:raise ValueError('Supply one reviewed prompt for each 30-second scene.')
        return body.scene_prompts,'reviewed_scene_prompts'
    return [f"Story brief: {body.story_prompt}\nScene {i+1} of {count}: {phases[min(4,i*5//count)]}. Continue the preceding scene's action.\nStyle: {body.style}\nCharacter continuity: {body.character_notes}\nSound: {body.voice_notes}" for i in range(count)],'structural_outline'
def _snapshot(row,*,include_scene_prompts=True):
    inp=_unjson(row['input']);count=row['minutes']*2
    return {'id':str(row['id']),'title':row['title'],'status':row['status'],'minutes':row['minutes'],'total_credits':str(row['total_credits']),
            'scene_count':count,'chapter_count':(count+9)//10,**({'scene_prompts':inp['scene_prompts']} if include_scene_prompts else {}),
            'outline_type':inp['outline_type'],'aspect_ratio':inp['aspect_ratio'],'completed_chapters':row['completed_chapters'],
            'completed_scenes':row['completed_scenes'],'reason':row['reason'],
            'pricing_policy':('The previous scene provides a visual reference for the next scene. Each scene is charged only through the existing generation wallet. A higher price or insufficient usable balance pauses future scenes; cancellation stops unsubmitted scenes.' if inp.get('continuity_strategy')=='previous_scene_frame_v1' else 'Each chapter is reserved and settled through the existing generation wallet. A higher price or insufficient usable balance pauses future chapters. Cancel stops unsubmitted chapters; submitted work settles normally.'),
            **__import__('movie_storage_api').downloadable_snapshot(row)}
async def _row(conn,user,movie,lock=False):
    return await (await conn.execute('SELECT * FROM movie_studio_movies WHERE id=%s AND user_id=%s'+(' FOR UPDATE' if lock else ''),(movie,user))).fetchone()
async def _wallet(conn,user):
    wallet=await (await conn.execute('SELECT available_credits,reserved_credits,lifetime_consumed FROM wallets WHERE user_id=%s FOR UPDATE',(user,))).fetchone()
    return await video_available(conn,user,wallet) if wallet else Decimal('0')
def _plan(row):
    inp=_unjson(row['input'])
    plan=build_generation_plan(str(row['user_id']),str(row['id']),row['minutes'],inp['scene_prompts'],[Decimal(row['scene_cap']).quantize(Decimal('.01'))]*(row['minutes']*2),Decimal(row['total_credits']).quantize(Decimal('.01')),inp['aspect_ratio'],continuity_strategy=inp.get('continuity_strategy'))
    if plan.fingerprint!=row['fingerprint']:raise RuntimeError('Movie plan integrity check failed.')
    return plan
async def create_plan(user,body):
    raw=body.model_dump(mode='json',exclude={'idempotency_key'})
    if _flag('NENE_MOVIE_STUDIO_CONTINUITY_ENABLED'):
        if not _continuity_schema_ready:raise ValueError('Movie continuity is unavailable.')
        raw['continuity_strategy']='previous_scene_frame_v1'
    req_hash=sha256(_json(raw).encode()).hexdigest()
    prompts,kind=outline(body);cap=_price();movie=str(uuid.uuid4());total=cap*len(prompts)
    plan=build_generation_plan(user,movie,body.minutes,prompts,[cap]*len(prompts),total,body.aspect_ratio,continuity_strategy=raw.get('continuity_strategy'))
    inp={**raw,'scene_prompts':prompts,'outline_type':kind}
    async with database._pool.connection() as conn:
        async with conn.transaction():
            from movie_lifecycle import try_active
            if not await try_active(conn,user):raise ValueError('Account no longer active.')
            await conn.execute("""INSERT INTO movie_studio_movies(id,user_id,plan_key,request_hash,title,minutes,input,fingerprint,scene_cap,total_credits,status)
                VALUES(%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,'draft') ON CONFLICT(user_id,plan_key) DO NOTHING""",
                (movie,user,body.idempotency_key,req_hash,body.title,body.minutes,_json(inp),plan.fingerprint,cap,total))
            row=await (await conn.execute('SELECT * FROM movie_studio_movies WHERE user_id=%s AND plan_key=%s',(user,body.idempotency_key))).fetchone()
            if row['request_hash']!=req_hash:raise ValueError('Plan key already used for other inputs.')
            return _snapshot(row)
async def confirm(user,movie,body):
    async with database._pool.connection() as conn:
        async with conn.transaction():
            from movie_lifecycle import try_active
            if not await try_active(conn,user):raise ValueError('Account no longer active.')
            row=await _row(conn,user,movie,True)
            if not row:return None
            if body.quote_credits!=row['total_credits']:raise ValueError('Review the stored movie quote before confirming.')
            if row['status'] not in ('draft','paused'):
                if row['confirm_key']==body.idempotency_key:return _snapshot(row)
                raise ValueError('Movie already confirmed or closed.')
            if row['reason'] in ('plan_integrity_failed','chapter_integrity_failed','checkpoint_integrity_failed','continuity_integrity_failed','scene_order_invalid'):
                raise ValueError('Movie integrity requires internal review. No further work started.')
            if _unjson(row['input']).get('continuity_strategy')=='previous_scene_frame_v1' and (not _flag('NENE_MOVIE_STUDIO_CONTINUITY_ENABLED') or not _continuity_schema_ready):raise ValueError('Movie continuity is unavailable.')
            if os.getenv('NENE_ENV','').lower() in ('production','prod') and _unjson(row['input']).get('continuity_strategy')!='previous_scene_frame_v1':raise ValueError('Review a new continuity plan before creating.')
            plan=_plan(row)
            if _price()>row['scene_cap']:raise ValueError('Price changed. A new reviewed plan is required.')
            remaining=row['total_credits']-row['completed_scenes']*row['scene_cap']
            if await _wallet(conn,user)<remaining:raise InsufficientCredits('Not enough usable credits for the remaining movie. No new scenes started.')
            for ch in plan.chapters:
                await conn.execute("""INSERT INTO movie_studio_chapters(movie_id,user_id,chapter_index,story_id,scene_count,status)
                    VALUES(%s,%s,%s,%s,%s,'planned') ON CONFLICT(movie_id,chapter_index) DO NOTHING""",(movie,user,ch.index,ch.story_id,len(ch.scenes)))
            await conn.execute("UPDATE movie_studio_movies SET status='queued',confirm_key=%s,reason=NULL,updated_at=NOW() WHERE id=%s AND user_id=%s",
                (row['confirm_key'] or body.idempotency_key,movie,user))
            return _snapshot(await _row(conn,user,movie))
async def cancel(user,movie):
    async with database._pool.connection() as conn:
        async with conn.transaction():
            from movie_lifecycle import try_active
            if not await try_active(conn,user):raise ValueError('Account no longer active.')
            row=await _row(conn,user,movie,True)
            if not row:return None
            if row['status'] in ('ready_for_assembly','assembling'):
                if not _flag('NENE_MOVIE_STUDIO_ASSEMBLY_BRIDGE_ENABLED'):
                    raise ValueError('Movie is awaiting or undergoing final assembly; cancellation is unavailable at this stage.')
                from movie_studio_assembly_bridge import cancel_locked
                await cancel_locked(conn,row)
                return _snapshot(await _row(conn,user,movie))
            if row['status'] in ('completed','failed','cancelled'):return _snapshot(row)
            active=await (await conn.execute("SELECT story_id FROM movie_studio_chapters WHERE movie_id=%s AND user_id=%s AND status='queued'",(movie,user))).fetchone()
            await conn.execute("UPDATE movie_studio_movies SET status=%s,reason=NULL,updated_at=NOW() WHERE id=%s AND user_id=%s",('cancelling' if active else 'cancelled',movie,user))
            return _snapshot(await _row(conn,user,movie))
async def _set(conn,row,status,reason=None):
    await conn.execute('UPDATE movie_studio_movies SET status=%s,reason=%s,updated_at=NOW() WHERE id=%s AND user_id=%s',(status,reason,row['id'],row['user_id']))
async def advance_one():
    """Single bounded transaction. Story wallet/outbox and parent checkpoint commit together."""
    async with database._pool.connection() as conn:
        async with conn.transaction():
            row=await (await conn.execute("""SELECT * FROM movie_studio_movies WHERE status IN ('queued','generating','cancelling')
                ORDER BY updated_at,id LIMIT 1 FOR UPDATE SKIP LOCKED""")).fetchone()
            if not row:return False
            movie,user=str(row['id']),str(row['user_id'])
            from movie_lifecycle import try_active
            if not await try_active(conn,user):return False
            try:plan=_plan(row)
            except (ValueError,RuntimeError,KeyError,TypeError):
                await _set(conn,row,'paused','plan_integrity_failed');return True
            ch=await (await conn.execute("""SELECT * FROM movie_studio_chapters WHERE movie_id=%s AND user_id=%s AND status !='completed'
                ORDER BY chapter_index LIMIT 1 FOR UPDATE""",(movie,user))).fetchone()
            if not ch:
                await _set(conn,row,'cancelled' if row['status']=='cancelling' else 'ready_for_assembly');return True
            chapter=plan.chapters[ch['chapter_index']]
            if str(ch['story_id'])!=chapter.story_id:
                await _set(conn,row,'paused','chapter_integrity_failed');return True
            if _unjson(row['input']).get('continuity_strategy')=='previous_scene_frame_v1':
                if not _flag('NENE_MOVIE_STUDIO_CONTINUITY_ENABLED') or not _continuity_schema_ready:
                    await _set(conn,row,'paused','continuity_unavailable');return True
                from movie_continuity import advance_chapter
                return await advance_chapter(conn,row,chapter,ch,plan,_price)
            if os.getenv('NENE_ENV','').lower() in ('production','prod'):
                await _set(conn,row,'paused','continuity_plan_required');return True
            if ch['status']=='queued':
                scenes=await (await conn.execute("""SELECT s.scene_index,s.generation_id::text,g.status,g.result->>'object_key' AS object_key
                       FROM story_scenes s LEFT JOIN generations g ON g.id=s.generation_id AND g.user_id=s.user_id
                       WHERE s.story_id=%s AND s.user_id=%s ORDER BY s.scene_index""",(chapter.story_id,user))).fetchall()
                if len(scenes)!=len(chapter.scenes) or [s['scene_index'] for s in scenes]!=list(range(len(chapter.scenes))):
                    await _set(conn,row,'paused','checkpoint_integrity_failed');return True
                if any(s['status'] in ('queued','submitting','submitted','running','submission_unknown') for s in scenes):
                    await _set(conn,row,row['status']);return True
                if any(s['status']!='succeeded' or not s['object_key'] for s in scenes):
                    await conn.execute("UPDATE movie_studio_chapters SET status='failed' WHERE movie_id=%s AND chapter_index=%s",(movie,ch['chapter_index']))
                    await _set(conn,row,'cancelled' if row['status']=='cancelling' else 'failed','chapter_unavailable');return True
                manifest=_unjson(row['source_manifest'])+[dict(story_id=chapter.story_id,scene_index=s['scene_index'],generation_id=s['generation_id'],result_storage_key=s['object_key']) for s in scenes]
                await conn.execute("UPDATE movie_studio_chapters SET status='completed' WHERE movie_id=%s AND chapter_index=%s",(movie,ch['chapter_index']))
                await conn.execute("""UPDATE movie_studio_movies SET source_manifest=%s::jsonb,completed_chapters=completed_chapters+1,
                    completed_scenes=completed_scenes+%s,updated_at=NOW() WHERE id=%s""",(_json(manifest),len(scenes),movie))
                await _set(conn,row,'cancelled' if row['status']=='cancelling' else ('ready_for_assembly' if len(manifest)==plan.minutes*2 else 'queued'))
                return True
            if row['status']=='cancelling':await _set(conn,row,'cancelled');return True
            if ch['status']!='planned':await _set(conn,row,'failed','chapter_unavailable');return True
            if _price()>row['scene_cap']:await _set(conn,row,'paused','price_changed');return True
            try:
                async with conn.transaction():
                    settings={str(s.chapter_scene_index):dict(provider=PROVIDER,model=MODEL,resolution=RESOLUTION,type='text-to-video',aspect_ratio=plan.aspect_ratio) for s in chapter.scenes}
                    await conn.execute("""INSERT INTO story_projects(id,user_id,title,prompt,character_lock,status)
                        VALUES(%s,%s,%s,%s,%s::jsonb,'draft')""",(chapter.story_id,user,f"{row['title']} — chapter {chapter.index+1}",_unjson(row['input'])['story_prompt'],_json({'scene_settings':settings,'_movie_parent':movie})))
                    for s in chapter.scenes:
                        await conn.execute("""INSERT INTO story_scenes(id,story_id,user_id,scene_index,prompt,duration_seconds,generate_audio)
                            VALUES(%s,%s,%s,%s,%s,30,TRUE)""",(str(uuid.uuid5(uuid.UUID(chapter.story_id),str(s.chapter_scene_index))),chapter.story_id,user,s.chapter_scene_index,s.prompt))
                    result=await story_store.generate_selected_scenes(user,chapter.story_id,[{'scene_index':s.chapter_scene_index,'credit_limit':s.credit_limit} for s in chapter.scenes],connection=conn)
                    if result is None or len(result['scenes'])!=len(chapter.scenes):raise RuntimeError('Incomplete child reservation.')
            except InsufficientCredits:
                await _set(conn,row,'paused','insufficient_credits');return True
            except ValueError:
                await _set(conn,row,'paused','generation_unavailable');return True
            await conn.execute("UPDATE movie_studio_chapters SET status='queued' WHERE movie_id=%s AND chapter_index=%s",(movie,chapter.index))
            await _set(conn,row,'generating');return True
async def publish_verified_output(user,movie,source_fingerprint,verified_manifest):
    """Private CAS; caller independently verifies bytes before invoking. Never expose to a client."""
    from movie_storage_s3 import verify_manifest
    try:verify_manifest(verified_manifest,user,movie)
    except (ValueError,PermissionError,KeyError,TypeError):return False
    if verified_manifest['source_fingerprint']!=source_fingerprint:return False
    async with database._pool.connection() as conn:
        async with conn.transaction():
            from movie_lifecycle import try_active
            if not await try_active(conn,user):return False
            row=await _row(conn,user,movie,True)
            if row and row['minutes']*60!=verified_manifest['duration_seconds']:return False
            if not row or row['status'] not in ('ready_for_assembly','assembling','completed'):return False
            manifest=_unjson(row['source_manifest'])
            if row['completed_scenes']!=row['minutes']*2 or len(manifest)!=row['minutes']*2:return False
            expected=sha256(json.dumps(manifest,sort_keys=True,separators=(',',':')).encode()).hexdigest()
            if expected!=source_fingerprint:return False
            if row['status']=='completed':return _unjson(row['output_manifest'])==verified_manifest
            job=await (await conn.execute("""SELECT source_manifest,source_fingerprint,result_manifest
                  FROM movie_assembly_jobs WHERE movie_id=%s AND owner_id=%s AND state='succeeded' AND NOT cancelled
                  FOR UPDATE""",(movie,user))).fetchone()
            if not job or job['source_fingerprint']!=expected or _unjson(job['source_manifest'])!=manifest or _unjson(job['result_manifest'])!=verified_manifest:return False
            await conn.execute("""UPDATE movie_studio_movies SET status='completed',output_manifest=%s::jsonb,reason=NULL,updated_at=NOW()
                WHERE id=%s AND user_id=%s""",(_json(verified_manifest),movie,user))
            return True
async def worker_loop():
    while available():
        try:
            await advance_one()
            if _flag('NENE_MOVIE_STUDIO_ASSEMBLY_BRIDGE_ENABLED'):
                from movie_studio_assembly_bridge import admit_one,reflect_terminal_one,publish_success_one
                await reflect_terminal_one()
                await publish_success_one()
                await admit_one()
        except asyncio.CancelledError:raise
        except Exception:log.exception('Movie Studio parent scheduling failed')
        await asyncio.sleep(3)
@router.get('/status')
async def status(user:str=Depends(get_authenticated_user_id)):
    return {'enabled':enabled(),'available':available(),'allowed_minutes':list(ALLOWED_MINUTES),'allowed_aspects':['16:9','9:16'],
            'allowed_modes':['story'],'max_upload_minutes':0,'upload_enabled':False,'download_enabled':__import__('movie_storage_api').download_enabled(),'reason':None if available() else 'Movie Studio is not available yet.'}
@router.post('/plans',status_code=201)
async def plan_route(body:PlanInput,request:Request,user:str=Depends(get_authenticated_user_id)):
    _ensure();await enforce_rate_limit(request,bucket='movie-studio-plan',limit=6,window_seconds=60)
    try:return {'movie':await create_plan(user,body)}
    except ValueError as e:raise HTTPException(422,str(e))
@router.get('/movies')
async def list_route(user:str=Depends(get_authenticated_user_id)):
    _ensure();rows=await database.fetch_all('SELECT * FROM movie_studio_movies WHERE user_id=%s ORDER BY updated_at DESC LIMIT 25',(user,))
    return {'movies':[_snapshot(row,include_scene_prompts=False) for row in rows]}
@router.get('/movies/{movie_id}')
async def get_route(movie_id:uuid.UUID,user:str=Depends(get_authenticated_user_id)):
    _ensure();row=await database.fetch_one('SELECT * FROM movie_studio_movies WHERE id=%s AND user_id=%s',(str(movie_id),user))
    if not row:raise HTTPException(404,'Movie not found.')
    return {'movie':_snapshot(row)}
@router.post('/movies/{movie_id}/confirm',status_code=202)
async def confirm_route(movie_id:uuid.UUID,body:ConfirmInput,request:Request,user:str=Depends(get_authenticated_user_id)):
    _ensure();await enforce_rate_limit(request,bucket='movie-studio-confirm',limit=6,window_seconds=60)
    try:result=await confirm(user,str(movie_id),body)
    except InsufficientCredits as e:raise HTTPException(402,str(e))
    except ValueError as e:raise HTTPException(409,str(e))
    if not result:raise HTTPException(404,'Movie not found.')
    return {'movie':result}
@router.post('/movies/{movie_id}/cancel')
async def cancel_route(movie_id:uuid.UUID,user:str=Depends(get_authenticated_user_id)):
    _ensure()
    try:result=await cancel(user,str(movie_id))
    except ValueError as e:raise HTTPException(409,str(e))
    if not result:raise HTTPException(404,'Movie not found.')
    return {'movie':result}
