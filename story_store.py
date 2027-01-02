"""Durable, owner-scoped Story -> Video project and scene persistence."""
from __future__ import annotations
import json
from contextlib import asynccontextmanager
import uuid
from typing import Any
import database

MAX_SCENES = 50
MAX_SCENE_BYTES = 24_000

def _movie_owned(story):
    if not story: return False
    lock=story.get("character_lock") or {}
    if isinstance(lock,str): lock=json.loads(lock)
    return bool(lock.get("_movie_parent"))

async def initialize_story_schema() -> None:
    if database._pool is None:
        return
    async with database._pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS story_projects (
              id UUID PRIMARY KEY,
              user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              project_id UUID REFERENCES projects(id) ON DELETE SET NULL,
              title TEXT NOT NULL,
              prompt TEXT NOT NULL,
              character_lock JSONB NOT NULL DEFAULT '{}'::jsonb,
              status TEXT NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft','generating','assembling','completed','failed')),
              final_generation_id UUID REFERENCES generations(id) ON DELETE SET NULL,
              final_object_key TEXT,
              error_code TEXT,
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_story_projects_owner_updated ON story_projects(user_id, updated_at DESC)")
            await conn.execute("""CREATE INDEX IF NOT EXISTS idx_story_long_film_ready
                ON story_projects(updated_at) WHERE status='generating' AND character_lock->>'auto_assemble'='true'""")
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS story_scenes (
              id UUID PRIMARY KEY,
              story_id UUID NOT NULL REFERENCES story_projects(id) ON DELETE CASCADE,
              user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              scene_index INTEGER NOT NULL CHECK (scene_index >= 0 AND scene_index < 50),
              prompt TEXT NOT NULL,
              duration_seconds INTEGER NOT NULL CHECK (duration_seconds IN (6,8,10,20,30)),
              status TEXT NOT NULL DEFAULT 'planned'
                CHECK (status IN ('planned','queued','generating','succeeded','failed')),
              generation_id UUID REFERENCES generations(id) ON DELETE SET NULL,
              result_object_key TEXT,
              error_code TEXT,
              updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              UNIQUE(story_id, scene_index)
            )""")
            # Idempotent migration: expand only the original 6/8/10 check.
            # Replacing it in a transaction preserves all existing rows and indexes.
            await conn.execute("""DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM pg_constraint
                           WHERE conrelid='story_scenes'::regclass
                             AND conname='story_scenes_duration_seconds_check'
                             AND pg_get_constraintdef(oid) NOT LIKE '%30%') THEN
                    ALTER TABLE story_scenes DROP CONSTRAINT story_scenes_duration_seconds_check;
                    ALTER TABLE story_scenes ADD CONSTRAINT story_scenes_duration_seconds_check
                        CHECK (duration_seconds IN (6,8,10,20,30));
                END IF;
            END $$""")
            await conn.execute("ALTER TABLE story_scenes ADD COLUMN IF NOT EXISTS generate_audio BOOLEAN NOT NULL DEFAULT TRUE")
            await conn.execute("ALTER TABLE story_scenes ADD COLUMN IF NOT EXISTS sound_direction TEXT NOT NULL DEFAULT ''")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_story_scenes_owner_story ON story_scenes(user_id, story_id, scene_index)")
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS story_assembly_jobs (
              id UUID PRIMARY KEY,
              story_id UUID NOT NULL REFERENCES story_projects(id) ON DELETE CASCADE,
              user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              status TEXT NOT NULL DEFAULT 'queued'
                CHECK (status IN ('queued','running','succeeded','failed')),
              idempotency_key TEXT NOT NULL,
              output_object_key TEXT,
              error_code TEXT,
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              UNIQUE(user_id, idempotency_key)
            )""")
            await conn.execute("ALTER TABLE story_assembly_jobs ADD COLUMN IF NOT EXISTS lease_owner TEXT")
            await conn.execute("ALTER TABLE story_assembly_jobs ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ")
            await conn.execute("ALTER TABLE story_assembly_jobs ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_story_assembly_claim ON story_assembly_jobs(status, lease_expires_at, created_at)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_story_assembly_owner_story ON story_assembly_jobs(user_id, story_id, created_at DESC)")

async def create_story(user_id: str, title: str, prompt: str, project_id: str|None, character_lock: dict[str,Any]) -> dict[str,Any]:
    story_id = str(uuid.uuid4())
    async with database._pool.connection() as conn:
        async with conn.transaction():
            if project_id:
                owned = await (await conn.execute("SELECT id FROM projects WHERE id=%s AND user_id=%s AND status='active' FOR KEY SHARE",(project_id,user_id))).fetchone()
                if not owned:
                    return None
            row = await (await conn.execute("""INSERT INTO story_projects
                (id,user_id,project_id,title,prompt,character_lock)
                VALUES (%s,%s,%s,%s,%s,%s::jsonb)
                RETURNING id::text,user_id::text,project_id::text,title,prompt,character_lock,status,final_generation_id::text,final_object_key,created_at,updated_at""",
                (story_id,user_id,project_id,title.strip(),prompt.strip(),json.dumps(character_lock)))).fetchone()
            return row

async def list_stories(user_id: str, limit: int=30) -> list[dict[str,Any]]:
    return await database.fetch_all("""SELECT id::text,project_id::text,title,prompt,status,
      final_generation_id::text,final_object_key,error_code,created_at,updated_at
      FROM story_projects WHERE user_id=%s AND NOT (character_lock ? '_movie_parent') ORDER BY updated_at DESC LIMIT %s""",(user_id,limit))

async def get_story(user_id: str, story_id: str) -> dict[str,Any]|None:
    story = await database.fetch_one("""SELECT id::text,user_id::text,project_id::text,title,prompt,
      character_lock,status,final_generation_id::text,final_object_key,error_code,created_at,updated_at
      FROM story_projects WHERE id=%s AND user_id=%s AND NOT (character_lock ? '_movie_parent')""",(story_id,user_id))
    if not story:
        return None
    story["scenes"] = await database.fetch_all("""SELECT s.id::text,s.scene_index,s.prompt,s.duration_seconds,s.generate_audio,s.sound_direction,
      CASE WHEN g.status='succeeded' THEN 'succeeded'
           WHEN g.status='failed' THEN 'failed'
           WHEN g.status IN ('submitting','submitted','running','submission_unknown') THEN 'generating'
           WHEN g.status='queued' THEN 'queued'
           ELSE s.status END AS status,
      s.generation_id::text,g.request AS generation_request,COALESCE(s.result_object_key,g.result->>'object_key') AS result_object_key,
      CASE WHEN g.status='failed' THEN COALESCE(g.error->>'code',s.error_code) ELSE s.error_code END AS error_code,
      s.created_at,s.updated_at
      FROM story_scenes s
      LEFT JOIN generations g ON g.id=s.generation_id AND g.user_id=s.user_id
      WHERE s.story_id=%s AND s.user_id=%s ORDER BY s.scene_index""",(story_id,user_id))
    return story

async def save_scenes(user_id: str, story_id: str, scenes: list[dict[str,Any]]) -> dict[str,Any]|None:
    async with database._pool.connection() as conn:
        async with conn.transaction():
            story = await (await conn.execute("SELECT id,status,character_lock FROM story_projects WHERE id=%s AND user_id=%s FOR UPDATE",(story_id,user_id))).fetchone()
            if not story:
                return None
            if _movie_owned(story):
                raise ValueError("Movie chapters are immutable.")
            if story.get("status") != "draft":
                raise ValueError("Scenes cannot be edited after generation starts. Create a new story plan.")
            for scene in scenes:
                scene_id = str(uuid.uuid4())
                await conn.execute("""INSERT INTO story_scenes
                    (id,story_id,user_id,scene_index,prompt,duration_seconds,generate_audio,sound_direction)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT(story_id,scene_index) DO UPDATE SET
                      prompt=EXCLUDED.prompt,duration_seconds=EXCLUDED.duration_seconds,generate_audio=EXCLUDED.generate_audio,sound_direction=EXCLUDED.sound_direction,
                      status=CASE WHEN story_scenes.prompt=EXCLUDED.prompt
                        AND story_scenes.duration_seconds=EXCLUDED.duration_seconds
                        AND story_scenes.generate_audio=EXCLUDED.generate_audio
                        AND story_scenes.sound_direction=EXCLUDED.sound_direction
                        THEN story_scenes.status ELSE 'planned' END,
                      generation_id=CASE WHEN story_scenes.prompt=EXCLUDED.prompt
                        AND story_scenes.duration_seconds=EXCLUDED.duration_seconds
                        AND story_scenes.generate_audio=EXCLUDED.generate_audio
                        AND story_scenes.sound_direction=EXCLUDED.sound_direction
                        THEN story_scenes.generation_id ELSE NULL END,
                      result_object_key=CASE WHEN story_scenes.prompt=EXCLUDED.prompt
                        AND story_scenes.duration_seconds=EXCLUDED.duration_seconds
                        AND story_scenes.generate_audio=EXCLUDED.generate_audio
                        AND story_scenes.sound_direction=EXCLUDED.sound_direction
                        THEN story_scenes.result_object_key ELSE NULL END,
                      error_code=NULL,updated_at=NOW()""",
                    (scene_id,story_id,user_id,scene["scene_index"],scene["prompt"],scene["duration_seconds"],scene.get("generate_audio",True),scene.get("sound_direction","")))
            await conn.execute("DELETE FROM story_scenes WHERE story_id=%s AND user_id=%s AND scene_index >= %s",
                               (story_id,user_id,len(scenes)))
            await conn.execute("UPDATE story_projects SET updated_at=NOW() WHERE id=%s AND user_id=%s",(story_id,user_id))
    return await get_story(user_id,story_id)

async def link_scene_generation(user_id: str, story_id: str, scene_index: int, generation_id: str) -> bool:
    async with database._pool.connection() as conn:
        async with conn.transaction():
            import media_retention
            if media_retention._ready:
                if not await media_retention.owner_fence(conn,user_id): return False
                if not await media_retention.can_reference(conn,user_id,generation_id): return False
            owned = await (await conn.execute("SELECT id FROM generations WHERE id=%s AND user_id=%s",(generation_id,user_id))).fetchone()
            if not owned:
                return False
            row = await (await conn.execute("""UPDATE story_scenes SET generation_id=%s,status='queued',updated_at=NOW()
                WHERE story_id=%s AND user_id=%s AND scene_index=%s AND NOT EXISTS (SELECT 1 FROM story_projects p WHERE p.id=story_scenes.story_id AND p.character_lock ? '_movie_parent') RETURNING id""",(generation_id,story_id,user_id,scene_index))).fetchone()
            if row:
                await conn.execute("UPDATE story_projects SET status='generating',updated_at=NOW() WHERE id=%s AND user_id=%s",(story_id,user_id))
            return bool(row)

async def delete_story(user_id: str, story_id: str) -> bool:
    row = await database.fetch_one("DELETE FROM story_projects WHERE id=%s AND user_id=%s AND NOT (character_lock ? '_movie_parent') RETURNING id",(story_id,user_id))
    return row is not None

async def queue_assembly(user_id: str, story_id: str, idempotency_key: str, *, retry_failed: bool = True) -> dict[str,Any]|None:
    key=idempotency_key.strip()
    if not key or len(key)>160:
        raise ValueError("Invalid idempotency key.")
    async with database._pool.connection() as conn:
        async with conn.transaction():
            story=await (await conn.execute("""SELECT id::text,status,final_object_key
              FROM story_projects WHERE id=%s AND user_id=%s AND NOT (character_lock ? '_movie_parent') FOR UPDATE""",(story_id,user_id))).fetchone()
            if not story:
                return None
            if story.get("status")=="completed" and story.get("final_object_key"):
                return {"story_id":story_id,"status":"succeeded","output_object_key":story["final_object_key"]}
            existing=await (await conn.execute("""SELECT id::text,story_id::text,status,output_object_key,error_code
              FROM story_assembly_jobs WHERE user_id=%s AND idempotency_key=%s""",(user_id,key))).fetchone()
            if existing:
                if existing["story_id"] != story_id:
                    raise ValueError("Idempotency key was already used for another story.")
                if existing["status"] == "failed" and retry_failed:
                    await conn.execute("""UPDATE story_assembly_jobs SET status='queued',
                      error_code=NULL,lease_owner=NULL,lease_expires_at=NULL,updated_at=NOW()
                      WHERE id=%s AND user_id=%s""",(existing["id"],user_id))
                    await conn.execute("UPDATE story_projects SET status='assembling',error_code=NULL,updated_at=NOW() WHERE id=%s AND user_id=%s",(story_id,user_id))
                    existing["status"]="queued"
                    existing["error_code"]=None
                return existing
            scenes=await (await conn.execute("""SELECT s.scene_index,g.status AS generation_status,
              COALESCE(s.result_object_key,g.result->>'object_key') AS object_key
              FROM story_scenes s LEFT JOIN generations g ON g.id=s.generation_id AND g.user_id=s.user_id
              WHERE s.story_id=%s AND s.user_id=%s ORDER BY s.scene_index FOR UPDATE OF s""",(story_id,user_id))).fetchall()
            if not scenes or len(scenes)>MAX_SCENES:
                raise ValueError("Story has no valid scene list.")
            if [r["scene_index"] for r in scenes]!=list(range(len(scenes))):
                raise ValueError("Story scenes must be complete and ordered.")
            if any(r["generation_status"]!="succeeded" or not r["object_key"] for r in scenes):
                raise ValueError("Every scene must finish successfully before assembly.")
            job_id=str(uuid.uuid4())
            row=await (await conn.execute("""INSERT INTO story_assembly_jobs
              (id,story_id,user_id,status,idempotency_key)
              VALUES (%s,%s,%s,'queued',%s)
              ON CONFLICT(user_id,idempotency_key) DO NOTHING
              RETURNING id::text,status,output_object_key,error_code""",
              (job_id,story_id,user_id,key))).fetchone()
            if not row:
                row=await (await conn.execute("""SELECT id::text,story_id::text,status,output_object_key,error_code
                  FROM story_assembly_jobs WHERE user_id=%s AND idempotency_key=%s""",(user_id,key))).fetchone()
            await conn.execute("UPDATE story_projects SET status='assembling',error_code=NULL,updated_at=NOW() WHERE id=%s AND user_id=%s",(story_id,user_id))
            return {"story_id":story_id,**row}

async def queue_ready_long_films(limit: int = 3) -> int:
    """Recover opted-in 1/2/5-minute films without needing an open browser.

    The same story lock and stable assembly key used by the app prevent a
    race between the browser and worker from creating two assembly jobs.
    Only fully completed 30-second scene batches become eligible.
    """
    rows = await database.fetch_all("""SELECT p.id::text, p.user_id::text
      FROM story_projects p
      WHERE p.status='generating' AND p.character_lock->>'auto_assemble'='true'
        AND (SELECT count(*) FROM story_scenes s
             WHERE s.story_id=p.id AND s.user_id=p.user_id) IN (2,4,10)
        AND NOT EXISTS (
            SELECT 1 FROM story_scenes s
              LEFT JOIN generations g ON g.id=s.generation_id AND g.user_id=s.user_id
            WHERE s.story_id=p.id AND s.user_id=p.user_id
              AND (s.duration_seconds<>30 OR g.status IS DISTINCT FROM 'succeeded'
                   OR COALESCE(s.result_object_key,g.result->>'object_key') IS NULL))
      ORDER BY p.updated_at ASC LIMIT %s""", (limit,))
    for row in rows:
        await queue_assembly(row["user_id"], row["id"], f"story:{row['id']}:assembly:v1",retry_failed=False)
    return len(rows)


async def get_assembly_job(user_id: str, story_id: str) -> dict[str,Any]|None:
    return await database.fetch_one("""SELECT id::text,status,output_object_key,error_code,created_at,updated_at
      FROM story_assembly_jobs WHERE story_id=%s AND user_id=%s
      ORDER BY created_at DESC LIMIT 1""",(story_id,user_id))


async def retry_scene(user_id, story_id, scene_index, failed_id, credit_limit):
    """Serialize retries across tabs; reserve once even if linking crashes.

    Only confirmed failed, uncharged work is eligible. Unknown submissions are
    never resubmitted. Release uses the worker's idempotent settlement key.
    """
    import os
    from decimal import Decimal
    from generation_service import create_reserved_generation
    from wallet_store import wallet_release
    if os.getenv("NENE_DURABLE_GENERATION_CREATE_ENABLED", "").lower() != "true":
        raise ValueError("Story generation is temporarily unavailable.")
    async with database._pool.connection() as conn:
        async with conn.transaction():
            parent_story = await (await conn.execute("SELECT character_lock FROM story_projects WHERE id=%s AND user_id=%s FOR UPDATE",(story_id,user_id))).fetchone()
            if _movie_owned(parent_story): raise ValueError("Movie chapter retry requires Movie Studio.")
            scene = await (await conn.execute("""SELECT generation_id::text FROM story_scenes
                WHERE story_id=%s AND user_id=%s AND scene_index=%s FOR UPDATE""",
                (story_id,user_id,scene_index))).fetchone()
            if not scene: return None
            key = "story-retry:" + failed_id
            prior = await (await conn.execute("""SELECT generation_id::text FROM generation_requests
                WHERE user_id=%s AND idempotency_key=%s""",(user_id,key))).fetchone()
            if scene["generation_id"] != failed_id:
                if prior and prior["generation_id"] == scene["generation_id"]:
                    return {"generation_id": scene["generation_id"], "duplicate": True}
                raise ValueError("The scene changed. Refresh its saved progress before retrying.")
            failed = await (await conn.execute("""SELECT status,request,credits_reserved,credits_charged
                FROM generations WHERE id=%s AND user_id=%s""",(failed_id,user_id))).fetchone()
            if not failed or failed["status"] != "failed" or Decimal(failed["credits_charged"]) != 0:
                raise ValueError("Only a confirmed failed, uncharged scene can be retried.")
            if Decimal(failed["credits_reserved"]) > 0:
                await wallet_release(user_id, Decimal(failed["credits_reserved"]), failed_id, "generation-failed", connection=conn)
            req = failed["request"]
            result = await create_reserved_generation(user_id,key,prompt=req["prompt"],provider=req["provider"],
                model=req["model"],resolution=req["resolution"],duration_seconds=req["duration"],
                generation_type=req["type"],aspect_ratio=req.get("aspect_ratio"),
                source_image_id=req.get("source_image_id"),generate_audio=req.get("generate_audio",True),
                connection=conn,credit_limit=credit_limit,ltx_available=bool(os.getenv("LTX_API_KEY","").strip()) and
                os.getenv("NENE_LTX_VIDEO_ENABLED","true").lower()=="true")
            await conn.execute("""UPDATE story_scenes SET generation_id=%s,status='queued',error_code=NULL,
                result_object_key=NULL,updated_at=NOW() WHERE story_id=%s AND user_id=%s AND scene_index=%s""",
                (result["generation_id"],story_id,user_id,scene_index))
            await conn.execute("UPDATE story_projects SET status='generating',error_code=NULL,updated_at=NOW() WHERE id=%s AND user_id=%s",(story_id,user_id))
            return result

@asynccontextmanager
async def _batch_connection(connection):
    if connection is not None:
        yield connection
    else:
        async with database._pool.connection() as conn:
            yield conn

async def generate_selected_scenes(user_id, story_id, selections, *, connection=None):
    """Reserve every selected NEW scene atomically; replay linked jobs without charge.

    The story row serializes batches across tabs/devices. Outbox jobs are not
    visible to workers until the entire transaction (including wallet) commits.
    """
    import os
    from decimal import Decimal
    from generation_service import create_reserved_generation
    if os.getenv('NENE_DURABLE_GENERATION_CREATE_ENABLED','').lower() != 'true':
        raise ValueError('Story generation is temporarily unavailable.')
    results=[]
    async with _batch_connection(connection) as conn:
        async with conn.transaction():
            story=await (await conn.execute('SELECT character_lock,status FROM story_projects WHERE id=%s AND user_id=%s FOR UPDATE',(story_id,user_id))).fetchone()
            if not story:return None
            lock=story['character_lock']
            if isinstance(lock,str):lock=json.loads(lock)
            if lock.get('_movie_parent') and connection is None:
                raise ValueError('Movie chapters can only be generated through Movie Studio.')
            settings=lock.get('scene_settings',{})
            if not isinstance(settings,dict):raise ValueError('Saved scene settings are unavailable.')
            from pricing import quote
            from paid_access import video_available
            from generation_service import InsufficientCredits
            required=Decimal('0')
            for selected in selections:
                scene=await (await conn.execute('SELECT duration_seconds,generation_id FROM story_scenes WHERE story_id=%s AND user_id=%s AND scene_index=%s FOR UPDATE',(story_id,user_id,selected['scene_index']))).fetchone()
                if not scene:raise ValueError('Selected scene does not exist.')
                if scene['generation_id']:continue
                req=settings.get(str(selected['scene_index']))
                if not isinstance(req,dict):raise ValueError('This older story needs its original device to continue.')
                amount=Decimal(str(quote(req['provider'],req['model'],req['resolution'],scene['duration_seconds'])['recommended_credits']))
                if amount>Decimal(str(selected['credit_limit'])):raise ValueError('The price increased. Review the current price before generating.')
                required+=amount
            if required:
                wallet=await (await conn.execute('SELECT available_credits,reserved_credits,lifetime_consumed FROM wallets WHERE user_id=%s FOR UPDATE',(user_id,))).fetchone()
                available=await video_available(conn,user_id,wallet) if wallet else Decimal('0')
                if available<required:raise InsufficientCredits(f'You need {required-available} more paid credits for the selected scenes. Buy credits or select fewer scenes. No new scenes in this batch were started or charged.')
            for selected in sorted(selections,key=lambda s:s['scene_index']):
                index=selected['scene_index']
                scene=await (await conn.execute('SELECT prompt,duration_seconds,generate_audio,generation_id::text FROM story_scenes WHERE story_id=%s AND user_id=%s AND scene_index=%s FOR UPDATE',(story_id,user_id,index))).fetchone()
                if not scene:raise ValueError('Selected scene does not exist.')
                if scene['generation_id']:
                    results.append({'scene_index':index,'generation_id':scene['generation_id'],'duplicate':True})
                    continue
                req=settings.get(str(index))
                if not isinstance(req,dict):raise ValueError('This older story needs its original device to continue.')
                result=await create_reserved_generation(user_id,f'story:{story_id}:scene:{index}:v1',
                    prompt=scene['prompt'],provider=req['provider'],model=req['model'],resolution=req['resolution'],
                    duration_seconds=scene['duration_seconds'],generation_type=req['type'],
                    aspect_ratio=req.get('aspect_ratio'),source_image_id=req.get('source_image_id'),
                    generate_audio=scene['generate_audio'],credit_limit=Decimal(str(selected['credit_limit'])),connection=conn,
                    ltx_available=bool(os.getenv('LTX_API_KEY','').strip()) and os.getenv('NENE_LTX_VIDEO_ENABLED','true').lower()=='true')
                await conn.execute("UPDATE story_scenes SET generation_id=%s,status='queued',updated_at=NOW() WHERE story_id=%s AND user_id=%s AND scene_index=%s",(result['generation_id'],story_id,user_id,index))
                results.append({'scene_index':index,'generation_id':result['generation_id'],'duplicate':result.get('duplicate',False)})
            if story['status']!='completed':
                await conn.execute("UPDATE story_projects SET status='generating',updated_at=NOW() WHERE id=%s AND user_id=%s",(story_id,user_id))
    return {'scenes':results}
