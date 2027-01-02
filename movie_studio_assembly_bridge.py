"""Private async adapter for the dedicated assembly queue.

Uses its existing advisory lock and exact immutable source fingerprint contract.
No provider calls, paid Workflow dispatch, storage writes or credit operations.
"""
from __future__ import annotations
import json
import database
from movie_assembly_queue import _LOCK,MAX_BACKLOG,fingerprint

def _manifest(value):return json.loads(value) if isinstance(value,str) else value

async def admit_one():
    """One atomic bounded admission, identical lock order and caps as sync worker queue."""
    async with database._pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(%s)",(_LOCK,))
            # Prefer only eligible owners. Skip backlog instead of blocking generation.
            capacity=await (await conn.execute("SELECT COUNT(*) AS n FROM movie_assembly_jobs WHERE state IN ('queued','running')")).fetchone()
            if capacity['n']>=MAX_BACKLOG:return False
            parent=await (await conn.execute("""SELECT m.id::text,m.user_id::text,m.minutes,m.completed_scenes,m.source_manifest
              FROM movie_studio_movies m
              WHERE m.status='ready_for_assembly' AND NOT EXISTS(
                SELECT 1 FROM movie_assembly_jobs j WHERE j.owner_id=m.user_id AND j.movie_id<>m.id AND j.state IN ('queued','running'))
              ORDER BY m.updated_at,m.id LIMIT 1 FOR UPDATE OF m SKIP LOCKED""")).fetchone()
            if not parent:return False
            movie,user=parent['id'],parent['user_id']
            from movie_lifecycle import try_active
            if not await try_active(conn,user):return False
            manifest=_manifest(parent['source_manifest'])
            try:
                if parent['completed_scenes']!=parent['minutes']*2 or len(manifest)!=parent['completed_scenes']:
                    raise ValueError("incomplete movie checkpoint")
                fp=fingerprint(manifest)
            except (ValueError,TypeError,KeyError):
                await conn.execute("UPDATE movie_studio_movies SET status='paused',reason='checkpoint_integrity_failed',updated_at=NOW() WHERE id=%s AND user_id=%s",(movie,user))
                return True
            old=await (await conn.execute("SELECT owner_id::text,source_fingerprint,source_manifest,state FROM movie_assembly_jobs WHERE movie_id=%s FOR UPDATE",(movie,))).fetchone()
            if old:
                if old['owner_id']!=user or old['source_fingerprint']!=fp or _manifest(old['source_manifest'])!=manifest:
                    await conn.execute("UPDATE movie_studio_movies SET status='paused',reason='checkpoint_integrity_failed',updated_at=NOW() WHERE id=%s AND user_id=%s",(movie,user))
                    return True
                status={'failed':'failed','cancelled':'cancelled'}.get(old['state'],'assembling')
            else:
                await conn.execute("INSERT INTO movie_assembly_jobs(movie_id,owner_id,source_manifest,source_fingerprint) VALUES (%s,%s,%s::jsonb,%s)",(movie,user,json.dumps(manifest),fp))
                status='assembling'
            await conn.execute("UPDATE movie_studio_movies SET status=%s,reason=NULL,updated_at=NOW() WHERE id=%s AND user_id=%s",(status,movie,user))
            return True

async def reflect_terminal_one():
    """A successful queue result alone is not a verified published output."""
    async with database._pool.connection() as conn:
        async with conn.transaction():
            parent=await (await conn.execute("""SELECT m.id::text,m.user_id::text,j.state FROM movie_studio_movies m
                JOIN movie_assembly_jobs j ON j.movie_id=m.id AND j.owner_id=m.user_id
                WHERE m.status='assembling' AND j.state IN ('failed','cancelled')
                ORDER BY m.updated_at,m.id LIMIT 1 FOR UPDATE OF m SKIP LOCKED""")).fetchone()
            if not parent:return False
            await conn.execute("""UPDATE movie_studio_movies SET status=%s,reason=%s,updated_at=NOW() WHERE id=%s AND user_id=%s""",
                (parent['state'],'assembly_failed' if parent['state']=='failed' else None,parent['id'],parent['user_id']))
            return True

async def cancel_locked(conn,row):
    """Parent row is already locked. Stop queue only, never change settled credits."""
    movie,user=row['id'],row['user_id']
    job=await (await conn.execute("SELECT state FROM movie_assembly_jobs WHERE movie_id=%s AND owner_id=%s FOR UPDATE",(movie,user))).fetchone()
    if not job:
        status='cancelled';reason=None
    elif job['state']=='succeeded':
        raise ValueError("Final assembly already finished; no further work can be cancelled.")
    elif job['state'] in ('failed','cancelled'):
        status=job['state'];reason=None
    else:
        await conn.execute("""UPDATE movie_assembly_jobs SET cancelled=TRUE,
              state=CASE WHEN state='queued' THEN 'cancelled' ELSE state END
              WHERE movie_id=%s AND owner_id=%s""",(movie,user))
        status='cancelled' if job['state']=='queued' else 'assembling'
        reason='assembly_cancel_requested' if status=='assembling' else None
    await conn.execute("UPDATE movie_studio_movies SET status=%s,reason=%s,updated_at=NOW() WHERE id=%s AND user_id=%s",(status,reason,movie,user))

async def publish_success_one():
    """Only private verified queue output; no network or movie bytes on parent worker."""
    row=await database.fetch_one("""SELECT m.id::text,m.user_id::text,j.source_fingerprint,j.result_manifest
      FROM movie_studio_movies m JOIN movie_assembly_jobs j ON j.movie_id=m.id AND j.owner_id=m.user_id
      JOIN users u ON u.id=m.user_id
      WHERE m.status='assembling' AND u.status='active' AND j.state='succeeded' AND NOT j.cancelled
      ORDER BY m.updated_at,m.id LIMIT 1""",())
    if not row:return False
    from movie_studio import publish_verified_output
    return await publish_verified_output(row['user_id'],row['id'],row['source_fingerprint'],_manifest(row['result_manifest']))
