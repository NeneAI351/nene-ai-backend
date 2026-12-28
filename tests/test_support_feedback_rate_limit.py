import hashlib
import uuid
from types import SimpleNamespace
import pytest
from fastapi import HTTPException
from starlette.requests import Request
import support_feedback_rate_limit as limiter

def request(host="192.0.2.1"):
    return Request({"type":"http","headers":[],"method":"GET","path":"/","client":(host,0)})

@pytest.mark.asyncio
async def test_no_database_fails_closed(monkeypatch):
    monkeypatch.setattr(limiter.database,"_pool",None)
    with pytest.raises(HTTPException) as e:
        await limiter.enforce_rate_limit(request(),user_id=str(uuid.uuid4()),bucket="support-admin-access",limit=30,window_seconds=60)
    assert e.value.status_code==503

@pytest.mark.asyncio
async def test_unrelated_buckets_cannot_use_feedback_limiter():
    with pytest.raises(ValueError):
        await limiter.enforce_rate_limit(request(),user_id=str(uuid.uuid4()),bucket="video-generation",limit=30,window_seconds=60)
