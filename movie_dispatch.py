"""Private, explicit-only launch ledger for Render assembly tasks."""
import os,re,uuid
from movie_assembly_queue import _LOCK

RUN_ID=re.compile(r"trn-[A-Za-z0-9-]{6,100}$")
def reserve_dispatch(conn):
    """Persist one launch intent before external communication."""
    with conn.transaction(),conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)",(_LOCK,))
        # One uncertain start or accepted active run globally blocks new
        # paid starts until reconciled, preventing duplicate charges.
        cur.execute("SELECT 1 FROM movie_assembly_dispatch WHERE state IN ('starting','accepted','unknown') LIMIT 1")
        if cur.fetchone():return None
        cur.execute("""SELECT j.movie_id,j.owner_id,j.source_fingerprint,j.attempts+1
          FROM movie_assembly_jobs j JOIN users u ON u.id=j.owner_id
          WHERE j.state='queued' AND NOT j.cancelled AND j.attempts<3 AND u.status='active' AND j.eligible_at<=now()
          AND NOT EXISTS(SELECT 1 FROM movie_assembly_dispatch d WHERE d.movie_id=j.movie_id AND d.attempt=j.attempts+1)
          ORDER BY j.created_at LIMIT 1 FOR UPDATE OF j SKIP LOCKED""")
        row=cur.fetchone()
        if not row:return None
        movie,owner,fp,attempt=row;request=str(uuid.uuid4())
        cur.execute("""INSERT INTO movie_assembly_dispatch(movie_id,owner_id,source_fingerprint,attempt,request_id,state)
          VALUES(%s,%s,%s,%s,%s,'starting')""",(movie,owner,fp,attempt,request))
        return dict(movie_id=str(movie),owner_id=str(owner),fingerprint=fp,attempt=attempt,request_id=request)
def record_result(conn,request,run_id=None):
    if run_id is not None and not RUN_ID.fullmatch(run_id):raise ValueError("Unexpected render run ID")
    with conn.transaction(),conn.cursor() as cur:
        cur.execute("""UPDATE movie_assembly_dispatch SET state=%s,remote_run_id=%s,updated_at=now()
            WHERE request_id=%s AND state='starting' RETURNING request_id""",("accepted" if run_id else "unknown",run_id,request["request_id"]))
        return cur.fetchone() is not None
def dispatch_one(connection,client):
    if os.getenv("MOVIE_WORKFLOW_DISPATCH_ENABLED")!="1":return {"status":"disabled"}
    slug=os.getenv("MOVIE_WORKFLOW_SLUG","")
    if not re.fullmatch(r"[a-z0-9-]{1,100}",slug):raise ValueError("Invalid workflow target")
    with connection() as conn:request=reserve_dispatch(conn)
    if not request:return {"status":"idle"}
    # Do not retry if request outcome is ambiguous. The persisted intent
    # blocks additional launches; manual verified reconciliation is required.
    try:
        started=client.workflows.start_task(slug+"/assemble_movie",[request["movie_id"],request["request_id"]])
        run_id=started.id
        if not isinstance(run_id,str) or not RUN_ID.fullmatch(run_id):raise ValueError("Invalid run receipt")
    except Exception:
        with connection() as conn:record_result(conn,request)
        return {"status":"unknown"}
    with connection() as conn:
        if not record_result(conn,request,run_id):return {"status":"unknown"}
    return {"status":"accepted","run_id":run_id}

def finish_known(conn,run_id,terminal_status):
    """Only call after independently verifying this exact run is terminal.
    Never restarts a provider generation, changes a wallet, or accepts unknown receipts.
    The launch attempt is consumed even if the worker stopped before it claimed.
    """
    if terminal_status not in ("completed","failed","canceled"):return False
    if not isinstance(run_id,str) or not RUN_ID.fullmatch(run_id):raise ValueError("Invalid run")
    with conn.transaction(),conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)",(_LOCK,))
        cur.execute("""SELECT d.request_id,d.attempt,j.state,j.attempts,j.cancelled,
            j.movie_id,j.owner_id,j.source_fingerprint
            FROM movie_assembly_dispatch d
            JOIN movie_assembly_jobs j ON j.movie_id=d.movie_id AND j.owner_id=d.owner_id
              AND j.source_fingerprint=d.source_fingerprint
            WHERE d.remote_run_id=%s AND d.state='accepted' FOR UPDATE OF d,j""",(run_id,))
        row=cur.fetchone()
        if not row:return False
        request,attempt,state,attempts,cancelled,movie,owner,fp=row
        # A stale dispatch must never fence a newer run.
        if attempts not in (attempt-1,attempt):return False
        if state in ('running','queued'):
            if state=='running' and attempts!=attempt:return False
            # Confirmed terminal remote run, so no live worker can still publish.
            # Cancellation is never retried; retryable processing is bounded.
            next_state='cancelled' if cancelled or terminal_status=='canceled' else 'failed' if attempt>=3 else 'queued'
            cur.execute("""UPDATE movie_assembly_jobs SET state=%s,attempts=%s,
                token=NULL,lease_until=NULL,eligible_at=now()+interval '10 seconds'
                WHERE movie_id=%s AND owner_id=%s AND source_fingerprint=%s""",
                (next_state,attempt,movie,owner,fp))
        # Successful results, final failures and cancellations remain untouched.
        cur.execute("UPDATE movie_assembly_dispatch SET state='terminal',updated_at=now() WHERE request_id=%s",(request,))
        return True

def reconcile_one(connection,client):
    """Check exactly one known run, then update only its durable assembly record."""
    if os.getenv("MOVIE_WORKFLOW_DISPATCH_ENABLED")!="1":return {"status":"disabled"}
    with connection() as conn,conn.cursor() as cur:
        cur.execute("""SELECT remote_run_id,movie_id,request_id FROM movie_assembly_dispatch
                         WHERE state='accepted' ORDER BY created_at LIMIT 1""")
        row=cur.fetchone()
    if not row:return {"status":"idle"}
    run_id,movie,request=row
    try:
        if not RUN_ID.fullmatch(run_id):return {"status":"unverified"}
        detail=client.workflows.get_task_run(run_id)
        status=getattr(detail.status,"value",detail.status)
        # SDK returns exact positional inputs; reject mismatched run or unexpected input.
        if detail.id!=run_id or detail.input_!=[str(movie),str(request)]:return {"status":"unverified"}
    except Exception:return {"status":"unverified"}
    if status not in ("completed","failed","canceled"):return {"status":"waiting"}
    with connection() as conn:ok=finish_known(conn,run_id,status)
    return {"status":"reconciled" if ok else "unverified"}
