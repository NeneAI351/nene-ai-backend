"""Persist scene sound preferences and invalidate stale scene jobs on edit."""
import os, uuid
import pytest
import pytest_asyncio
import database
import story_store

pytestmark=pytest.mark.asyncio

@pytest_asyncio.fixture(scope='session')
async def story_database():
    if not os.getenv('DATABASE_URL'):pytest.skip('DATABASE_URL required')
    await database.start_database()
    await database.initialize_schema()
    await story_store.initialize_story_schema()
    yield
    await database.close_database()

async def test_sound_round_trip_and_owner_isolation(story_database):
    owner,other=str(uuid.uuid4()),str(uuid.uuid4())
    async with database._pool.connection() as conn:
        await conn.execute('INSERT INTO users(id,email) VALUES (%s,%s)',(owner,f'story-{owner}@example.invalid'))
        await conn.commit()
    story=await story_store.create_story(owner,'River','Friends cross a river',None,{})
    scene={'scene_index':0,'prompt':'Opening','duration_seconds':6,'generate_audio':False,'sound_direction':'No sound'}
    saved=await story_store.save_scenes(owner,story['id'],[scene])
    assert saved['scenes'][0]['generate_audio'] is False
    assert saved['scenes'][0]['sound_direction']=='No sound'
    assert await story_store.get_story(other,story['id']) is None
    scene.update(generate_audio=True,sound_direction='River water')
    saved=await story_store.save_scenes(owner,story['id'],[scene])
    assert saved['scenes'][0]['generate_audio'] is True
    assert saved['scenes'][0]['sound_direction']=='River water'
    async with database._pool.connection() as conn:
        await conn.execute("UPDATE story_projects SET status='generating' WHERE id=%s",(story['id'],))
        await conn.commit()
    with pytest.raises(ValueError,match='cannot be edited'):
        await story_store.save_scenes(owner,story['id'],[scene])

async def test_long_scene_lengths_round_trip_and_schema_reinitializes(story_database):
    owner=str(uuid.uuid4())
    async with database._pool.connection() as conn:
        await conn.execute('INSERT INTO users(id,email) VALUES (%s,%s)',(owner,f'story-{owner}@example.invalid'))
        await conn.commit()
    story=await story_store.create_story(owner,'Long story','River scenes',None,{})
    scenes=[{'scene_index':i,'prompt':'Scene '+str(i),'duration_seconds':duration}
            for i,duration in enumerate([6,20,30])]
    saved=await story_store.save_scenes(owner,story['id'],scenes)
    assert [s['duration_seconds'] for s in saved['scenes']]==[6,20,30]
    await story_store.initialize_story_schema()
    saved=await story_store.get_story(owner,story['id'])
    assert [s['duration_seconds'] for s in saved['scenes']]==[6,20,30]

async def test_long_film_auto_assembly_waits_for_all_owned_clips_and_is_idempotent(story_database):
    import json
    owner=str(uuid.uuid4())
    async with database._pool.connection() as conn:
        await conn.execute('INSERT INTO users(id,email) VALUES (%s,%s)',(owner,f'film-{owner}@example.invalid'))
        await conn.commit()
    story=await story_store.create_story(owner,'One minute','Two scenes',None,{'auto_assemble':True,'film_aspect_ratio':'9:16'})
    await story_store.save_scenes(owner,story['id'],[{'scene_index':i,'prompt':'Scene '+str(i),'duration_seconds':30} for i in range(2)])
    ids=[str(uuid.uuid4()),str(uuid.uuid4())]
    async with database._pool.connection() as conn:
        for i,job in enumerate(ids):
            await conn.execute("""INSERT INTO generations(id,user_id,provider,generation_type,status,request,result)
                VALUES (%s,%s,'magic-hour','text-to-video',%s,%s::jsonb,%s::jsonb)""",
                (job,owner,'succeeded' if i==0 else 'running',json.dumps({'duration':30}),json.dumps({'object_key':f'generations/{job}/video.mp4'}) if i==0 else None))
        await conn.commit()
    for i,job in enumerate(ids):
        assert await story_store.link_scene_generation(owner,story['id'],i,job)
    await story_store.queue_ready_long_films()
    assert await story_store.get_assembly_job(owner,story['id']) is None
    async with database._pool.connection() as conn:
        await conn.execute("UPDATE generations SET status='succeeded',result=%s::jsonb WHERE id=%s",(json.dumps({'object_key':f'generations/{ids[1]}/video.mp4'}),ids[1]))
        await conn.commit()
    await story_store.queue_ready_long_films()
    first=await story_store.get_assembly_job(owner,story['id'])
    assert first and first['status']=='queued'
    await story_store.queue_ready_long_films()
    second=await story_store.get_assembly_job(owner,story['id'])
    assert first['id']==second['id']
