"""Disposable CI PostgreSQL only, with synthetic identity records and signed-claim fixture."""
import asyncio,base64,io,os,time,uuid
from unittest.mock import AsyncMock
import httpx
import pytest,pytest_asyncio
from fastapi import FastAPI,Request
from PIL import Image
import database,account_profile,account_privacy,support_feedback as f
from account_agreement_store import initialize_account_agreement_schema,record_agreement

@pytest_asyncio.fixture
async def feedback_db(monkeypatch):
    if not os.getenv("DATABASE_URL"):pytest.skip("Disposable PostgreSQL required")
    await database.start_database();await database.initialize_schema()
    await initialize_account_agreement_schema();await account_profile.initialize_profile_schema();await account_privacy.initialize_schema()
    # Synthetic auth tables are only in the isolated CI container.
    await database.execute("""CREATE SCHEMA IF NOT EXISTS auth;
        CREATE TABLE IF NOT EXISTS auth.users(id uuid PRIMARY KEY,email text);
        ALTER TABLE auth.users ADD COLUMN IF NOT EXISTS email_confirmed_at timestamptz;
        ALTER TABLE auth.users ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
        ALTER TABLE auth.users ADD COLUMN IF NOT EXISTS is_anonymous boolean NOT NULL DEFAULT false;
        ALTER TABLE auth.users ADD COLUMN IF NOT EXISTS banned_until timestamptz;
        CREATE TABLE IF NOT EXISTS auth.sessions(id uuid PRIMARY KEY,user_id uuid,factor_id uuid,aal text,not_after timestamptz);
        CREATE TABLE IF NOT EXISTS auth.mfa_factors(id uuid PRIMARY KEY,user_id uuid,factor_type text,status text);""")
    owner=f.OWNER_ID;reporter=str(uuid.uuid4());other=str(uuid.uuid4());sid=str(uuid.uuid4());factor=str(uuid.uuid4())
    for user in [owner,reporter,other]:
        await database.execute("INSERT INTO users(id) VALUES(%s)",(user,))
        await record_agreement(user)
    await database.execute("INSERT INTO auth.users(id,email,email_confirmed_at) VALUES(%s,'owner@fixture.invalid',NOW())",(owner,))
    await database.execute("INSERT INTO auth.sessions(id,user_id,factor_id,aal) VALUES(%s,%s,%s,'aal1')",(sid,owner,factor))
    await database.execute("INSERT INTO auth.mfa_factors(id,user_id,factor_type,status) VALUES(%s,%s,'totp','verified')",(factor,owner))
    monkeypatch.setattr(f,"enforce_rate_limit",AsyncMock())
    monkeypatch.setattr(f,"auth_project_matches",lambda:True)
    state={"user":reporter,"claims":{}}
    async def identity(request:Request):
        request.state.auth_claims=state["claims"]
        return state["user"]
    app=FastAPI();app.include_router(f.router);app.include_router(account_profile.router)
    app.dependency_overrides[f.get_authenticated_user_id]=identity
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as c:
            yield c,state,owner,reporter,other,sid,factor
    finally:
        await database.execute("DELETE FROM auth.sessions WHERE id=%s",(sid,))
        await database.execute("DELETE FROM auth.mfa_factors WHERE id=%s",(factor,))
        await database.execute("DELETE FROM auth.users WHERE id=%s",(owner,))
        await database.execute("DELETE FROM users WHERE id IN (%s,%s,%s)",(owner,reporter,other))

def screenshot():
    b=io.BytesIO();Image.new("RGB",(120,100),"gold").save(b,format="JPEG")
    return "data:image/jpeg;base64,"+base64.b64encode(b.getvalue()).decode()

@pytest.mark.asyncio
async def test_private_reports_legacy_new_and_owner_pin_step_up(feedback_db):
    c,state,owner,reporter,other,sid,factor=feedback_db
    base="/api/account/";rid=str(uuid.uuid4())
    body={"request_id":rid,"category":"credit_recovery","message":"Credit concern <script>alert(1)</script>","rating":2,"screenshot":screenshot()}
    rs=await asyncio.gather(*(c.post(base+"feedback",json=body) for _ in range(3)))
    assert all(r.status_code==200 for r in rs),[r.text for r in rs]
    report_id=rs[0].json()["report"]["id"]
    assert {r.json()["report"]["id"] for r in rs}=={report_id}
    assert sum(not r.json()["repeated"] for r in rs)==1
    assert (await c.post(base+"feedback",json={**body,"message":"changed"})).status_code==409
    legacy=(await c.post(base+"reports",json={"request_id":str(uuid.uuid4()),"kind":"problem","message":"Legacy problem"})).json()["report"]["id"]
    own=(await c.get(base+"reports")).json()["reports"]
    assert len(own)==2 and any(r["category"]=="credit_recovery" and r["has_screenshot"] for r in own)
    assert (await c.get(base+f"feedback/{report_id}/screenshot")).headers["content-type"]=="image/jpeg"
    state["user"]=other
    assert (await c.get(base+"reports")).json()["reports"]==[]
    assert (await c.get(base+f"feedback/{report_id}/screenshot")).status_code==404
    assert (await c.get(base+"support-admin/access")).json()=={"owner":False}
    assert (await c.post(base+"support-admin/reports/search",json={})).status_code==403
    assert (await c.get(base+f"support-admin/reports/{report_id}")).status_code==403
    assert (await c.get(base+f"support-admin/reports/{report_id}/screenshot")).status_code==403
    assert (await c.patch(base+f"support-admin/reports/{report_id}",json={"status":"closed"})).status_code==403

    state["user"]=owner;state["claims"]={"session_id":sid,"aal":"aal2","amr":[{"method":"totp","timestamp":int(time.time())}]}
    assert (await c.get(base+"support-admin/access")).json()["setup"]=="activation_required"
    # Even the owner's verified factor is locked until individually approved.
    assert (await c.post(base+"support-admin/reports/search",json={})).status_code==403
    await database.execute("INSERT INTO support_admin_factors(user_id,factor_id) VALUES(%s,%s)",(owner,factor))
    assert (await c.post(base+"support-admin/reports/search",json={})).status_code==403 # DB session still aal1
    await database.execute("UPDATE auth.sessions SET aal='aal2' WHERE id=%s",(sid,))
    state["claims"]["amr"]=[{"method":"totp","timestamp":int(time.time())-601}]
    assert (await c.post(base+"support-admin/reports/search",json={})).status_code==403
    state["claims"]["amr"]=[{"method":"totp","timestamp":int(time.time())}]
    assert (await c.get(base+"support-admin/access")).json()["unlocked"] is True
    result=(await c.post(base+"support-admin/reports/search",json={"category":"credit_recovery","q":"Credit concern"})).json()
    assert any(r["id"]==report_id for r in result["reports"])
    assert all("user_id" not in r and "email" not in r and "screenshot_jpeg" not in r for r in result["reports"])
    detail=(await c.get(base+f"support-admin/reports/{report_id}")).json()["report"]
    assert detail["message"]==body["message"]
    assert (await c.get(base+f"support-admin/reports/{report_id}/screenshot")).status_code==200
    assert (await c.patch(base+f"support-admin/reports/{report_id}",json={"status":"reviewing"})).status_code==200
    assert (await database.fetch_one("SELECT status FROM support_reports WHERE id=%s",(report_id,)))["status"]=="reviewing"
    assert (await database.fetch_one("SELECT count(*) AS n FROM support_admin_audit WHERE admin_id=%s",(owner,)))["n"]>=4
    assert (await c.get(base+f"support-admin/reports/{legacy}")).status_code==200
    # A newly enrolled/replaced factor or a revoked session never inherits access.
    await database.execute("UPDATE auth.sessions SET factor_id=%s WHERE id=%s",(str(uuid.uuid4()),sid))
    assert (await c.post(base+"support-admin/reports/search",json={})).status_code==403
    await database.execute("DELETE FROM auth.sessions WHERE id=%s",(sid,))
    assert (await c.post(base+"support-admin/reports/search",json={})).status_code==403
    state["user"]=reporter
    assert next(r for r in (await c.get(base+"reports")).json()["reports"] if r["id"]==report_id)["status"]=="reviewing"
    await database.execute("DELETE FROM users WHERE id=%s",(reporter,))
    assert await database.fetch_one("SELECT id FROM support_reports WHERE id=%s",(report_id,)) is None

@pytest.mark.asyncio
async def test_feedback_size_and_category_limits(feedback_db):
    c,state,owner,reporter,other,sid,factor=feedback_db;base="/api/account/"
    assert (await c.post(base+"feedback",content=b"a"*(f.MAX_BODY+1))).status_code==413
    invalid=await c.post(base+"feedback",json={"request_id":str(uuid.uuid4()),"category":"problem","message":"x","screenshot":"https://example.invalid/location"})
    assert invalid.status_code==422
    for _ in range(5):
        r=await c.post(base+"feedback",json={"request_id":str(uuid.uuid4()),"category":"usage","message":"Question","screenshot":screenshot()})
        assert r.status_code==200
    r=await c.post(base+"feedback",json={"request_id":str(uuid.uuid4()),"category":"problem","message":"Question","screenshot":screenshot()})
    assert r.status_code==429
    assert (await c.post(base+"feedback",json={"request_id":str(uuid.uuid4()),"category":"suggestion","message":"Idea"})).status_code==200
