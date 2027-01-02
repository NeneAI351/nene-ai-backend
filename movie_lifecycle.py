"""Private movie-specific account lifecycle fences."""
import uuid

async def try_active(conn,owner):
    owner=str(uuid.UUID(str(owner)))
    row=await (await conn.execute("SELECT pg_try_advisory_xact_lock_shared(hashtextextended(%s,0)) AS locked",("account-lifecycle:"+owner,))).fetchone()
    if not row or not row["locked"]:return False
    row=await (await conn.execute("SELECT status FROM users WHERE id=%s",(owner,))).fetchone()
    return bool(row and row["status"]=="active")

async def remove_movie_rows(conn,owner):
    # Caller holds exclusive existing account-erasure lock. Delete child rows
    # before parent users cascade; no other account's rows are selected.
    owner=str(uuid.UUID(str(owner)))
    # Static ordered table names, not browser input.
    for table,col in (("movie_assembly_checkpoints","owner_id"),("movie_assembly_jobs","owner_id")):
        exists=await (await conn.execute("SELECT to_regclass(%s) AS name",("public."+table,))).fetchone()
        if exists and exists["name"]:await conn.execute(f"DELETE FROM {table} WHERE {col}=%s",(owner,))
