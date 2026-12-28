import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException, Request

import app
import auth
import payments
import security_boundaries as security

OWNER = "11111111-1111-4111-8111-111111111111"
SESSION = "22222222-2222-4222-8222-222222222222"

def req(claims):
    request = Request({"type":"http","method":"POST","path":"/","headers":[]})
    request.state.auth_claims = claims
    return request

@pytest.mark.asyncio
@pytest.mark.parametrize("active,expected", [(True,None),(False,401)])
async def test_session_check_requires_verified_identity_and_exact_session(monkeypatch, active, expected):
    monkeypatch.setenv("NENE_ENV","production")
    cursor = SimpleNamespace(fetchone=AsyncMock(return_value={"active":active}))
    conn = SimpleNamespace(execute=AsyncMock(return_value=cursor))
    @asynccontextmanager
    async def transaction():
        yield
    @asynccontextmanager
    async def connection():
        yield conn
    conn.transaction = transaction
    monkeypatch.setattr(security.database,"_pool",SimpleNamespace(connection=connection))
    request = req({"session_id":SESSION})
    if expected:
        with pytest.raises(HTTPException) as error:
            await security.require_active_session(request,OWNER)
        assert error.value.status_code == expected
    else:
        await security.require_active_session(request,OWNER)
    assert conn.execute.await_args_list[0].args[1] == (OWNER,)
    assert conn.execute.await_args_list[1].args[1] == (SESSION,)

@pytest.mark.asyncio
async def test_missing_session_and_storage_outage_fail_closed(monkeypatch):
    monkeypatch.setenv("NENE_ENV","production")
    with pytest.raises(HTTPException) as error:
        await security.require_active_session(req({}),OWNER)
    assert error.value.status_code == 401
    monkeypatch.setattr(security.database,"_pool",None)
    with pytest.raises(HTTPException) as error:
        await security.require_active_session(req({"session_id":SESSION}),OWNER)
    assert error.value.status_code == 503

@pytest.mark.parametrize("amr,allowed", [
    ([{"method":"password","timestamp":time.time()-60}],True),
    ([{"method":"otp","timestamp":time.time()-30}],True),
    ([{"method":"password","timestamp":time.time()-601}],False),
    ([{"method":"password","timestamp":time.time()+600}],False),
    ([{"method":"password","timestamp":"now"}],False),
    ([],False),
])
def test_fresh_auth_checks_amr_not_refreshed_token_issue_time(monkeypatch,amr,allowed):
    monkeypatch.setenv("NENE_ENV","production")
    request=req({"amr":amr,"iat":time.time()})
    if allowed:
        security.require_recent_auth(request)
    else:
        with pytest.raises(HTTPException) as error:
            security.require_recent_auth(request)
        assert error.value.status_code == 403

@pytest.mark.asyncio
async def test_oversized_json_and_chunked_webhooks_rejected_before_handlers(monkeypatch):
    cap=security.LIMITS["/api/payments/webhook"]
    async def chunks():
        yield b"x"*cap
        yield b"x"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app),base_url="http://test") as client:
        for path, limit in security.LIMITS.items():
            response=await client.post(path,content=b"x"*(limit+1))
            assert response.status_code==413,path
        response=await client.post("/api/payments/webhook",content=chunks())
        assert response.status_code==413
        response=await client.post("/api/payments/webhook",content=b"x",headers={"content-length":"garbage"})
        assert response.status_code==400

@pytest.mark.asyncio
async def test_valid_body_reaches_handler_and_preflight_untouched(monkeypatch):
    monkeypatch.setenv("NENE_ENV","production")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app),base_url="http://test") as client:
        body={"provider":"magic-hour","model":"ltx-2.5","resolution":"480p","duration":6}
        expected=app.pricing_quote(**body)["recommended_credits"]
        response=await client.post("/api/pricing/quote",json=body)
        assert response.status_code==200
        assert response.json()=={"ok":True,"recommended_credits":expected}
        # Public quote still uses server-owned margin even if a client supplies one.
        response=await client.post("/api/pricing/quote",json={**body,"target_margin":0})
        assert response.json()["recommended_credits"]==expected
        for path in ["/api/pricing/catalog","/api/pricing/packages","/api/pricing/capacity","/docs","/openapi.json","/api/story-videos/example.mp4"]:
            assert (await client.get(path)).status_code==404
        info=(await client.get("/api/provider-info")).json()
        assert all(set(p)=={"configured"} for p in info["providers"].values())

@pytest.mark.asyncio
async def test_payment_abuse_limit_prevents_provider_or_order_call(monkeypatch):
    monkeypatch.setenv("NENE_ENV","production")
    limiter=AsyncMock(side_effect=HTTPException(429,"Too many requests"))
    monkeypatch.setattr(payments,"enforce_payment_rate_limit",limiter)
    app.app.dependency_overrides[auth.get_authenticated_user_id]=lambda:OWNER
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app),base_url="http://test") as client:
            response=await client.post("/api/payments/checkout",json={"package_id":"starter","email":"buyer@example.com"})
            assert response.status_code==429
            response=await client.post("/api/payments/verify",json={"reference":"nene_"+"a"*32})
            assert response.status_code==429
    finally:
        app.app.dependency_overrides.clear()
    assert [x.kwargs["bucket"] for x in limiter.await_args_list]==["payment-checkout","payment-verify"]
