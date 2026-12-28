"""Shared durable counters using disposable PostgreSQL, no Redis dependency."""
import asyncio,hashlib,os,uuid
import pytest,pytest_asyncio
from fastapi import HTTPException
from starlette.requests import Request
import database,account_profile,rate_limits
import support_feedback_rate_limit as limiter

def req(host):
    return Request({"type":"http","headers":[],"method":"GET","path":"/","client":(host,0)})

@pytest_asyncio.fixture
async def scoped_counters(monkeypatch):
    if not os.getenv("DATABASE_URL"):pytest.skip("Disposable PostgreSQL required")
    await database.start_database();await database.initialize_schema();await account_profile.initialize_profile_schema()
    monkeypatch.setenv("NENE_ENV","production")
    monkeypatch.setenv("RATE_LIMIT_HMAC_SECRET","test-only-HMAC-secret-with-at-least-32-bytes")
    monkeypatch.setenv("REDIS_URL","rediss://unavailable.invalid")
    def no_redis(*args,**kwargs):raise AssertionError("Feedback limiter must never call Redis")
    monkeypatch.setattr(rate_limits,"_redis_client",no_redis)
    yield
    await database.execute("DELETE FROM support_rate_limits",())

@pytest.mark.asyncio
async def test_atomic_shared_limits_across_concurrent_requests_and_networks(scoped_counters):
    user=str(uuid.uuid4());other=str(uuid.uuid4())
    async def run(uid,host,bucket="support-admin-access"):
        try:
            await limiter.enforce_rate_limit(req(host),user_id=uid,bucket=bucket,limit=3,window_seconds=60)
            return 200
        except HTTPException as e:
            assert e.status_code==429 and int(e.headers["Retry-After"])>0
            return 429
    # Same account changing IP cannot bypass an account-specific counter.
    result=await asyncio.gather(*(run(user,f"192.0.2.{i+1}") for i in range(10)))
    assert result.count(200)==3 and result.count(429)==7
    # Same network changing accounts cannot bypass the original network limit.
    net="198.51.100.1"
    result=await asyncio.gather(*(run(str(uuid.uuid4()),net) for _ in range(10)))
    assert result.count(200)==3 and result.count(429)==7
    # Other routes and unrelated users are unaffected.
    assert await run(other,"203.0.113.1")==200
    assert await run(user,"192.0.2.1","support-admin-detail")==200
    row=await database.fetch_one("SELECT hits,scope_key FROM support_rate_limits WHERE bucket='support-admin-access' AND scope_key=%s",("account:"+hashlib.sha256(user.encode()).hexdigest(),))
    assert row["hits"]==4 and user not in row["scope_key"]
    keys=await database.fetch_all("SELECT scope_key FROM support_rate_limits",())
    assert all("192.0.2." not in x["scope_key"] and "198.51.100.1" not in x["scope_key"] for x in keys)
    # A denied request remains counted; reset only after the DB window expires.
    assert await run(user,"192.0.2.20")==429
    await database.execute("UPDATE support_rate_limits SET expires_at=NOW()-INTERVAL '1 second' WHERE bucket='support-admin-access' AND scope_key=%s",("account:"+hashlib.sha256(user.encode()).hexdigest(),))
    assert await run(user,"192.0.2.20")==200

@pytest.mark.asyncio
async def test_expired_counters_are_pruned_and_rls_stays_enabled(scoped_counters):
    await database.execute("INSERT INTO support_rate_limits(bucket,scope_key,hits,expires_at) VALUES('feedback-submit',%s,1,NOW()-INTERVAL '10 minutes')",("account:"+"0"*64,))
    await limiter.enforce_rate_limit(req("192.0.2.123"),user_id=str(uuid.uuid4()),bucket="feedback-submit",limit=30,window_seconds=60)
    assert await database.fetch_one("SELECT scope_key FROM support_rate_limits WHERE scope_key=%s",("account:"+"0"*64,)) is None
    assert (await database.fetch_one("SELECT relrowsecurity FROM pg_class WHERE relname='support_rate_limits'"))["relrowsecurity"]
