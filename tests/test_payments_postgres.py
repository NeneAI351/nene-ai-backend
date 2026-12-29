"""PostgreSQL integration tests for Paystack payment fulfilment.

These run against the disposable PostgreSQL service configured in CI. They exercise
real transactions, row/advisory locks, unique constraints, wallet balance updates,
and the credit ledger; no real Paystack API or live money is used.
"""
import asyncio
import json
import os
import uuid
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi import HTTPException

import database
import payments
from wallet_store import initialize_wallet_schema


pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def payment_db():
    if not os.getenv("DATABASE_URL"):
        pytest.skip("DATABASE_URL is required for PostgreSQL payment integration tests")
    await database.start_database()
    await database.initialize_schema()
    await payments.initialize_payment_schema()
    await initialize_wallet_schema()
    user_id = str(uuid.uuid4())
    async with database._pool.connection() as conn:
        await conn.execute(
            "INSERT INTO users(id,email,display_name) VALUES (%s,%s,'payment integration test')",
            (user_id, f"{user_id}@example.test"),
        )
        await conn.commit()
    try:
        yield user_id
    finally:
        async with database._pool.connection() as conn:
            await conn.execute("DELETE FROM users WHERE id=%s", (user_id,))
            await conn.commit()
        await database.close_database()


async def create_order(user_id, *, reference=None, amount_kobo=500000, credits="400"):
    reference = reference or "nene_" + uuid.uuid4().hex
    async with database._pool.connection() as conn:
        await conn.execute(
            """INSERT INTO payment_orders
               (id,user_id,reference,package_id,amount_kobo,currency,credits,status)
               VALUES (%s,%s,%s,'starter',%s,'NGN',%s,'pending')""",
            (str(uuid.uuid4()), user_id, reference, amount_kobo, Decimal(credits)),
        )
        await conn.commit()
    return reference


def successful_transaction(reference, *, transaction_id=987654321, amount=500000, currency="NGN"):
    return {
        "reference": reference,
        "domain": "test",
        "status": "success",
        "id": transaction_id,
        "amount": amount,
        "currency": currency,
    }


async def wallet_snapshot(user_id):
    row = await database.fetch_one(
        """SELECT available_credits,lifetime_purchased FROM wallets WHERE user_id=%s""",
        (user_id,),
    )
    ledger = await database.fetch_all(
        """SELECT entry_type,amount,operation_key,metadata FROM credit_ledger
           WHERE user_id=%s AND operation_key LIKE %s""",
        (user_id, "payment:%"),
    )
    return row, ledger


async def test_postgres_duplicate_success_notifications_credit_once(payment_db):
    user_id = payment_db
    reference = await create_order(user_id)
    transaction = successful_transaction(reference)

    first, second = await asyncio.gather(
        payments._fulfill_verified_transaction(transaction),
        payments._fulfill_verified_transaction(transaction),
    )
    wallet, ledger = await wallet_snapshot(user_id)

    assert sorted([first.get("duplicate", False), second.get("duplicate", False)]) == [False, True]
    assert Decimal(wallet["available_credits"]) == Decimal("400")
    assert Decimal(wallet["lifetime_purchased"]) == Decimal("400")
    assert len(ledger) == 1
    assert ledger[0]["operation_key"] == "payment:" + reference


async def test_postgres_transaction_id_cannot_be_reused_for_another_order(payment_db):
    user_id = payment_db
    first_reference = await create_order(user_id)
    second_reference = await create_order(user_id)
    tx_id = 123450001

    first = await payments._fulfill_verified_transaction(
        successful_transaction(first_reference, transaction_id=tx_id)
    )
    assert first["credited"] is True

    with pytest.raises(HTTPException) as exc:
        await payments._fulfill_verified_transaction(
            successful_transaction(second_reference, transaction_id=tx_id)
        )
    assert exc.value.status_code == 409

    wallet, ledger = await wallet_snapshot(user_id)
    assert Decimal(wallet["available_credits"]) == Decimal("400")
    assert len(ledger) == 1


async def test_postgres_amount_mismatch_does_not_create_or_credit_wallet(payment_db):
    user_id = payment_db
    reference = await create_order(user_id)

    with pytest.raises(HTTPException) as exc:
        await payments._fulfill_verified_transaction(
            successful_transaction(reference, amount=499999)
        )
    assert exc.value.status_code == 400
    assert "amount" in str(exc.value.detail).lower()

    wallet = await database.fetch_one("SELECT available_credits FROM wallets WHERE user_id=%s", (user_id,))
    ledger = await database.fetch_all("SELECT id FROM credit_ledger WHERE user_id=%s", (user_id,))
    order = await database.fetch_one("SELECT status,provider_transaction_id FROM payment_orders WHERE reference=%s", (reference,))
    assert wallet is None
    assert ledger == []
    assert order["status"] == "pending"
    assert order["provider_transaction_id"] is None


async def test_postgres_currency_mismatch_does_not_credit_wallet(payment_db):
    user_id = payment_db
    reference = await create_order(user_id)

    with pytest.raises(HTTPException) as exc:
        await payments._fulfill_verified_transaction(
            successful_transaction(reference, currency="USD")
        )
    assert exc.value.status_code == 400
    wallet, ledger = await wallet_snapshot(user_id)
    assert wallet is None
    assert ledger == []


async def test_postgres_repeated_notification_with_different_transaction_id_is_rejected(payment_db):
    user_id = payment_db
    reference = await create_order(user_id)
    await payments._fulfill_verified_transaction(
        successful_transaction(reference, transaction_id=123450002)
    )

    with pytest.raises(HTTPException) as exc:
        await payments._fulfill_verified_transaction(
            successful_transaction(reference, transaction_id=123450003)
        )
    assert exc.value.status_code == 409

    wallet, ledger = await wallet_snapshot(user_id)
    assert Decimal(wallet["available_credits"]) == Decimal("400")
    assert len(ledger) == 1


async def create_generation(user_id):
    generation_id = str(uuid.uuid4())
    async with database._pool.connection() as conn:
        await conn.execute(
            """INSERT INTO generations
               (id,user_id,provider,generation_type,status,request)
               VALUES (%s,%s,'test-provider','text_to_video','queued','{}'::jsonb)""",
            (generation_id, user_id),
        )
        await conn.execute(
            """INSERT INTO wallets(user_id,available_credits)
               VALUES (%s,100) ON CONFLICT(user_id) DO UPDATE SET available_credits=100""",
            (user_id,),
        )
        await conn.commit()
    return generation_id


async def test_postgres_wallet_reservation_and_failure_release_restore_balance(payment_db):
    from wallet_store import wallet_reserve, wallet_release

    user_id = payment_db
    generation_id = await create_generation(user_id)
    reserved = await wallet_reserve(user_id, Decimal("30"), generation_id, "test-failed-generation")
    assert Decimal(reserved["available_credits"]) == Decimal("70")
    assert Decimal(reserved["reserved_credits"]) == Decimal("30")

    released = await wallet_release(user_id, Decimal("30"), generation_id, "test-failed-generation")
    assert Decimal(released["available_credits"]) == Decimal("100")
    assert Decimal(released["reserved_credits"]) == Decimal("0")

    wallet = await database.fetch_one(
        "SELECT available_credits,reserved_credits FROM wallets WHERE user_id=%s", (user_id,)
    )
    generation = await database.fetch_one(
        "SELECT credits_reserved,credits_charged FROM generations WHERE id=%s", (generation_id,)
    )
    assert Decimal(wallet["available_credits"]) == Decimal("100")
    assert Decimal(wallet["reserved_credits"]) == Decimal("0")
    assert Decimal(generation["credits_reserved"]) == Decimal("30")
    assert Decimal(generation["credits_charged"]) == Decimal("0")


async def test_postgres_duplicate_reservation_operation_does_not_deduct_twice(payment_db):
    from wallet_store import wallet_reserve

    user_id = payment_db
    generation_id = await create_generation(user_id)
    first, second = await asyncio.gather(
        wallet_reserve(user_id, Decimal("25"), generation_id, "same-reservation"),
        wallet_reserve(user_id, Decimal("25"), generation_id, "same-reservation"),
    )
    assert sorted([first.get("duplicate", False), second.get("duplicate", False)]) == [False, True]
    wallet = await database.fetch_one(
        "SELECT available_credits,reserved_credits FROM wallets WHERE user_id=%s", (user_id,)
    )
    ledger = await database.fetch_all(
        "SELECT operation_key FROM credit_ledger WHERE user_id=%s AND operation_key=%s",
        (user_id, "reserve:same-reservation"),
    )
    assert Decimal(wallet["available_credits"]) == Decimal("75")
    assert Decimal(wallet["reserved_credits"]) == Decimal("25")
    assert len(ledger) == 1


async def test_postgres_capture_consumes_reserved_credits_once(payment_db):
    from wallet_store import wallet_reserve, wallet_capture

    user_id = payment_db
    generation_id = await create_generation(user_id)
    await wallet_reserve(user_id, Decimal("40"), generation_id, "successful-generation")
    captured = await wallet_capture(user_id, Decimal("40"), generation_id, "successful-generation")
    duplicate = await wallet_capture(user_id, Decimal("40"), generation_id, "successful-generation")

    wallet = await database.fetch_one(
        "SELECT available_credits,reserved_credits,lifetime_consumed FROM wallets WHERE user_id=%s",
        (user_id,),
    )
    generation = await database.fetch_one(
        "SELECT credits_reserved,credits_charged FROM generations WHERE id=%s", (generation_id,)
    )
    assert captured["duplicate"] is False
    assert duplicate["duplicate"] is True
    assert Decimal(wallet["available_credits"]) == Decimal("60")
    assert Decimal(wallet["reserved_credits"]) == Decimal("0")
    assert Decimal(wallet["lifetime_consumed"]) == Decimal("40")
    assert Decimal(generation["credits_reserved"]) == Decimal("40")
    assert Decimal(generation["credits_charged"]) == Decimal("40")

async def test_postgres_enterprise_payment_credits_exactly_once_and_rejects_wrong_amount(payment_db):
    user_id = payment_db
    reference = await create_order(user_id, amount_kobo=50000000, credits="45000")
    async with database._pool.connection() as conn:
        await conn.execute("UPDATE payment_orders SET package_id='enterprise' WHERE reference=%s",(reference,))
        await conn.commit()
    with pytest.raises(HTTPException) as exc:
        await payments._fulfill_verified_transaction(
            successful_transaction(reference, amount=49999999)
        )
    assert exc.value.status_code == 400
    txn=successful_transaction(reference, amount=50000000)
    first,second=await asyncio.gather(payments._fulfill_verified_transaction(txn),payments._fulfill_verified_transaction(txn))
    wallet,ledger=await wallet_snapshot(user_id)
    assert sorted([first.get("duplicate",False),second.get("duplicate",False)]) == [False,True]
    assert Decimal(wallet["available_credits"]) == Decimal("45000")
    assert Decimal(wallet["lifetime_purchased"]) == Decimal("45000")
    assert len(ledger)==1 and Decimal(ledger[0]["amount"])==Decimal("45000")

async def test_reconcile_background_claims_once_and_credits_paid_order(payment_db,monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setenv("PAYSTACK_MODE","test")
    reference=await create_order(payment_db)
    async with database._pool.connection() as conn:
        await conn.execute("UPDATE payment_orders SET updated_at=NOW()-INTERVAL '3 minutes' WHERE reference=%s",(reference,))
    a,b=await asyncio.gather(payments.claim_reconciliation_batch(),payments.claim_reconciliation_batch())
    claimed=[r for r in a+b if r["reference"]==reference]
    assert len(claimed)==1
    monkeypatch.setattr(payments,"_paystack_get",AsyncMock(return_value=successful_transaction(reference,transaction_id=123456780)))
    await payments.reconcile_order(claimed[0])
    await payments.reconcile_order(claimed[0])
    wallet,ledger=await wallet_snapshot(payment_db)
    assert wallet["available_credits"]==Decimal(400)
    assert len(ledger)==1
    receipt=await payments.payment_receipt(reference,payment_db)
    assert receipt["credits"]=="400.00"
    with pytest.raises(HTTPException) as exc:
        await payments.payment_receipt(reference,str(uuid.uuid4()))
    assert exc.value.status_code==404


async def test_reconciliation_marks_abandoned_without_credit_and_accepts_late_success(payment_db,monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setenv("PAYSTACK_MODE","test")
    reference=await create_order(payment_db)
    order=await database.fetch_one("SELECT reference,mode,status,amount_kobo,currency FROM payment_orders WHERE reference=%s",(reference,))
    tx=successful_transaction(reference,transaction_id=123456781)
    monkeypatch.setattr(payments,"_paystack_get",AsyncMock(return_value={**tx,"status":"abandoned"}))
    assert (await payments.reconcile_order(order))["credited"] is False
    assert (await database.fetch_one("SELECT status FROM payment_orders WHERE reference=%s",(reference,)))["status"]=="abandoned"
    assert (await wallet_snapshot(payment_db))[1]==[]
    await payments._fulfill_verified_transaction(tx)
    await payments.reconcile_order(order)
    assert (await database.fetch_one("SELECT status FROM payment_orders WHERE reference=%s",(reference,)))["status"]=="success"
    assert len((await wallet_snapshot(payment_db))[1])==1
    recent=await payments.recent_payments(payment_db)
    assert recent["orders"][0]["reference"]==reference
    assert recent["orders"][0]["authorization_url"] is None
    assert await payments.recent_payments(str(uuid.uuid4()))=={"ok":True,"orders":[]}


async def test_checkout_idempotency_survives_lost_response(payment_db,monkeypatch):
    from unittest.mock import AsyncMock,MagicMock
    from datetime import datetime,timezone
    monkeypatch.setenv("PAYSTACK_MODE","test")
    monkeypatch.setenv("PAYSTACK_SECRET_KEY","sk_test_fixture_only")
    monkeypatch.setattr(payments,"require_account_agreement",AsyncMock(return_value={"refund_policy_version":"fixture","accepted_at":datetime.now(timezone.utc)}))
    client=MagicMock()
    response=MagicMock()
    response.json.return_value={"status":True,"data":{"authorization_url":"https://checkout.paystack.com/fixture","access_code":"fixture"}}
    client.post=AsyncMock(return_value=response)
    factory=MagicMock()
    factory.return_value.__aenter__.return_value=client
    monkeypatch.setattr(payments.httpx,"AsyncClient",factory)
    req=payments.CheckoutRequest(package_id="starter",email="owner@example.test",checkout_key=uuid.uuid4())
    first=await payments.create_checkout(req,payment_db)
    retry=await payments.create_checkout(req,payment_db)
    assert first["reference"]==retry["reference"]
    assert first["authorization_url"]==retry["authorization_url"]
    assert client.post.await_count==1
    assert client.post.call_args.kwargs["json"]["callback_url"]=="https://neneai.app/credits.html"
    with pytest.raises(HTTPException) as error:
        await payments.create_checkout(req.model_copy(update={"package_id":"creator"}),payment_db)
    assert error.value.status_code==409
    assert client.post.await_count==1
