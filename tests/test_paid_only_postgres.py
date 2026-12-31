"""Real wallet transactions with synthetic verified payments; no paid API calls."""
import asyncio
import os
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
import database
import director
import generation_service
import generation_outbox
import payments
import wallet_store
from paid_fixtures import fund_paid
from test_director import BRIEF, PLAN

KWARGS=dict(prompt='A sunrise over the city',provider='ltx',model='ltx-2-5-fast',resolution='720p',duration_seconds=6)

@pytest_asyncio.fixture
async def paid_db(monkeypatch):
    if not os.getenv('DATABASE_URL'):pytest.skip('Disposable PostgreSQL required')
    await database.start_database();await database.initialize_schema()
    await wallet_store.initialize_wallet_schema();await payments.initialize_payment_schema()
    await generation_outbox.initialize_outbox_schema();await director.initialize_director_schema()
    user=str(uuid.uuid4())
    await database.execute('INSERT INTO users(id) VALUES (%s)',(user,))
    monkeypatch.setenv('DIRECTOR_PLANNING_ENABLED','true');monkeypatch.setenv('OPENAI_API_KEY','fake')
    monkeypatch.setenv('DIRECTOR_ALLOWED_USER_IDS',user);monkeypatch.setenv('DIRECTOR_PLAN_CREDITS','10')
    monkeypatch.setattr(director,'enforce_rate_limit',AsyncMock())
    from account_agreement_store import initialize_account_agreement_schema,record_agreement
    await initialize_account_agreement_schema();await record_agreement(user)
    yield user
    await database.execute('DELETE FROM users WHERE id=%s',(user,))

@pytest.mark.asyncio
@pytest.mark.parametrize('funding',['empty','bonus','test','unverified'])
async def test_non_paid_balances_cannot_queue_video(paid_db,funding):
    user=paid_db
    await wallet_store.ensure_wallet(user)
    if funding=='test':await fund_paid(user,'500',mode='test')
    if funding in {'bonus','unverified'}:
        await database.execute('UPDATE wallets SET available_credits=500,lifetime_bonus=500 WHERE user_id=%s',(user,))
    with pytest.raises(generation_service.InsufficientCredits):
        await generation_service.create_reserved_generation(user,'no-free',**KWARGS)
    assert (await database.fetch_one('SELECT count(*) AS n FROM generations WHERE user_id=%s',(user,)))['n']==0
    assert (await database.fetch_one('SELECT count(*) AS n FROM generation_requests WHERE user_id=%s',(user,)))['n']==0

@pytest.mark.asyncio
async def test_live_paid_reservation_concurrent_spend_and_failure_restoration(paid_db):
    user=paid_db
    amount=str(generation_service.pricing_quote('ltx','ltx-2-5-fast','720p',6)['recommended_credits'])
    await fund_paid(user,amount)
    results=await asyncio.gather(*(generation_service.create_reserved_generation(user,'spend-'+str(i),**KWARGS) for i in range(2)),return_exceptions=True)
    accepted=[r for r in results if isinstance(r,dict)]
    assert len(accepted)==1
    assert sum(isinstance(r,generation_service.InsufficientCredits) for r in results)==1
    generation_id=accepted[0]['generation_id']
    await wallet_store.wallet_release(user,Decimal(amount),generation_id,'failed')
    await wallet_store.wallet_release(user,Decimal(amount),generation_id,'failed')
    snapshot=(await wallet_store.wallet_balance(user))['wallet']
    assert Decimal(snapshot['available_credits'])==Decimal(amount)
    assert Decimal(snapshot['reserved_credits'])==0
    # Releasing an undelivered job restores the paid entitlement as well.
    assert (await generation_service.create_reserved_generation(user,'after-failure',**KWARGS))['status']=='queued'

async def plan_request(user,provider,monkeypatch):
    monkeypatch.setattr(director,'generate_plan',provider)
    api=FastAPI();api.include_router(director.router)
    api.dependency_overrides[director.get_authenticated_user_id]=lambda:user
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api),base_url='http://test')

@pytest.mark.asyncio
@pytest.mark.parametrize('funding',['empty','bonus','test'])
async def test_unpaid_director_never_calls_model(paid_db,monkeypatch,funding):
    user=paid_db
    await wallet_store.ensure_wallet(user)
    if funding=='test':await fund_paid(user,'100',mode='test')
    if funding=='bonus':await database.execute('UPDATE wallets SET available_credits=100,lifetime_bonus=100 WHERE user_id=%s',(user,))
    provider=AsyncMock(return_value=director.Plan(**PLAN))
    async with await plan_request(user,provider,monkeypatch) as c:
        response=await c.post('/api/director/plans?billing_policy=response-v1',json=BRIEF,headers={'Idempotency-Key':str(uuid.uuid4())})
    assert response.status_code==402
    provider.assert_not_awaited()

@pytest.mark.asyncio
async def test_paid_director_charges_once_and_failure_restores_once(paid_db,monkeypatch):
    user=paid_db;await fund_paid(user,'100')
    provider=AsyncMock(return_value=director.Plan(**PLAN))
    key=str(uuid.uuid4())
    async with await plan_request(user,provider,monkeypatch) as c:
        first=await c.post('/api/director/plans?billing_policy=response-v1',json=BRIEF,headers={'Idempotency-Key':key})
        replay=await c.post('/api/director/plans?billing_policy=response-v1',json=BRIEF,headers={'Idempotency-Key':key})
        assert first.status_code==replay.status_code==201
        assert first.json()==replay.json();assert provider.await_count==1
        await director.settle_plan(user,first.json()['id'],director.Plan(**PLAN))
        provider.side_effect=HTTPException(504,'Timed out')
        failed=await c.post('/api/director/plans?billing_policy=response-v1',json=BRIEF,headers={'Idempotency-Key':str(uuid.uuid4())})
        assert failed.status_code==504
    snapshot=(await wallet_store.wallet_balance(user))['wallet']
    assert Decimal(snapshot['available_credits'])==90
    assert Decimal(snapshot['reserved_credits'])==0
    assert Decimal(snapshot['lifetime_consumed'])==10
    states=await database.fetch_all('SELECT id::text,billing_state FROM director_plans WHERE user_id=%s',(user,))
    released=next(r['id'] for r in states if r['billing_state']=='released')
    await director.settle_plan(user,released,None)
    assert Decimal((await wallet_store.wallet_balance(user))['wallet']['available_credits'])==90

@pytest.mark.asyncio
async def test_test_transaction_cannot_fulfil_live_order(paid_db):
    user=paid_db;reference='nene_'+uuid.uuid4().hex
    await database.execute("""INSERT INTO payment_orders(id,user_id,mode,reference,package_id,amount_kobo,credits)
      VALUES (%s,%s,'live',%s,'fixture',100,100)""",(str(uuid.uuid4()),user,reference))
    with pytest.raises(HTTPException) as error:
        await payments._fulfill_verified_transaction({'reference':reference,'status':'success','domain':'test','id':123,'amount':100,'currency':'NGN'})
    assert error.value.status_code==400
    assert Decimal((await wallet_store.wallet_balance(user))['wallet']['available_credits'])==0

@pytest.mark.asyncio
async def test_closed_test_grant_is_video_only_and_release_restores_it(paid_db):
    from wallet import get_paid_wallet
    user = paid_db
    key = 'closed-testing:2026-12:two-videos'
    await fund_paid(user, '32')
    await database.execute("""UPDATE wallets SET available_credits=available_credits+284,
        lifetime_bonus=lifetime_bonus+284 WHERE user_id=%s""", (user,))
    await database.execute("""INSERT INTO credit_ledger
        (id,user_id,entry_type,amount,balance_after,operation_key)
        VALUES (%s,%s,'bonus',284,316,%s)""", (str(uuid.uuid4()),user,key))
    assert Decimal((await get_paid_wallet(user))['video_available_credits']) == 32
    await database.execute("""INSERT INTO wallet_operations
        (id,user_id,operation_key,operation_type,amount)
        VALUES (%s,%s,%s,'tester_bonus',284)""", (str(uuid.uuid4()),user,key))
    assert Decimal((await get_paid_wallet(user))['video_available_credits']) == 316
    amount = Decimal(str(generation_service.pricing_quote('ltx','ltx-2-5-fast','720p',6)['recommended_credits']))
    assert amount <= 284
    job = await generation_service.create_reserved_generation(user,'tester-video',**KWARGS)
    balance = await get_paid_wallet(user)
    assert Decimal(balance['paid_available_credits']) == 32
    assert Decimal(balance['video_available_credits']) == 316-amount
    await wallet_store.wallet_release(user,amount,job['generation_id'],'test-release')
    balance = await get_paid_wallet(user)
    assert Decimal(balance['paid_available_credits']) == 32
    assert Decimal(balance['video_available_credits']) == 316


@pytest.mark.asyncio
@pytest.mark.parametrize('key,amount,operation_amount,eligible',[
    ('closed-testing:2026-12-26:three-photo-edits',90,90,True),
    ('unapproved:three-photo-edits',90,90,False),
    ('closed-testing:2026-12-26:three-photo-edits',90,91,False),
    ('closed-testing:2026-12-26:three-photo-edits',91,91,False),
])
async def test_dec26_three_photo_edits_grant(paid_db,monkeypatch,key,amount,operation_amount,eligible):
    import photo_design as photo
    from wallet import get_paid_wallet
    user=paid_db
    await photo.initialize_schema()
    await wallet_store.ensure_wallet(user)
    await database.execute("""UPDATE wallets SET available_credits=%s,lifetime_bonus=%s
        WHERE user_id=%s""",(amount,amount,user))
    await database.execute("""INSERT INTO credit_ledger
        (id,user_id,entry_type,amount,balance_after,operation_key)
        VALUES (%s,%s,'bonus',%s,%s,%s)""",(str(uuid.uuid4()),user,amount,amount,key))
    await database.execute("""INSERT INTO wallet_operations
        (id,user_id,operation_key,operation_type,amount)
        VALUES (%s,%s,%s,'tester_bonus',%s)""",(str(uuid.uuid4()),user,key,operation_amount))
    balance=await get_paid_wallet(user)
    assert Decimal(balance['paid_available_credits'])==0
    assert Decimal(balance['video_available_credits'])==(90 if eligible else 0)
    monkeypatch.setenv('NENE_ENV','staging')
    monkeypatch.setenv('NENE_PHOTO_DESIGN_STAGING_QUOTES','true')
    monkeypatch.setenv('NENE_PHOTO_EDIT_CREDITS','30')
    monkeypatch.setattr(photo,'enforce_rate_limit',AsyncMock())
    monkeypatch.setattr(photo,'read_source_image',lambda key:b'original')
    monkeypatch.setattr(photo,'upload_source_image',lambda *args:{'object_key':'result'})
    monkeypatch.setattr(photo,'create_signed_source_image_url',lambda key:'https://example.com/'+key)
    provider=AsyncMock(return_value=b'edited')
    monkeypatch.setattr(photo,'edit_photo',provider)
    for i in range(4 if eligible else 1):
        quote=uuid.uuid4()
        await database.execute("""INSERT INTO photo_design_quotes
            (id,user_id,source_key,prompt,credit_cost) VALUES (%s,%s,'fixture','Change shirt',30)""",(str(quote),user))
        body=photo.EditRequest(quote_id=quote)
        if eligible and i<3:
            await photo.generate(body,None,user)
            assert Decimal((await get_paid_wallet(user))['video_available_credits'])==90-30*(i+1)
        else:
            with pytest.raises(HTTPException) as error:
                await photo.generate(body,None,user)
            assert error.value.status_code==402
    assert provider.await_count==(3 if eligible else 0)
    assert Decimal((await get_paid_wallet(user))['paid_available_credits'])==0


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['approved', 'wrong_id', 'wrong_amount', 'wrong_campaign', 'missing_operation'])
async def test_dec28_video_topup_requires_exact_approved_ledger_and_operation(paid_db,case):
    from wallet import get_paid_wallet
    from paid_access import EDIT_PRICE
    owner=paid_db
    ledger_id='50fe4df5-07d1-40e0-8384-34acb96bd4f0' if case != 'wrong_id' else str(uuid.uuid4())
    key='closed-testing:2026-12-28:one-six-second-video' if case != 'wrong_campaign' else 'unapproved:campaign'
    amount=142 if case != 'wrong_amount' else 141
    await wallet_store.ensure_wallet(owner)
    await database.execute('UPDATE wallets SET available_credits=%s,lifetime_bonus=%s WHERE user_id=%s',(amount,amount,owner))
    await database.execute(
        "INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key) VALUES (%s,%s,'bonus',%s,%s,%s)",
        (ledger_id,owner,amount,amount,key))
    if case != 'missing_operation':
        await database.execute(
            "INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount) VALUES (%s,%s,%s,'tester_bonus',%s)",
            (str(uuid.uuid4()),owner,key,amount))
    balance=await get_paid_wallet(owner)
    assert Decimal(balance['video_available_credits']) == (Decimal(142) if case=='approved' else Decimal(0))
    assert Decimal(balance['paid_available_credits']) == 0
    assert EDIT_PRICE == Decimal(30)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'approved', 'wrong_account', 'wrong_id', 'wrong_amount',
    'wrong_campaign', 'missing_operation', 'wrong_operation_amount',
])
async def test_owner_dec28_topup_only_exact_approved_grant(paid_db, case):
    from wallet import get_paid_wallet
    from paid_access import VOICE_TEST_ACCOUNT
    user = paid_db if case == 'wrong_account' else VOICE_TEST_ACCOUNT
    if user != paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)', (user,))
    try:
        await fund_paid(user, '36')
        amount = 105 if case == 'wrong_amount' else 106
        ledger = str(uuid.uuid4()) if case == 'wrong_id' else '027c1ea4-990b-4253-8941-38db565e33c3'
        key = 'unapproved:owner-grant' if case == 'wrong_campaign' else 'owner-test:2026-12-28:one-six-second-video'
        await database.execute(
            'UPDATE wallets SET available_credits=available_credits+%s,lifetime_bonus=lifetime_bonus+%s WHERE user_id=%s',
            (amount,amount,user))
        await database.execute(
            "INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key) VALUES (%s,%s,'bonus',%s,%s,%s)",
            (ledger,user,amount,36+amount,key))
        assert Decimal((await get_paid_wallet(user))['video_available_credits']) == 36
        if case != 'missing_operation':
            await database.execute(
                "INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount) VALUES (%s,%s,%s,'tester_bonus',%s)",
                (str(uuid.uuid4()),user,key,107 if case == 'wrong_operation_amount' else amount))
        balance = await get_paid_wallet(user)
        assert Decimal(balance['video_available_credits']) == (142 if case == 'approved' else 36)
        assert Decimal(balance['paid_available_credits']) == 36
    finally:
        if user != paid_db:
            await database.execute('DELETE FROM users WHERE id=%s', (user,))


# Exact synthetic fixtures for the December 29 grants; no external provider calls.
DEC29_GRANTS = [
    ('85ed16c0-8eb4-4d9a-b495-34888a11ce3c','9cd1258b-e84e-482d-9756-e54c44a75242',142),
    ('1c2286ed-64bb-4049-a073-828d341cd831','57d4b599-a51f-46b5-b4ce-2ddb4228f8f9',710),
    ('a94efe31-ccdc-43b3-ab2c-57986b3065c7','4f68332c-6321-4c21-8625-0338fcf0a778',60)
]

@pytest.mark.asyncio
@pytest.mark.parametrize('fixture', DEC29_GRANTS)
@pytest.mark.parametrize('case', ['approved','wrong_account','wrong_id','wrong_amount','wrong_campaign','missing_operation','wrong_operation_amount'])
async def test_dec29_three_topups_are_strictly_owner_bound(paid_db,fixture,case):
    from wallet import get_paid_wallet
    approved_owner,approved_id,approved_amount=fixture
    owner=paid_db if case=='wrong_account' else approved_owner
    if owner != paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        ledger_id=str(uuid.uuid4()) if case=='wrong_id' else approved_id
        amount=approved_amount-1 if case=='wrong_amount' else approved_amount
        key='unapproved:dec29' if case=='wrong_campaign' else 'closed-testing:2026-12-29:three-exact-topups'
        await wallet_store.ensure_wallet(owner)
        await database.execute('UPDATE wallets SET available_credits=%s,lifetime_bonus=%s WHERE user_id=%s',(amount,amount,owner))
        await database.execute("""
            INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'bonus',%s,%s,%s)
        """,(ledger_id,owner,amount,amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus',%s)
            """,(str(uuid.uuid4()),owner,key,amount+1 if case=='wrong_operation_amount' else amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['video_available_credits']) == (Decimal(approved_amount) if case=='approved' else Decimal(0))
        assert Decimal(balance['paid_available_credits']) == 0
    finally:
        if owner != paid_db:
            await database.execute('DELETE FROM users WHERE id=%s',(owner,))


DEC29_SECOND_GRANTS = [
    ('14bbe3c9-b18b-4557-870f-d493316d68ae','a0289fe8-b869-4155-a866-e00dcf0aa4e0',60),
    ('869d5164-2067-41cd-99f4-b3fec70f63ed','7175cf2f-eef4-4848-9b2a-8ddde1d97287',142),
]

@pytest.mark.asyncio
@pytest.mark.parametrize('fixture', DEC29_SECOND_GRANTS)
@pytest.mark.parametrize('case', ['approved','wrong_account','wrong_id','wrong_amount','wrong_campaign','missing_operation','wrong_operation_amount'])
async def test_dec29_miracle_visionbee_topups_are_strictly_owner_bound(paid_db,fixture,case):
    from wallet import get_paid_wallet
    approved_owner,approved_id,approved_amount=fixture
    owner=paid_db if case=='wrong_account' else approved_owner
    if owner != paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        ledger_id=str(uuid.uuid4()) if case=='wrong_id' else approved_id
        amount=approved_amount-1 if case=='wrong_amount' else approved_amount
        key='unapproved:dec29' if case=='wrong_campaign' else 'closed-testing:2026-12-29:miracle-visionbee-topups'
        await wallet_store.ensure_wallet(owner)
        await database.execute('UPDATE wallets SET available_credits=%s,lifetime_bonus=%s WHERE user_id=%s',(amount,amount,owner))
        await database.execute("""
            INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'bonus',%s,%s,%s)
        """,(ledger_id,owner,amount,amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus',%s)
            """,(str(uuid.uuid4()),owner,key,amount+1 if case=='wrong_operation_amount' else amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['video_available_credits']) == (Decimal(approved_amount) if case=='approved' else Decimal(0))
        assert Decimal(balance['paid_available_credits']) == 0
    finally:
        if owner != paid_db:
            await database.execute('DELETE FROM users WHERE id=%s',(owner,))


DEC29_ZION_GRANTS = [
    ('e9e20683-8830-439a-a416-187650950b0f','f78c557e-3b25-4a42-bf99-eaea31b100ad',60),
]

@pytest.mark.asyncio
@pytest.mark.parametrize('fixture', DEC29_ZION_GRANTS)
@pytest.mark.parametrize('case', ['approved','wrong_account','wrong_id','wrong_amount','wrong_campaign','missing_operation','wrong_operation_amount'])
async def test_dec29_zion_topup_is_strictly_owner_bound(paid_db,fixture,case):
    from wallet import get_paid_wallet
    approved_owner,approved_id,approved_amount=fixture
    owner=paid_db if case=='wrong_account' else approved_owner
    if owner != paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        ledger_id=str(uuid.uuid4()) if case=='wrong_id' else approved_id
        amount=approved_amount-1 if case=='wrong_amount' else approved_amount
        key='unapproved:dec29' if case=='wrong_campaign' else 'closed-testing:2026-12-29:zion-exact-60-topup'
        await wallet_store.ensure_wallet(owner)
        await database.execute('UPDATE wallets SET available_credits=%s,lifetime_bonus=%s WHERE user_id=%s',(amount,amount,owner))
        await database.execute("""
            INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'bonus',%s,%s,%s)
        """,(ledger_id,owner,amount,amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus',%s)
            """,(str(uuid.uuid4()),owner,key,amount+1 if case=='wrong_operation_amount' else amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['video_available_credits']) == (Decimal(approved_amount) if case=='approved' else Decimal(0))
        assert Decimal(balance['paid_available_credits']) == 0
    finally:
        if owner != paid_db:
            await database.execute('DELETE FROM users WHERE id=%s',(owner,))


DEC29_MICHAEL_GRANTS = [
    ('a0ad8a4a-7f5b-4484-9cb3-755c96f442ea','b0794c37-8988-4191-a9b4-7a877a26b3b1',237),
]

@pytest.mark.asyncio
@pytest.mark.parametrize('fixture', DEC29_MICHAEL_GRANTS)
@pytest.mark.parametrize('case', ['approved','wrong_account','wrong_id','wrong_amount','wrong_campaign','missing_operation','wrong_operation_amount'])
async def test_dec29_michael_topup_is_strictly_owner_bound(paid_db,fixture,case):
    from wallet import get_paid_wallet
    approved_owner,approved_id,approved_amount=fixture
    owner=paid_db if case=='wrong_account' else approved_owner
    if owner != paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        ledger_id=str(uuid.uuid4()) if case=='wrong_id' else approved_id
        amount=approved_amount-1 if case=='wrong_amount' else approved_amount
        key='unapproved:dec29' if case=='wrong_campaign' else 'closed-testing:2026-12-29:michael-exact-237-topup'
        await wallet_store.ensure_wallet(owner)
        await database.execute('UPDATE wallets SET available_credits=%s,lifetime_bonus=%s WHERE user_id=%s',(amount,amount,owner))
        await database.execute("""
            INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'bonus',%s,%s,%s)
        """,(ledger_id,owner,amount,amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus',%s)
            """,(str(uuid.uuid4()),owner,key,amount+1 if case=='wrong_operation_amount' else amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['video_available_credits']) == (Decimal(approved_amount) if case=='approved' else Decimal(0))
        assert Decimal(balance['paid_available_credits']) == 0
    finally:
        if owner != paid_db:
            await database.execute('DELETE FROM users WHERE id=%s',(owner,))


# Each revoked ledger ID is fixed to its owner and paired debit. A later
# legitimate paid or gifted balance must not reactivate the old bonus.
DEC29_RECLAIMS = [
    ("59f84afe-8d9c-4cde-9938-c8b5037e6e78","4c75e75e-9291-4579-8497-7dfd4daa5c1a","a2a43ac8-2647-4b27-b8ce-fbad51e08ef0",284,[("f84a9b94-e6f8-45d0-8133-0745aaaf307e",284,"closed-testing:2026-12:two-videos")]),
    ("34a70545-201d-4387-bcaf-f762e60d9775","2e3d9232-688d-4ad6-a7d2-729dc2538671","e426443e-eb82-4309-8344-491e47a5fd51",142,[("97cef9f4-6d88-46ed-ab68-efc9a865409f",90,"closed-testing:2026-12-26:three-photo-edits"),("92cc41a0-b62e-41ae-b2bd-471bf7bc7a1e",52,"closed-testing:2026-12-28:one-six-second-video")]),
    ("4242e418-dcf3-464b-bc2c-4fb5e12f2e45","c20c5b9d-80c5-4f2b-a244-a6eebe6b95a4","f3d1d076-dd32-4e13-abaa-52f3e183addc",284,[("97b54fa8-839c-4be5-b187-0bb0e3ef7f6e",284,"closed-testing:2026-12:two-videos")]),
    ("ed57561c-b27e-47c6-9d0c-fa45766d1bc8","af30f222-f287-44ff-a262-a38e83badd2a","cc1cf457-c107-41c7-8fd2-26b7373a0ef4",284,[("59997137-a109-4213-82c7-49bd9474f090",284,"closed-testing:2026-12:two-videos")]),
    ("8500835b-e65b-4c95-bdd8-bb8ed440fa99","cff0a203-388a-4bd8-b5b5-30a9b3bc8d2f","8233d83d-7272-407a-baf4-fdba1a08a341",284,[("9893afed-40bf-420f-ac44-7d5accb94ff0",284,"closed-testing:2026-12:two-videos")]),
]

@pytest.mark.asyncio
@pytest.mark.parametrize('fixture', DEC29_RECLAIMS)
@pytest.mark.parametrize('case', ['exact','wrong_debit','wrong_pair','wrong_amount','wrong_campaign','missing_operation'])
async def test_never_used_reclaims_do_not_resurface_old_grants(paid_db,fixture,case):
    from wallet import get_paid_wallet
    owner,debit_id,operation_id,amount,grants=fixture
    await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        await fund_paid(owner,'40')
        await database.execute('UPDATE wallets SET available_credits=90,lifetime_bonus=50 WHERE user_id=%s',(owner,))
        for grant_id,grant_amount,grant_key in grants:
            await database.execute("""
                INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key)
                VALUES (%s,%s,'bonus',%s,%s,%s)
            """,(grant_id,owner,grant_amount,40+grant_amount,grant_key))
            await database.execute("""
                INSERT INTO wallet_operations(id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus',%s)
            """,(str(uuid.uuid4()),owner,grant_key,grant_amount))
        debit=str(uuid.uuid4()) if case=='wrong_debit' else debit_id
        operation=str(uuid.uuid4()) if case=='wrong_pair' else operation_id
        key='unapproved:reclaim' if case=='wrong_campaign' else 'closed-testing:2026-12-29:never-used-reclaim'
        revoke_amount=amount-1 if case=='wrong_amount' else amount
        await database.execute("""
            INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'tester_bonus_revocation',%s,40,%s)
        """,(debit,owner,-revoke_amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations(id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus_revocation',%s)
            """,(operation,owner,key,revoke_amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['paid_available_credits'])==40
        assert Decimal(balance['video_available_credits'])==(40 if case=='exact' else 90)
    finally:
        await database.execute('DELETE FROM users WHERE id=%s',(owner,))


@pytest.mark.asyncio
@pytest.mark.parametrize('case',['exact','wrong_owner','wrong_purchase_id','wrong_ledger_id','wrong_debit','wrong_operation','wrong_amount','missing_operation'])
async def test_cancelled_owner_funded_purchase_cannot_reactivate_bonus(paid_db,case):
    from wallet import get_paid_wallet
    owner=paid_db if case=='wrong_owner' else '59f84afe-8d9c-4cde-9938-c8b5037e6e78'
    if owner!=paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        # A later genuine purchase remains valid; a raw nonapproved bonus is not paid.
        await fund_paid(owner,'40')
        await database.execute('UPDATE wallets SET available_credits=90,lifetime_purchased=440,lifetime_bonus=50 WHERE user_id=%s',(owner,))
        purchase_id=str(uuid.uuid4()) if case=='wrong_purchase_id' else 'b37c4feb-e118-4cd6-a5e2-17c95074eb71'
        ledger_id=str(uuid.uuid4()) if case=='wrong_ledger_id' else '50135928-6a00-4720-bc24-66a10652773e'
        reference='nene_'+uuid.uuid4().hex
        await database.execute("""
            INSERT INTO payment_orders(id,user_id,mode,reference,package_id,amount_kobo,currency,credits,status,provider_transaction_id,paid_at)
            VALUES (%s,%s,'live',%s,'test-fixture',500000,'NGN',400,'success',%s,NOW())
        """,(purchase_id,owner,reference,str(uuid.uuid4().int)))
        await database.execute("""
            INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'purchase',400,400,'payment:'||%s)
        """,(ledger_id,owner,reference))
        debit_id=str(uuid.uuid4()) if case=='wrong_debit' else 'b527073b-396d-4a6d-a6c4-f6a9444b183f'
        op_id=str(uuid.uuid4()) if case=='wrong_operation' else '9856756e-a8d4-463a-aaeb-cf64d39cd21c'
        amount=399 if case=='wrong_amount' else 400
        key='closed-testing:2026-12-29:owner-funded-unused-purchase-reclaim'
        await database.execute("""
            INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'purchased_test_credit_revocation',%s,0,%s)
        """,(debit_id,owner,-amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations(id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'purchased_test_credit_revocation',%s)
            """,(op_id,owner,key,amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['paid_available_credits'])==(40 if case=='exact' else 90)
        assert Decimal(balance['video_available_credits'])==(40 if case=='exact' else 90)
        assert (await database.fetch_one('SELECT status FROM payment_orders WHERE id=%s',(purchase_id,)))['status']=='success'
    finally:
        if owner!=paid_db:
            await database.execute('DELETE FROM users WHERE id=%s',(owner,))


DEC29_PARTIAL_RECLAIMS = [
    ('35646eeb-5fab-4b71-8be0-7cb0a41f9654','364224a4-5e7f-4cac-8cb3-40079b5a719c','8a57b67b-090a-4300-a4de-8eef87cd64fd','f0813fb4-ec6b-48b4-ba58-6e16cf4c4a52'),
    ('d1fa795c-3488-48c5-81fc-5c54ce2d822d','a0999a8f-7b6a-43f9-aa47-813df0323040','59c09caf-8d92-4840-a782-87cd551ab9cf','2e0ca28d-9285-4a5e-b7e3-d1830d387182'),
]
@pytest.mark.asyncio
@pytest.mark.parametrize('fixture', DEC29_PARTIAL_RECLAIMS)
@pytest.mark.parametrize('case',['exact','wrong_debit','wrong_operation','wrong_amount','missing_operation'])
async def test_partial_reclaim_preserves_used_tester_credits_and_paid_balance(paid_db,fixture,case):
    from wallet import get_paid_wallet
    owner,grant_id,debit_id,operation_id=fixture
    await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        await fund_paid(owner,'200')
        # Historical 142 used, 142 reclaimed, 50 raw unapproved; purchased 200.
        await database.execute('UPDATE wallets SET available_credits=250,lifetime_bonus=192,lifetime_consumed=142 WHERE user_id=%s',(owner,))
        grant_key='closed-testing:2026-12:two-videos'
        await database.execute("""
            INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key,created_at)
            VALUES (%s,%s,'bonus',284,484,%s,NOW()-INTERVAL '30 minutes')
        """,(grant_id,owner,grant_key))
        await database.execute("""
            INSERT INTO wallet_operations(id,user_id,operation_key,operation_type,amount)
            VALUES (%s,%s,%s,'tester_bonus',284)
        """,(str(uuid.uuid4()),owner,grant_key))
        await database.execute("""
            INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,metadata,operation_key,created_at)
            VALUES (%s,%s,'photo_design_charge',-142,342,'{"tester_eligible":true}'::jsonb,%s,NOW()-INTERVAL '20 minutes')
        """,(str(uuid.uuid4()),owner,str(uuid.uuid4())))
        amount=141 if case=='wrong_amount' else 142
        debit=str(uuid.uuid4()) if case=='wrong_debit' else debit_id
        op=str(uuid.uuid4()) if case=='wrong_operation' else operation_id
        key='closed-testing:2026-12-29:wonderful-uche-unused-142-reclaim'
        await database.execute("""
            INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'tester_bonus_revocation',%s,200,%s)
        """,(debit,owner,-amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations(id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus_revocation',%s)
            """,(op,owner,key,amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['paid_available_credits'])==200
        assert Decimal(balance['video_available_credits'])==(200 if case=='exact' else 250)
    finally:
        await database.execute('DELETE FROM users WHERE id=%s',(owner,))


DEC29_VISIONBEE_DIRECTOR_GRANTS = [
    ('869d5164-2067-41cd-99f4-b3fec70f63ed','0c94610f-aaae-4536-a0f7-b64927b91d21',20),
]

@pytest.mark.asyncio
@pytest.mark.parametrize('fixture', DEC29_VISIONBEE_DIRECTOR_GRANTS)
@pytest.mark.parametrize('case', ['approved','wrong_account','wrong_id','wrong_amount','wrong_campaign','missing_operation','wrong_operation_amount'])
async def test_dec29_visionbee_director_topup_is_strictly_owner_bound(paid_db,fixture,case):
    from wallet import get_paid_wallet
    approved_owner,approved_id,approved_amount=fixture
    owner=paid_db if case=='wrong_account' else approved_owner
    if owner != paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        ledger_id=str(uuid.uuid4()) if case=='wrong_id' else approved_id
        amount=approved_amount-1 if case=='wrong_amount' else approved_amount
        key='unapproved:dec29' if case=='wrong_campaign' else 'closed-testing:2026-12-29:visionbee-exact-20-director'
        await wallet_store.ensure_wallet(owner)
        await database.execute('UPDATE wallets SET available_credits=%s,lifetime_bonus=%s WHERE user_id=%s',(amount,amount,owner))
        await database.execute("""
            INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'bonus',%s,%s,%s)
        """,(ledger_id,owner,amount,amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus',%s)
            """,(str(uuid.uuid4()),owner,key,amount+1 if case=='wrong_operation_amount' else amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['video_available_credits']) == (Decimal(approved_amount) if case=='approved' else Decimal(0))
        assert Decimal(balance['paid_available_credits']) == 0
    finally:
        if owner != paid_db:
            await database.execute('DELETE FROM users WHERE id=%s',(owner,))


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['approved','wrong_account','wrong_id','wrong_amount','wrong_campaign','missing_operation','wrong_operation_amount','wrong_operation_id'])
async def test_dec29_zion_additional_177_credit_grant_is_strictly_owner_bound(paid_db,case):
    from wallet import get_paid_wallet
    approved_owner='e9e20683-8830-439a-a416-187650950b0f'
    approved_id='484ad7b3-4f1b-4825-a12a-815bbc599177'
    approved_op='30975129-78e5-42d8-80cc-46fb302f4b52'
    owner=paid_db if case=='wrong_account' else approved_owner
    if owner != paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        ledger_id=str(uuid.uuid4()) if case=='wrong_id' else approved_id
        amount=176 if case=='wrong_amount' else 177
        key='unapproved:dec29:zion' if case=='wrong_campaign' else 'closed-testing:2026-12-29:zion-exact-177-topup'
        await wallet_store.ensure_wallet(owner)
        await database.execute('UPDATE wallets SET available_credits=%s,lifetime_bonus=%s WHERE user_id=%s',(amount,amount,owner))
        await database.execute("""
            INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'bonus',%s,%s,%s)
        """,(ledger_id,owner,amount,amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus',%s)
            """,(str(uuid.uuid4()) if case=='wrong_operation_id' else approved_op,owner,key,amount+1 if case=='wrong_operation_amount' else amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['video_available_credits']) == (Decimal(177) if case=='approved' else Decimal(0))
        assert Decimal(balance['paid_available_credits']) == 0
    finally:
        if owner != paid_db:
            await database.execute('DELETE FROM users WHERE id=%s',(owner,))


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['approved','wrong_account','wrong_id','wrong_amount','wrong_campaign','missing_operation','wrong_operation_amount','wrong_operation_id'])
async def test_dec29_victor_additional_30_credit_grant_is_strictly_owner_bound(paid_db,case):
    from wallet import get_paid_wallet
    approved_owner='c8e18163-061e-4f6f-83b9-10217eccd306'
    approved_id='d475105b-6480-4191-a4d5-e76ff1a37db2'
    approved_op='8a7537b0-b834-4191-993a-2871a44d04fa'
    owner=paid_db if case=='wrong_account' else approved_owner
    if owner != paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        ledger_id=str(uuid.uuid4()) if case=='wrong_id' else approved_id
        amount=29 if case=='wrong_amount' else 30
        key='unapproved:dec29:victor' if case=='wrong_campaign' else 'closed-testing:2026-12-29:victor-exact-30-topup'
        await wallet_store.ensure_wallet(owner)
        await database.execute('UPDATE wallets SET available_credits=%s,lifetime_bonus=%s WHERE user_id=%s',(amount,amount,owner))
        await database.execute("""
            INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'bonus',%s,%s,%s)
        """,(ledger_id,owner,amount,amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus',%s)
            """,(str(uuid.uuid4()) if case=='wrong_operation_id' else approved_op,owner,key,amount+1 if case=='wrong_operation_amount' else amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['video_available_credits']) == (Decimal(30) if case=='approved' else Decimal(0))
        assert Decimal(balance['paid_available_credits']) == 0
    finally:
        if owner != paid_db:
            await database.execute('DELETE FROM users WHERE id=%s',(owner,))


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['approved','wrong_account','wrong_id','wrong_amount','wrong_campaign','missing_operation','wrong_operation_amount','wrong_operation_id'])
async def test_dec29_ezekiel_additional_30_credit_grant_is_strictly_owner_bound(paid_db,case):
    from wallet import get_paid_wallet
    approved_owner='a94efe31-ccdc-43b3-ab2c-57986b3065c7'
    approved_id='80ddfbe3-ea60-4191-aca9-05c3d617ff62'
    approved_op='dfa59fac-4f68-4b17-9a30-720f936c28bf'
    owner=paid_db if case=='wrong_account' else approved_owner
    if owner != paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        ledger_id=str(uuid.uuid4()) if case=='wrong_id' else approved_id
        amount=29 if case=='wrong_amount' else 30
        key='unapproved:dec29:ezekiel' if case=='wrong_campaign' else 'closed-testing:2026-12-29:ezekiel-exact-30-topup'
        await wallet_store.ensure_wallet(owner)
        await database.execute('UPDATE wallets SET available_credits=%s,lifetime_bonus=%s WHERE user_id=%s',(amount,amount,owner))
        await database.execute("""
            INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'bonus',%s,%s,%s)
        """,(ledger_id,owner,amount,amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus',%s)
            """,(str(uuid.uuid4()) if case=='wrong_operation_id' else approved_op,owner,key,amount+1 if case=='wrong_operation_amount' else amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['video_available_credits']) == (Decimal(30) if case=='approved' else Decimal(0))
        assert Decimal(balance['paid_available_credits']) == 0
    finally:
        if owner != paid_db:
            await database.execute('DELETE FROM users WHERE id=%s',(owner,))


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['approved','wrong_account','wrong_id','wrong_amount','wrong_campaign','missing_operation','wrong_operation_amount','wrong_operation_id'])

@pytest.mark.parametrize('fixture', [
    ('b7983f99-6c54-43e6-abad-a09e66d7cea5','4939e437-3058-4191-ba21-db6a2cb1cd98','ce1829ac-35c6-4f7d-9fba-1ce2fa381660',237),
    ('b56b9b29-79e4-43fd-8057-89617e185571','14e6ab99-d5a7-4ee6-939a-cc40a64b9e67','6bc1d3a0-f31f-45b4-b413-60210173f5be',142),
])
async def test_dec29_cedgoddy_precious_exact_grants_are_strictly_owner_bound(paid_db,case,fixture):
    from wallet import get_paid_wallet
    approved_owner,approved_id,approved_op,approved_amount=fixture
    owner=paid_db if case=='wrong_account' else approved_owner
    if owner != paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        ledger_id=str(uuid.uuid4()) if case=='wrong_id' else approved_id
        amount=approved_amount-1 if case=='wrong_amount' else approved_amount
        key='unapproved:dec29:cedgoddy-precious' if case=='wrong_campaign' else 'closed-testing:2026-12-29:cedgoddy-precious-exact-topups'
        await wallet_store.ensure_wallet(owner)
        await database.execute('UPDATE wallets SET available_credits=%s,lifetime_bonus=%s WHERE user_id=%s',(amount,amount,owner))
        await database.execute("""
            INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'bonus',%s,%s,%s)
        """,(ledger_id,owner,amount,amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus',%s)
            """,(str(uuid.uuid4()) if case=='wrong_operation_id' else approved_op,owner,key,amount+1 if case=='wrong_operation_amount' else amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['video_available_credits']) == (Decimal(approved_amount) if case=='approved' else Decimal(0))
        assert Decimal(balance['paid_available_credits']) == 0
    finally:
        if owner != paid_db:
            await database.execute('DELETE FROM users WHERE id=%s',(owner,))


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['approved','wrong_account','wrong_id','wrong_amount','wrong_campaign','missing_operation','wrong_operation_amount','wrong_operation_id'])
async def test_dec29_ijbab124_additional_60_credit_grant_is_strictly_owner_bound(paid_db,case):
    from wallet import get_paid_wallet
    approved_owner='21e2db03-af7d-4c87-9326-3260ca1ee508'
    approved_id='80512cf9-3b78-4191-ad8b-0eb710936175'
    approved_op='8593d3c0-7dbe-4989-8e98-4cfab082cb96'
    owner=paid_db if case=='wrong_account' else approved_owner
    if owner != paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        ledger_id=str(uuid.uuid4()) if case=='wrong_id' else approved_id
        amount=59 if case=='wrong_amount' else 60
        key='unapproved:dec29:ijbab124' if case=='wrong_campaign' else 'closed-testing:2026-12-29:ijbab124-exact-60-topup'
        await wallet_store.ensure_wallet(owner)
        await database.execute('UPDATE wallets SET available_credits=%s,lifetime_bonus=%s WHERE user_id=%s',(amount,amount,owner))
        await database.execute("""
            INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'bonus',%s,%s,%s)
        """,(ledger_id,owner,amount,amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus',%s)
            """,(str(uuid.uuid4()) if case=='wrong_operation_id' else approved_op,owner,key,amount+1 if case=='wrong_operation_amount' else amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['video_available_credits']) == (Decimal(60) if case=='approved' else Decimal(0))
        assert Decimal(balance['paid_available_credits']) == 0
    finally:
        if owner != paid_db:
            await database.execute('DELETE FROM users WHERE id=%s',(owner,))



@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['approved','wrong_account','wrong_id','wrong_amount','wrong_campaign','missing_operation','wrong_operation_amount','wrong_operation_id'])
async def test_dec29_ezepaul_additional_190_credit_grant_is_strictly_owner_bound(paid_db,case):
    from wallet import get_paid_wallet
    approved_owner='0f67f603-8516-448c-8a69-5be8dd67022f'
    approved_id='24506a39-7f7c-4191-9bbb-60220f8283da'
    approved_op='6519d216-17e7-4c07-884c-0d2aaf8167d3'
    owner=paid_db if case=='wrong_account' else approved_owner
    if owner != paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        ledger_id=str(uuid.uuid4()) if case=='wrong_id' else approved_id
        amount=189 if case=='wrong_amount' else 190
        key='unapproved:dec29:ezepaul' if case=='wrong_campaign' else 'closed-testing:2026-12-29:ezepaul-exact-190-topup'
        await wallet_store.ensure_wallet(owner)
        await database.execute('UPDATE wallets SET available_credits=%s,lifetime_bonus=%s WHERE user_id=%s',(amount,amount,owner))
        await database.execute("""
            INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'bonus',%s,%s,%s)
        """,(ledger_id,owner,amount,amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus',%s)
            """,(str(uuid.uuid4()) if case=='wrong_operation_id' else approved_op,owner,key,amount+1 if case=='wrong_operation_amount' else amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['video_available_credits']) == (Decimal(190) if case=='approved' else Decimal(0))
        assert Decimal(balance['paid_available_credits']) == 0
    finally:
        if owner != paid_db:
            await database.execute('DELETE FROM users WHERE id=%s',(owner,))


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['approved','wrong_account','wrong_id','wrong_amount','wrong_campaign','missing_operation','wrong_operation_amount','wrong_operation_id'])
async def test_dec30_exact_142_credit_grant_is_strictly_owner_bound(paid_db,case):
    from wallet import get_paid_wallet
    approved_owner='85ed16c0-8eb4-4d9a-b495-34888a11ce3c'
    approved_id='1d4f3d2f-0592-412d-9577-6bde86ce6495'
    approved_op='1f9da46c-bbe3-4a5a-8b9e-457267ff059a'
    owner=paid_db if case=='wrong_account' else approved_owner
    if owner != paid_db:
        await database.execute('INSERT INTO users(id) VALUES (%s)',(owner,))
    try:
        ledger_id=str(uuid.uuid4()) if case=='wrong_id' else approved_id
        amount=141 if case=='wrong_amount' else 142
        key='unapproved:dec30:test' if case=='wrong_campaign' else 'closed-testing:2026-12-30:unit-test'
        await wallet_store.ensure_wallet(owner)
        await database.execute('UPDATE wallets SET available_credits=%s,lifetime_bonus=%s WHERE user_id=%s',(amount,amount,owner))
        await database.execute("""
            INSERT INTO credit_ledger (id,user_id,entry_type,amount,balance_after,operation_key)
            VALUES (%s,%s,'bonus',%s,%s,%s)
        """,(ledger_id,owner,amount,amount,key))
        if case!='missing_operation':
            await database.execute("""
                INSERT INTO wallet_operations (id,user_id,operation_key,operation_type,amount)
                VALUES (%s,%s,%s,'tester_bonus',%s)
            """,(str(uuid.uuid4()) if case=='wrong_operation_id' else approved_op,owner,key,amount+1 if case=='wrong_operation_amount' else amount))
        balance=await get_paid_wallet(owner)
        assert Decimal(balance['video_available_credits']) == (Decimal(142) if case=='approved' else Decimal(0))
        assert Decimal(balance['paid_available_credits']) == 0
    finally:
        if owner != paid_db:
            await database.execute('DELETE FROM users WHERE id=%s',(owner,))


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['approved','wrong_id','wrong_operation','wrong_amount','wrong_key','missing_operation','wrong_account'])
async def test_ai_edit_specific_test_grant_isolated(paid_db, monkeypatch, case):
    from paid_access import AI_EDIT_TEST_GRANTS, AI_EDIT_TEST_KEY
    from wallet import get_paid_wallet
    user = paid_db
    ledger_id, op_id = str(uuid.uuid4()), str(uuid.uuid4())
    approved_user = str(uuid.uuid4()) if case == 'wrong_account' else user
    monkeypatch.setitem(AI_EDIT_TEST_GRANTS, approved_user, (ledger_id, op_id))
    await fund_paid(user,'40')
    amount = Decimal(141 if case == 'wrong_amount' else 142)
    key = 'unapproved:edit' if case == 'wrong_key' else AI_EDIT_TEST_KEY
    await database.execute('UPDATE wallets SET available_credits=available_credits+%s,lifetime_bonus=lifetime_bonus+%s WHERE user_id=%s',(amount,amount,user))
    await database.execute("""INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key)
        VALUES (%s,%s,'bonus',%s,%s,%s)""",
        (str(uuid.uuid4()) if case=='wrong_id' else ledger_id,user,amount,amount+40,key))
    if case!='missing_operation':
        await database.execute("""INSERT INTO wallet_operations(id,user_id,operation_key,operation_type,amount)
            VALUES (%s,%s,%s,'tester_bonus',%s)""",
            (str(uuid.uuid4()) if case=='wrong_operation' else op_id,user,key,amount))
    balance=await get_paid_wallet(user)
    assert Decimal(balance['paid_available_credits'])==40
    assert Decimal(balance['video_available_credits'])==40
    assert Decimal(balance['ai_video_edit_available_credits'])==(182 if case=='approved' else 40)


@pytest.mark.asyncio
async def test_ai_edit_specific_grant_reserve_release_capture(paid_db, monkeypatch):
    from paid_access import AI_EDIT_TEST_GRANTS, AI_EDIT_TEST_KEY
    from wallet import get_paid_wallet
    import ai_video_edit
    user=paid_db
    ledger_id, op_id, asset_id = (str(uuid.uuid4()) for _ in range(3))
    monkeypatch.setitem(AI_EDIT_TEST_GRANTS, user, (ledger_id, op_id))
    monkeypatch.setattr(ai_video_edit,'enabled',lambda: True)
    monkeypatch.setattr(ai_video_edit,'quote',lambda duration: {'recommended_credits':142,'model':ai_video_edit.MODEL,'resolution':ai_video_edit.RESOLUTION})
    await fund_paid(user,'40')
    await database.execute('UPDATE wallets SET available_credits=available_credits+142,lifetime_bonus=lifetime_bonus+142 WHERE user_id=%s',(user,))
    await database.execute("""INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key)
        VALUES (%s,%s,'bonus',142,182,%s)""",(ledger_id,user,AI_EDIT_TEST_KEY))
    await database.execute("""INSERT INTO wallet_operations(id,user_id,operation_key,operation_type,amount)
        VALUES (%s,%s,%s,'tester_bonus',142)""",(op_id,user,AI_EDIT_TEST_KEY))
    # This is the disposable PostgreSQL fixture. Apply the already-live additive source schema.
    await database.execute('ALTER TABLE media_assets ADD COLUMN IF NOT EXISTS duration_seconds NUMERIC(8,4)')
    await database.execute('ALTER TABLE media_assets DROP CONSTRAINT IF EXISTS media_assets_asset_type_check')
    await database.execute("ALTER TABLE media_assets ADD CONSTRAINT media_assets_asset_type_check CHECK (asset_type IN ('source_image','source_video'))")
    try:
        await database.execute("""INSERT INTO media_assets(id,user_id,asset_type,object_key,content_type,size_bytes,duration_seconds)
            VALUES (%s,%s,'source_video',%s,'video/mp4',1024,6)""",(asset_id,user,'source-videos/'+asset_id+'.mp4'))
        kwargs=dict(prompt='change color',provider='magic-hour',model=ai_video_edit.MODEL,resolution=ai_video_edit.RESOLUTION,
                    duration_seconds=6,generation_type='ai-video-edit',source_video_id=asset_id,credit_limit=Decimal(142))
        results=await asyncio.gather(*(generation_service.create_reserved_generation(user,'edit-grant-'+str(i),**kwargs) for i in range(2)),return_exceptions=True)
        accepted=[r for r in results if isinstance(r,dict)]
        assert len(accepted)==1
        assert sum(isinstance(r,generation_service.InsufficientCredits) for r in results)==1
        balance=await get_paid_wallet(user)
        assert Decimal(balance['paid_available_credits'])==40
        assert Decimal(balance['video_available_credits'])==40
        assert Decimal(balance['ai_video_edit_available_credits'])==40
        await wallet_store.wallet_release(user,Decimal(142),accepted[0]['generation_id'],'edit-grant-failure')
        assert Decimal((await get_paid_wallet(user))['ai_video_edit_available_credits'])==182
        job=await generation_service.create_reserved_generation(user,'edit-grant-retry',**kwargs)
        await wallet_store.wallet_capture(user,Decimal(142),job['generation_id'],'edit-grant-success')
        balance=await get_paid_wallet(user)
        assert Decimal(balance['ai_video_edit_available_credits'])==40
        assert Decimal(balance['paid_available_credits'])==40
        assert Decimal(balance['video_available_credits'])==40
    finally:
        await database.execute('DELETE FROM media_assets WHERE id=%s',(asset_id,))
        await database.execute('ALTER TABLE media_assets DROP CONSTRAINT IF EXISTS media_assets_asset_type_check')
        await database.execute("ALTER TABLE media_assets ADD CONSTRAINT media_assets_asset_type_check CHECK (asset_type IN ('source_image'))")

@pytest.mark.asyncio
@pytest.mark.parametrize('valid_receipt',[True,False])
@pytest.mark.parametrize('historical_consumed',[409,469,546])
async def test_owner_shared_creation_grant_is_single_exact_allowance(paid_db,monkeypatch,valid_receipt,historical_consumed):
    from paid_access import AI_EDIT_TEST_GRANTS, AI_EDIT_TEST_KEY, SHARED_EDIT_GRANT_BASELINES
    from wallet import get_paid_wallet
    user=paid_db
    ledger_id,op_id=str(uuid.uuid4()),str(uuid.uuid4())
    monkeypatch.setitem(AI_EDIT_TEST_GRANTS,user,(ledger_id,op_id))
    monkeypatch.setitem(SHARED_EDIT_GRANT_BASELINES,user,Decimal(historical_consumed))
    # Synthetic historical fully-consumed purchase models the verified baseline.
    await fund_paid(user,str(historical_consumed))
    await database.execute('UPDATE wallets SET available_credits=142,lifetime_consumed=%s,lifetime_bonus=142 WHERE user_id=%s',(historical_consumed,user))
    await database.execute("""INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key)
        VALUES (%s,%s,'bonus',142,142,%s)""",(ledger_id,user,AI_EDIT_TEST_KEY))
    await database.execute("""INSERT INTO wallet_operations(id,user_id,operation_key,operation_type,amount)
        VALUES (%s,%s,%s,'tester_bonus',142)""",(op_id if valid_receipt else str(uuid.uuid4()),user,AI_EDIT_TEST_KEY))
    async def check(n):
        balance=await get_paid_wallet(user)
        assert {Decimal(balance[k]) for k in ('paid_available_credits','video_available_credits','ai_video_edit_available_credits')}=={Decimal(n)}
    await check(142 if valid_receipt else 0)
    if not valid_receipt:return
    # Director and picture editing are direct consumption; generation reserve
    # shares the same counters. No route may obtain a second copy of the grant.
    await database.execute('UPDATE wallets SET available_credits=112,lifetime_consumed=%s WHERE user_id=%s',(historical_consumed+30,user))
    await check(112)
    await database.execute('UPDATE wallets SET available_credits=0,reserved_credits=112 WHERE user_id=%s',(user,))
    await check(0)
    await database.execute('UPDATE wallets SET available_credits=112,reserved_credits=0 WHERE user_id=%s',(user,))
    await check(112)
    await database.execute('UPDATE wallets SET available_credits=0,lifetime_consumed=%s WHERE user_id=%s',(historical_consumed+142,user))
    await check(0)
    # Unverified bonus cannot revive a consumed grant; verified purchase can.
    await database.execute('UPDATE wallets SET available_credits=80,lifetime_bonus=lifetime_bonus+80 WHERE user_id=%s',(user,))
    await check(0)
    await fund_paid(user,'40')
    await check(40)

@pytest.mark.asyncio
async def test_shared_creation_grant_respects_revocation(paid_db,monkeypatch):
    from paid_access import AI_EDIT_TEST_GRANTS, AI_EDIT_TEST_KEY, SHARED_EDIT_GRANT_BASELINES
    from wallet import get_paid_wallet
    user=paid_db;ledger_id,op_id=str(uuid.uuid4()),str(uuid.uuid4())
    monkeypatch.setitem(AI_EDIT_TEST_GRANTS,user,(ledger_id,op_id))
    monkeypatch.setitem(SHARED_EDIT_GRANT_BASELINES,user,Decimal(0))
    await wallet_store.ensure_wallet(user)
    await database.execute('UPDATE wallets SET available_credits=142,lifetime_bonus=142 WHERE user_id=%s',(user,))
    await database.execute("""INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key)
        VALUES (%s,%s,'bonus',142,142,%s)""",(ledger_id,user,AI_EDIT_TEST_KEY))
    await database.execute("""INSERT INTO wallet_operations(id,user_id,operation_key,operation_type,amount)
        VALUES (%s,%s,%s,'tester_bonus',142)""",(op_id,user,AI_EDIT_TEST_KEY))
    await database.execute("""INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key,created_at)
        VALUES (%s,%s,'tester_bonus_revocation',-142,0,'test-revoke',NOW()+interval '1 second')""",(str(uuid.uuid4()),user))
    # New unrelated bonus must not revive the old revoked grant.
    await database.execute('UPDATE wallets SET available_credits=90,lifetime_bonus=lifetime_bonus+90 WHERE user_id=%s',(user,))
    balance=await get_paid_wallet(user)
    assert {Decimal(balance[k]) for k in ('paid_available_credits','video_available_credits','ai_video_edit_available_credits')}=={Decimal(0)}


def test_zion_shared_grant_uses_existing_exact_receipts():
    from paid_access import AI_EDIT_TEST_GRANTS, SHARED_EDIT_GRANT_BASELINES
    owner='e9e20683-8830-439a-a416-187650950b0f'
    assert AI_EDIT_TEST_GRANTS[owner] == ('eaec401f-e114-4e9e-8da6-ce03711e27ad','90ad8546-26dd-4660-8aa0-ca270e86cb50')
    assert SHARED_EDIT_GRANT_BASELINES[owner] == Decimal(469)


def test_ezekiel_shared_grant_uses_existing_exact_receipts():
    from paid_access import AI_EDIT_TEST_GRANTS, SHARED_EDIT_GRANT_BASELINES
    owner='a94efe31-ccdc-43b3-ab2c-57986b3065c7'
    assert AI_EDIT_TEST_GRANTS[owner] == ('a7c5f531-3793-4b91-aee7-86cc002c9392','edf10a6f-9439-4225-8efa-d686373433eb')
    assert SHARED_EDIT_GRANT_BASELINES[owner] == Decimal(546)

@pytest.mark.asyncio
@pytest.mark.parametrize('receipt_valid',[True,False])
async def test_exact_existing_older_30_is_shared_once_without_minting(paid_db,monkeypatch,receipt_valid):
    from paid_access import AI_EDIT_TEST_GRANTS, AI_EDIT_TEST_KEY, SHARED_EDIT_GRANT_BASELINES, SHARED_EXISTING_OLDER_RECEIPTS
    from wallet import get_paid_wallet
    user=paid_db
    old_ids=[(str(uuid.uuid4()),str(uuid.uuid4()),amount) for amount in (284,90,112,60,30)]
    new_ledger,new_op=str(uuid.uuid4()),str(uuid.uuid4())
    monkeypatch.setitem(AI_EDIT_TEST_GRANTS,user,(new_ledger,new_op))
    monkeypatch.setitem(SHARED_EDIT_GRANT_BASELINES,user,Decimal(546))
    monkeypatch.setitem(SHARED_EXISTING_OLDER_RECEIPTS,user,tuple(old_ids))
    await wallet_store.ensure_wallet(user)
    for i,(ledger,operation,amount) in enumerate(old_ids):
        key='older-receipt:'+str(i)
        await database.execute("""INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key,created_at)
          VALUES (%s,%s,'bonus',%s,%s,%s,NOW()-interval '1 day')""",(ledger,user,amount,amount,key))
        await database.execute("""INSERT INTO wallet_operations(id,user_id,operation_key,operation_type,amount)
          VALUES (%s,%s,%s,'tester_bonus',%s)""",(operation if receipt_valid or i!=4 else str(uuid.uuid4()),user,key,amount))
    await database.execute("""INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key)
        VALUES (%s,%s,'bonus',142,172,%s)""",(new_ledger,user,AI_EDIT_TEST_KEY))
    await database.execute("""INSERT INTO wallet_operations(id,user_id,operation_key,operation_type,amount)
        VALUES (%s,%s,%s,'tester_bonus',142)""",(new_op,user,AI_EDIT_TEST_KEY))
    await database.execute('UPDATE wallets SET available_credits=142,lifetime_bonus=718,lifetime_consumed=576 WHERE user_id=%s',(user,))
    async def check(total,allowed):
        b=await get_paid_wallet(user)
        assert Decimal((await wallet_store.wallet_balance(user))['wallet']['available_credits'])==Decimal(total)
        assert {Decimal(b[k]) for k in ('paid_available_credits','video_available_credits','ai_video_edit_available_credits')}=={Decimal(allowed)}
    await check(142,142 if receipt_valid else 112)
    if not receipt_valid:return
    # Subsequent use counts once from the combined single wallet.
    await database.execute('UPDATE wallets SET available_credits=112,lifetime_consumed=606 WHERE user_id=%s',(user,))
    await check(112,112)
    await database.execute('UPDATE wallets SET available_credits=0,reserved_credits=112 WHERE user_id=%s',(user,))
    await check(0,0)
    await database.execute('UPDATE wallets SET available_credits=112,reserved_credits=0 WHERE user_id=%s',(user,))
    await check(112,112)
    await database.execute('UPDATE wallets SET available_credits=0,lifetime_consumed=718 WHERE user_id=%s',(user,))
    await check(0,0)
    await database.execute('UPDATE wallets SET available_credits=50,lifetime_bonus=768 WHERE user_id=%s',(user,))
    await check(50,0)


def test_exact_older_30_approval_applies_only_to_ezekiel():
    from paid_access import SHARED_EXISTING_OLDER_RECEIPTS
    owner='a94efe31-ccdc-43b3-ab2c-57986b3065c7'
    assert set(SHARED_EXISTING_OLDER_RECEIPTS)=={owner}
    assert len(SHARED_EXISTING_OLDER_RECEIPTS[owner])==5
    assert sum(r[2] for r in SHARED_EXISTING_OLDER_RECEIPTS[owner])==576


@pytest.mark.asyncio
@pytest.mark.parametrize('valid',[True,False])
async def test_owner_144_exact_shared_receipt(paid_db,monkeypatch,valid):
    import paid_access
    from wallet import get_paid_wallet
    user=paid_db
    ledger,operation,key=str(uuid.uuid4()),str(uuid.uuid4()),'owner-exact-test'
    monkeypatch.setattr(paid_access,'OWNER_SHARED_GRANT',
        (user,ledger,operation,key,Decimal(144),Decimal(2890)))
    await wallet_store.ensure_wallet(user)
    await database.execute("""INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,operation_key)
        VALUES (%s,%s,'bonus',144,344,%s)""",(ledger,user,key))
    await database.execute("""INSERT INTO wallet_operations(id,user_id,operation_key,operation_type,amount)
        VALUES (%s,%s,%s,'tester_bonus',144)""",(operation if valid else str(uuid.uuid4()),user,key))
    async def check(balance,consumed,reserved,expected):
        await database.execute("""UPDATE wallets SET available_credits=%s, lifetime_bonus=3034,
            lifetime_consumed=%s, reserved_credits=%s WHERE user_id=%s""",(balance,consumed,reserved,user))
        b=await get_paid_wallet(user)
        assert {Decimal(b[k]) for k in ('paid_available_credits','video_available_credits','ai_video_edit_available_credits')}=={Decimal(expected)}
    await check(344,2890,0,144 if valid else 0)
    if not valid:return
    await check(314,2920,0,114)
    await check(200,2920,114,0)
    await check(314,2920,0,114)
    await check(200,3034,0,0)
    await check(314,2920,0,114)
    await database.execute("""INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after)
        VALUES (%s,%s,'tester_bonus_revocation',-30,284)""",(str(uuid.uuid4()),user))
    await check(284,2920,0,84)
    assert await paid_access.owner_shared_remaining(None,str(uuid.uuid4()),{})==0

