"""Independent Movie Studio queue; no generation outbox or credit operation."""
import hashlib,json,uuid
_LOCK=2041433841
LEASE_SECONDS=120
MAX_BACKLOG=20
MAX_ACTIVE=1
MAX_ATTEMPTS=3

def fingerprint(manifest):
    if not isinstance(manifest,list) or len(manifest) not in {10,20,30,60,120}:raise ValueError("invalid source manifest")
    ids=set();chapters=[]
    for i,x in enumerate(manifest):
        if not isinstance(x,dict) or set(x)!={'story_id','scene_index','generation_id','result_storage_key'}:raise ValueError("invalid source metadata")
        for k in ('story_id','generation_id'):uuid.UUID(str(x[k]))
        if x['generation_id'] in ids:raise ValueError("duplicate source")
        ids.add(x['generation_id'])
        if type(x['scene_index']) is not int or x['scene_index']!=i%10:raise ValueError("invalid scene order")
        if i%10==0:
            if x['story_id'] in chapters:raise ValueError("duplicate chapter")
            chapters.append(x['story_id'])
        elif x['story_id']!=chapters[-1]:raise ValueError("mixed chapter")
        if not isinstance(x['result_storage_key'],str) or not x['result_storage_key'] or len(x['result_storage_key'])>1024:raise ValueError("invalid source key")
    return hashlib.sha256(json.dumps(manifest,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def enqueue(conn,movie_id,owner_id):
    with conn.transaction(),conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)",(_LOCK,))
        cur.execute("SELECT user_id,source_manifest FROM movie_studio_movies WHERE id=%s AND user_id=%s AND status='ready_for_assembly' FOR UPDATE",(movie_id,owner_id))
        row=cur.fetchone()
        if not row:return False
        manifest=row[1];fp=fingerprint(manifest)
        cur.execute("SELECT owner_id,source_fingerprint FROM movie_assembly_jobs WHERE movie_id=%s",(movie_id,))
        existing=cur.fetchone()
        if existing:return str(existing[0])==str(owner_id) and existing[1]==fp
        cur.execute("SELECT count(*) FROM movie_assembly_jobs WHERE state IN ('queued','running')")
        if cur.fetchone()[0]>=MAX_BACKLOG:return False
        cur.execute("SELECT 1 FROM movie_assembly_jobs WHERE owner_id=%s AND state IN ('queued','running')",(owner_id,))
        if cur.fetchone():return False
        cur.execute("INSERT INTO movie_assembly_jobs(movie_id,owner_id,source_manifest,source_fingerprint) VALUES (%s,%s,%s::jsonb,%s)",(movie_id,owner_id,json.dumps(manifest),fp))
        return True

def claim(conn,movie_id=None,*,dispatch_id=None):
    if dispatch_id is not None:
        dispatch_id=str(uuid.UUID(str(dispatch_id)))
        if movie_id is None:raise ValueError("Dispatch requires a movie")
    token=str(uuid.uuid4())
    with conn.transaction(),conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)",(_LOCK,))
        cur.execute("""UPDATE movie_assembly_jobs SET state=CASE WHEN cancelled THEN 'cancelled' WHEN attempts>=3 THEN 'failed' ELSE 'queued' END, token=NULL,lease_until=NULL,eligible_at=now()+interval '10 seconds' WHERE state='running' AND lease_until<=now()""")
        cur.execute("UPDATE movie_assembly_jobs SET state='cancelled' WHERE state='queued' AND cancelled")
        cur.execute("SELECT count(*) FROM movie_assembly_jobs WHERE state='running'")
        if cur.fetchone()[0]>=MAX_ACTIVE:return None
        scope="AND movie_id=%s" if movie_id else ""
        params=(movie_id,) if movie_id else ()
        if dispatch_id is not None:
            scope+=""" AND EXISTS(SELECT 1 FROM movie_assembly_dispatch d
                WHERE d.request_id=%s AND d.movie_id=movie_assembly_jobs.movie_id
                AND d.owner_id=movie_assembly_jobs.owner_id
                AND d.source_fingerprint=movie_assembly_jobs.source_fingerprint
                AND d.attempt=movie_assembly_jobs.attempts+1
                AND d.state IN ('starting','accepted','unknown'))
                AND EXISTS(SELECT 1 FROM users u WHERE u.id=movie_assembly_jobs.owner_id AND u.status='active')"""
            params+=(dispatch_id,)
        cur.execute("""WITH selected AS (SELECT movie_id FROM movie_assembly_jobs
            WHERE state='queued' AND NOT cancelled AND eligible_at<=now() """+scope+"""
            ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1)
            UPDATE movie_assembly_jobs j SET state='running',attempts=attempts+1,token=%s,lease_until=now()+(%s * interval '1 second')
            FROM selected s WHERE j.movie_id=s.movie_id
            RETURNING j.movie_id,j.owner_id,j.source_manifest,j.source_fingerprint,j.attempts""",params+(token,LEASE_SECONDS))
        row=cur.fetchone()
        return dict(zip(("movie_id","owner_id","manifest","fingerprint","attempts"),row),token=token) if row else None

def renew(conn,job):
    with conn.transaction(),conn.cursor() as cur:
        cur.execute("""UPDATE movie_assembly_jobs SET lease_until=now()+(%s * interval '1 second')
        WHERE movie_id=%s AND owner_id=%s AND token=%s AND source_fingerprint=%s AND state='running' AND NOT cancelled AND lease_until>now()""",
        (LEASE_SECONDS,job['movie_id'],job['owner_id'],job['token'],job['fingerprint']))
        return cur.rowcount==1

def finish(conn,job,*,result=None,retry=False):
    with conn.transaction(),conn.cursor() as cur:
        status='succeeded' if result is not None else 'queued' if retry and job['attempts']<MAX_ATTEMPTS else 'failed'
        cur.execute("""UPDATE movie_assembly_jobs SET state=CASE WHEN cancelled THEN 'cancelled' ELSE %s END,
        token=NULL,lease_until=NULL,result_manifest=CASE WHEN cancelled THEN NULL ELSE %s::jsonb END,eligible_at=now()+interval '10 seconds'
        WHERE movie_id=%s AND owner_id=%s AND token=%s AND source_fingerprint=%s AND state='running' AND lease_until>now() RETURNING state""",
        (status,json.dumps(result),job['movie_id'],job['owner_id'],job['token'],job['fingerprint']))
        row=cur.fetchone();return row[0] if row else None

def checkpoint_commit(conn,job,index,manifest):
    """Chunk upload precedes transaction. Only currently fenced lease may expose checkpoint."""
    with conn.transaction(),conn.cursor() as cur:
        cur.execute("""SELECT 1 FROM movie_assembly_jobs WHERE movie_id=%s AND owner_id=%s AND token=%s
          AND source_fingerprint=%s AND state='running' AND NOT cancelled AND lease_until>now() FOR UPDATE""",
          (job['movie_id'],job['owner_id'],job['token'],job['fingerprint']))
        if not cur.fetchone():return False
        cur.execute("""INSERT INTO movie_assembly_checkpoints(movie_id,owner_id,source_fingerprint,chapter_index,manifest)
          VALUES(%s,%s,%s,%s,%s::jsonb) ON CONFLICT(movie_id,chapter_index) DO NOTHING""",
          (job['movie_id'],job['owner_id'],job['fingerprint'],index,json.dumps(manifest)))
        cur.execute("""SELECT manifest FROM movie_assembly_checkpoints WHERE movie_id=%s AND owner_id=%s
          AND source_fingerprint=%s AND chapter_index=%s""",(job['movie_id'],job['owner_id'],job['fingerprint'],index))
        row=cur.fetchone()
        return bool(row and row[0]==manifest)

def checkpoint_list(conn,job):
    with conn.transaction(),conn.cursor() as cur:
        cur.execute("""SELECT c.chapter_index,c.manifest FROM movie_assembly_checkpoints c
          JOIN movie_assembly_jobs j ON j.movie_id=c.movie_id AND j.owner_id=c.owner_id
          AND j.source_fingerprint=c.source_fingerprint WHERE j.movie_id=%s AND j.owner_id=%s
          AND j.source_fingerprint=%s AND j.token=%s AND j.state='running' AND NOT j.cancelled
          AND j.lease_until>now() ORDER BY c.chapter_index""",
          (job['movie_id'],job['owner_id'],job['fingerprint'],job['token']))
        return dict(cur.fetchall())
