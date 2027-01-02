"""Private sequential movie scene coordinator. No provider calls or FFmpeg here."""
import os,json,uuid
from decimal import Decimal
import database,story_store
from movie_lifecycle import try_active
from generation_service import InsufficientCredits

def enabled():return os.getenv('NENE_MOVIE_STUDIO_CONTINUITY_ENABLED','').lower()=='true'
def asset_id(movie,index,predecessor):
    return str(uuid.uuid5(uuid.UUID(str(movie)),f'movie-reference-v1:{index}:{uuid.UUID(str(predecessor))}'))
async def reference(conn,row,index,predecessor):
    """Persist a single immutable reference intent; duplicate scheduler ticks replay."""
    owner,movie=str(row['user_id']),str(row['id'])
    aid=asset_id(movie,index,predecessor)
    await conn.execute("""INSERT INTO movie_scene_references(movie_id,owner_id,scene_index,predecessor_id,asset_id)
        VALUES(%s,%s,%s,%s,%s) ON CONFLICT(movie_id,scene_index) DO NOTHING""",(movie,owner,index,predecessor,aid))
    r=await (await conn.execute("""SELECT predecessor_id::text,asset_id::text,state FROM movie_scene_references
        WHERE movie_id=%s AND owner_id=%s AND scene_index=%s""",(movie,owner,index))).fetchone()
    if not r or r['predecessor_id']!=predecessor or r['asset_id']!=aid:raise ValueError('Movie reference identity mismatch')
    return r

def dumps(v):return json.dumps(v,sort_keys=True,separators=(',',':'))
def decode(v):return json.loads(v) if isinstance(v,str) else v
async def advance_chapter(conn,row,chapter,ch,plan,price):
    """Caller holds parent row and shared lifecycle lock. Submit at most one scene.
    Ledger/outbox stays under the existing Story transaction; no duplicate submissions."""
    import movie_studio as m
    owner,movie=str(row['user_id']),str(row['id'])
    if ch['status'] not in ('planned','queued'):
        await m._set(conn,row,'failed','chapter_unavailable');return True
    if ch['status']=='planned':
        if row['status']=='cancelling':await m._set(conn,row,'cancelled');return True
        # Precreate all chapter scenes once, but never reserve a future scene
        # until its exact previous generation's last frame has been stored.
        await conn.execute("""INSERT INTO story_projects(id,user_id,title,prompt,character_lock,status)
            VALUES(%s,%s,%s,%s,%s::jsonb,'draft')""",(chapter.story_id,owner,f"{row['title']} — chapter {chapter.index+1}",decode(row['input'])['story_prompt'],dumps({'scene_settings':{},'_movie_parent':movie,'_movie_continuity':True})))
        for s in chapter.scenes:
            await conn.execute("""INSERT INTO story_scenes(id,story_id,user_id,scene_index,prompt,duration_seconds,generate_audio)
                VALUES(%s,%s,%s,%s,%s,30,TRUE)""",(str(uuid.uuid5(uuid.UUID(chapter.story_id),str(s.chapter_scene_index))),chapter.story_id,owner,s.chapter_scene_index,s.prompt))
        await conn.execute("UPDATE movie_studio_chapters SET status='queued' WHERE movie_id=%s AND chapter_index=%s",(movie,chapter.index))
    scenes=await (await conn.execute("""SELECT s.scene_index,s.generation_id::text,g.status,g.result->>'object_key' AS object_key
        FROM story_scenes s LEFT JOIN generations g ON g.id=s.generation_id AND g.user_id=s.user_id
        WHERE s.story_id=%s AND s.user_id=%s ORDER BY s.scene_index""",(chapter.story_id,owner))).fetchall()
    if len(scenes)!=len(chapter.scenes) or [s['scene_index'] for s in scenes]!=list(range(len(chapter.scenes))):
        await m._set(conn,row,'paused','checkpoint_integrity_failed');return True
    missing=None;done=[]
    for r in scenes:
        if not r['generation_id']:
            if missing is None:missing=r['scene_index']
            continue
        if missing is not None:
            await m._set(conn,row,'paused','scene_order_invalid');return True
        if r['status'] in ('queued','submitting','submitted','running','submission_unknown'):
            await m._set(conn,row,row['status']);return True
        expected=f"generations/{r['generation_id']}/video.mp4"
        if r['status']!='succeeded' or r['object_key']!=expected:
            await conn.execute("UPDATE movie_studio_chapters SET status='failed' WHERE movie_id=%s AND chapter_index=%s",(movie,chapter.index))
            await m._set(conn,row,'cancelled' if row['status']=='cancelling' else 'failed','chapter_unavailable');return True
        done.append(r)
    if row['status']=='cancelling':
        await m._set(conn,row,'cancelled');return True
    if missing is None:
        manifest=decode(row['source_manifest'])+[dict(story_id=chapter.story_id,scene_index=s['scene_index'],generation_id=s['generation_id'],result_storage_key=s['object_key']) for s in done]
        await conn.execute("UPDATE movie_studio_chapters SET status='completed' WHERE movie_id=%s AND chapter_index=%s",(movie,chapter.index))
        await conn.execute("""UPDATE movie_studio_movies SET source_manifest=%s::jsonb,completed_chapters=completed_chapters+1,
            completed_scenes=%s,updated_at=NOW() WHERE id=%s AND user_id=%s""",(dumps(manifest),len(manifest),movie,owner))
        await m._set(conn,row,'ready_for_assembly' if len(manifest)==plan.minutes*2 else 'queued');return True
    global_idx=chapter.scenes[missing].global_index
    previous_manifest=decode(row['source_manifest'])
    # Exact global ordering, including crossing chapter boundaries.
    if len(previous_manifest)+len(done)!=global_idx:
        await m._set(conn,row,'paused','scene_order_invalid');return True
    await conn.execute("UPDATE movie_studio_movies SET completed_scenes=%s,updated_at=NOW() WHERE id=%s AND user_id=%s",(global_idx,movie,owner))
    if price()>row['scene_cap']:
        await m._set(conn,row,'paused','price_changed');return True
    settings={'provider':m.PROVIDER,'model':m.MODEL,'resolution':m.RESOLUTION,'type':'text-to-video','aspect_ratio':plan.aspect_ratio}
    if global_idx:
        prior=done[-1]['generation_id'] if done else previous_manifest[-1]['generation_id']
        try:r=await reference(conn,row,global_idx,prior)
        except ValueError:
            await m._set(conn,row,'paused','continuity_integrity_failed');return True
        if r['state']=='failed':
            await m._set(conn,row,'paused','continuity_unavailable');return True
        if r['state']!='ready':
            await m._set(conn,row,'generating','preparing_scene_reference');return True
        # Provider derives output aspect from an exact-ratio source frame.
        settings={'provider':m.PROVIDER,'model':m.MODEL,'resolution':m.RESOLUTION,'type':'image-to-video','source_image_id':r['asset_id']}
    try:
        async with conn.transaction():
            story=await (await conn.execute("SELECT character_lock FROM story_projects WHERE id=%s AND user_id=%s FOR UPDATE",(chapter.story_id,owner))).fetchone()
            lock=decode(story['character_lock'])
            if lock.get('_movie_parent')!=movie or not lock.get('_movie_continuity'):raise ValueError('Invalid Movie chapter')
            lock['scene_settings'][str(missing)]=settings
            await conn.execute("UPDATE story_projects SET character_lock=%s::jsonb WHERE id=%s AND user_id=%s",(dumps(lock),chapter.story_id,owner))
            result=await story_store.generate_selected_scenes(owner,chapter.story_id,[{'scene_index':missing,'credit_limit':chapter.scenes[missing].credit_limit}],connection=conn)
            if not result or len(result['scenes'])!=1:raise RuntimeError('Incomplete Movie scene reservation.')
    except InsufficientCredits:
        await m._set(conn,row,'paused','insufficient_credits');return True
    except ValueError:
        await m._set(conn,row,'paused','generation_unavailable');return True
    await m._set(conn,row,'generating');return True
