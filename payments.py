"""Paystack test-mode credit checkout and idempotent fulfilment.

Live payments are disabled unless PAYSTACK_MODE=live is explicitly configured.
Never grant credits from a browser redirect: verify with Paystack or validate its
signed webhook, then match reference, user-owned order, amount and currency.
"""
from __future__ import annotations

import asyncio
import logging
import hashlib
import hmac
import json
import os
import re
import uuid
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field, ConfigDict

import database
import credit_confirmations
from billing_policy import POLICY_VERSION, REFUND_POLICY
from account_agreement_store import require_account_agreement
from auth import get_authenticated_user_id
from security_boundaries import hosted
from support_feedback_rate_limit import enforce_rate_limit as enforce_payment_rate_limit

router = APIRouter(prefix="/api/payments", tags=["payments"])

# Fixed server-owned packages; clients cannot choose an amount or credit count.
PACKAGES: dict[str, dict[str, Any]] = {
    "starter": {"amount_kobo": 500000, "credits": Decimal("400"), "label": "Starter"},
    "creator": {"amount_kobo": 1500000, "credits": Decimal("1300"), "label": "Creator"},
    "pro": {"amount_kobo": 3500000, "credits": Decimal("3100"), "label": "Pro"},
    "studio": {"amount_kobo": 5000000, "credits": Decimal("4500"), "label": "Studio"},
    "business": {"amount_kobo": 10000000, "credits": Decimal("9000"), "label": "Business"},
    "business_plus": {"amount_kobo": 20000000, "credits": Decimal("18000"), "label": "Business Plus"},
    "enterprise": {"amount_kobo": 50000000, "credits": Decimal("45000"), "label": "Enterprise"},
}
logger = logging.getLogger(__name__)
REFERENCE_RE = re.compile(r"^nene_[0-9a-f]{32}$")


def is_valid_webhook_signature(secret: str, raw_body: bytes, signature: str) -> bool:
    """Constant-time validation of Paystack's SHA-512 raw-body signature."""
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, signature)


def is_valid_checkout_email(email: str) -> bool:
    """Reject whitespace and malformed address separators before checkout."""
    return bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", (email or "").strip()))


def is_valid_checkout_url(value: Any) -> bool:
    """Only hand the customer an HTTPS checkout on Paystack's exact host."""
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value):
        return False
    try:
        url = urlsplit(value)
        return (url.scheme == "https" and url.hostname == "checkout.paystack.com"
                and url.port in (None, 443) and not url.username and not url.password
                and bool(url.path.strip("/")) and "\\" not in value)
    except ValueError:
        return False


def payment_mode() -> str:
    return os.getenv("PAYSTACK_MODE", "test").strip().lower()


def paystack_secret() -> str:
    return os.getenv("PAYSTACK_SECRET_KEY", "").strip()


def live_checkout_enabled() -> bool:
    """New sales require both release approval and an enabled generation path.

    This gate does not block reconciliation of an existing payment order.
    """
    return (payment_mode() == "live"
            and os.getenv("PAYSTACK_LIVE_PAYMENTS_APPROVED", "").lower() == "true"
            and os.getenv("NENE_DURABLE_GENERATION_CREATE_ENABLED", "").strip().lower() == "true")


def _test_mode_only() -> None:
    mode = payment_mode()
    secret = paystack_secret()
    if mode not in {"test", "live"}:
        raise HTTPException(status_code=503, detail="Payment mode is invalid.")
    if not secret:
        raise HTTPException(status_code=503, detail="Payment checkout is not configured.")
    if mode == "test" and not secret.startswith("sk_test_"):
        raise HTTPException(status_code=503, detail="Test mode requires a Paystack test secret key.")
    if mode == "live" and not secret.startswith("sk_live_"):
        raise HTTPException(status_code=503, detail="Live mode requires a Paystack live secret key.")
    # Additional deliberate live launch gate: no accidental switch by setting a key alone.
    if mode == "live" and os.getenv("PAYSTACK_LIVE_PAYMENTS_APPROVED", "").lower() != "true":
        raise HTTPException(status_code=503, detail="Live payments are locked until business approval and launch checks are complete.")


async def initialize_payment_schema() -> None:
    if database._pool is None:
        return
    async with database._pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS privacy_payment_archive (
                    reference TEXT PRIMARY KEY,provider TEXT NOT NULL,mode TEXT NOT NULL,
                    amount_kobo BIGINT NOT NULL,currency TEXT NOT NULL,status TEXT NOT NULL,
                    provider_transaction_id TEXT,created_at TIMESTAMPTZ NOT NULL,paid_at TIMESTAMPTZ,
                    retain_until TIMESTAMPTZ NOT NULL DEFAULT NOW()+INTERVAL '7 years');
                ALTER TABLE privacy_payment_archive ENABLE ROW LEVEL SECURITY;
                REVOKE ALL ON privacy_payment_archive FROM PUBLIC;
                CREATE TABLE IF NOT EXISTS payment_orders (
                    id UUID PRIMARY KEY,
                    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    provider TEXT NOT NULL DEFAULT 'paystack',
                    mode TEXT NOT NULL DEFAULT 'test' CHECK (mode IN ('test','live')),
                    reference TEXT NOT NULL UNIQUE,
                    package_id TEXT NOT NULL,
                    amount_kobo BIGINT NOT NULL CHECK (amount_kobo > 0),
                    currency TEXT NOT NULL DEFAULT 'NGN' CHECK (currency = 'NGN'),
                    credits NUMERIC(14,2) NOT NULL CHECK (credits > 0),
                    status TEXT NOT NULL DEFAULT 'initialized'
                        CHECK (status IN ('initialized','pending','success','failed','abandoned')),
                    authorization_url TEXT,
                    access_code TEXT,
                    provider_transaction_id TEXT,
                    paid_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                ALTER TABLE payment_orders ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'test' CHECK (mode IN ('test','live'));
                ALTER TABLE payment_orders ADD COLUMN IF NOT EXISTS policy_version TEXT;
                ALTER TABLE payment_orders ADD COLUMN IF NOT EXISTS policy_accepted_at TIMESTAMPTZ;
                CREATE INDEX IF NOT EXISTS idx_payment_orders_user_created
                    ON payment_orders(user_id, created_at DESC);
                CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_orders_provider_tx
                    ON payment_orders(provider, provider_transaction_id)
                    WHERE provider_transaction_id IS NOT NULL;
            """)

            await conn.execute(credit_confirmations.SCHEMA)


class CheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    package_id: str = Field(min_length=1, max_length=40)
    email: str = Field(min_length=5, max_length=254)
    expected_mode: Literal["test", "live"] | None = None
    checkout_key: uuid.UUID | None = None
    payment_method: Literal["card", "bank", "bank_transfer", "ussd"] | None = None


class VerifyRequest(BaseModel):
    reference: str = Field(min_length=1, max_length=80)


async def _require_database() -> None:
    if not database.database_configured() or database._pool is None:
        raise HTTPException(status_code=503, detail="NENE AI payment storage is not configured.")


async def _paystack_get(reference: str) -> dict[str, Any]:
    _test_mode_only()
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(
                "https://api.paystack.co/transaction/verify/" + reference,
                headers={"Authorization": f"Bearer {paystack_secret()}"},
            )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(status_code=502, detail="Payment provider verification is temporarily unavailable.")
    if not isinstance(payload, dict) or payload.get("status") is not True or not isinstance(payload.get("data"), dict):
        raise HTTPException(status_code=502, detail="Payment provider did not return a valid verification result.")
    return payload["data"]


def validate_verified_transaction(transaction: dict[str, Any]) -> tuple[str, str, int] | None:
    """Validate provider transaction fields before touching wallet state.

    Returns None for a non-success event; returns (reference, transaction_id,
    amount_kobo) for a structurally valid successful NGN transaction.
    """
    reference = str(transaction.get("reference", ""))
    if not REFERENCE_RE.fullmatch(reference):
        raise HTTPException(status_code=400, detail="Invalid payment reference.")
    if transaction.get("status") != "success":
        return None
    if str(transaction.get("currency", "")).upper() != "NGN":
        raise HTTPException(status_code=400, detail="Payment currency does not match the order.")
    tx_id = transaction.get("id")
    if tx_id is None or not str(tx_id).isdigit():
        raise HTTPException(status_code=400, detail="Payment provider transaction ID is invalid.")
    amount = transaction.get("amount")
    if isinstance(amount, bool) or not str(amount).isdigit():
        raise HTTPException(status_code=400, detail="Payment amount is invalid.")
    return reference, str(tx_id), int(amount)


async def _fulfill_verified_transaction(transaction: dict[str, Any]) -> dict[str, Any]:
    validated = validate_verified_transaction(transaction)
    if validated is None:
        return {"ok": True, "credited": False, "status": str(transaction.get("status", "unknown"))}
    reference, tx_id, amount_kobo = validated

    await _require_database()
    async with database._pool.connection() as conn:
        async with conn.transaction():
            order = await (await conn.execute(
                """SELECT id::text,user_id::text,package_id,amount_kobo,currency,credits,status,
                          provider_transaction_id,mode
                   FROM payment_orders WHERE reference=%s FOR UPDATE""",
                (reference,),
            )).fetchone()
            if not order:
                # Deleted accounts must never be recreated or credited by a late
                # webhook. Keep only minimal accounting facts in their archive.
                archived=await (await conn.execute("SELECT mode,amount_kobo,currency,provider_transaction_id FROM privacy_payment_archive WHERE reference=%s FOR UPDATE",(reference,))).fetchone()
                if archived:
                    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",("paystack-transaction:"+tx_id,))
                    used=await (await conn.execute("SELECT reference FROM payment_orders WHERE provider='paystack' AND provider_transaction_id=%s LIMIT 1",(tx_id,))).fetchone()
                    if used:raise HTTPException(status_code=409,detail="Payment transaction already belongs to another order.")
                    other=await (await conn.execute("SELECT reference FROM privacy_payment_archive WHERE provider='paystack' AND provider_transaction_id=%s AND reference<>%s LIMIT 1",(tx_id,reference))).fetchone()
                    if other:raise HTTPException(status_code=409,detail="Payment transaction already belongs to another archived order.")
                    if transaction.get("domain")!=archived["mode"] or amount_kobo!=int(archived["amount_kobo"]) or archived["currency"]!="NGN":
                        raise HTTPException(status_code=400,detail="Payment details do not match the archived order.")
                    if archived.get("provider_transaction_id") and str(archived["provider_transaction_id"])!=tx_id:
                        raise HTTPException(status_code=409,detail="Archived payment transaction conflict.")
                    await conn.execute("UPDATE privacy_payment_archive SET status='success',provider_transaction_id=%s WHERE reference=%s",(tx_id,reference))
                    return {"ok":True,"credited":False,"status":"account_deleted"}
                raise HTTPException(status_code=404, detail="Payment order was not found.")
            if transaction.get("domain") != order["mode"]:
                raise HTTPException(status_code=400, detail="Payment environment does not match the order.")
            if amount_kobo != int(order["amount_kobo"]):
                raise HTTPException(status_code=400, detail="Paid amount does not match the order.")
            if "NGN" != order["currency"]:
                raise HTTPException(status_code=400, detail="Paid currency does not match the order.")
            if order["provider_transaction_id"] is not None and tx_id != str(order["provider_transaction_id"]):
                raise HTTPException(status_code=409, detail="This order is already linked to a different transaction ID.")

            # Serialize claims on the provider transaction ID across different orders.
            # The unique index remains the final database-level invariant.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                ("paystack-transaction:" + tx_id,),
            )
            claimed = await (await conn.execute(
                """SELECT reference FROM payment_orders
                   WHERE provider='paystack' AND provider_transaction_id=%s
                     AND reference<>%s LIMIT 1""",
                (tx_id, reference),
            )).fetchone()
            archived_claim=await (await conn.execute("SELECT reference FROM privacy_payment_archive WHERE provider='paystack' AND provider_transaction_id=%s AND reference<>%s LIMIT 1",(tx_id,reference))).fetchone()
            if archived_claim:raise HTTPException(status_code=409,detail="Payment transaction belongs to a deleted account order.")
            if claimed:
                raise HTTPException(status_code=409, detail="This transaction ID is already linked to another payment.")
            if order["status"] == "success":
                return {"ok": True, "credited": True, "duplicate": True, "reference": reference}

            # The order row lock plus the unique provider transaction ID and
            # wallet ledger operation key prevent duplicate credit delivery.
            user_id = order["user_id"]
            credits = Decimal(order["credits"])
            await conn.execute(
                "INSERT INTO wallets(user_id) VALUES (%s) ON CONFLICT(user_id) DO NOTHING",
                (user_id,),
            )
            wallet = await (await conn.execute(
                "SELECT available_credits FROM wallets WHERE user_id=%s FOR UPDATE",
                (user_id,),
            )).fetchone()
            existing = await (await conn.execute(
                "SELECT id FROM credit_ledger WHERE user_id=%s AND operation_key=%s",
                (user_id, "payment:" + reference),
            )).fetchone()
            if existing:
                # Repair an interrupted/legacy order state without granting twice.
                await conn.execute(
                    """UPDATE payment_orders SET status='success',provider_transaction_id=%s,
                       paid_at=COALESCE(paid_at,NOW()),updated_at=NOW() WHERE id=%s""",
                    (str(tx_id), order["id"]),
                )
                return {"ok": True, "credited": True, "duplicate": True, "reference": reference}
            new_balance = Decimal(wallet["available_credits"]) + credits
            await conn.execute(
                """UPDATE wallets SET available_credits=%s,
                   lifetime_purchased=lifetime_purchased+%s,updated_at=NOW() WHERE user_id=%s""",
                (new_balance, credits, user_id),
            )
            await conn.execute(
                """INSERT INTO credit_ledger
                   (id,user_id,generation_id,entry_type,amount,balance_after,metadata,operation_key)
                   VALUES (%s,%s,NULL,'purchase',%s,%s,%s::jsonb,%s)""",
                (str(uuid.uuid4()), user_id, credits, new_balance,
                 json.dumps({"provider": "paystack", "reference": reference,
                             "transaction_id": str(tx_id), "package_id": order["package_id"]}),
                 "payment:" + reference),
            )
            await conn.execute(
                """UPDATE payment_orders SET status='success',provider_transaction_id=%s,
                   paid_at=NOW(),updated_at=NOW() WHERE id=%s""",
                (str(tx_id), order["id"]),
            )
            await credit_confirmations.enqueue(conn, order, transaction, reference)
            return {"ok": True, "credited": True, "duplicate": False,
                    "reference": reference, "credits_added": str(credits),
                    "available_credits": str(new_balance)}


@router.get("/policy")
async def billing_policy():
    return {"version": POLICY_VERSION, "refund_policy": REFUND_POLICY,
            "free_generation": False, "failed_generation_credit_restoration": True}


@router.get("/packages")
async def list_credit_packages():
    return {"ok": True, "currency": "NGN", "mode": payment_mode(),
            "policy_version": POLICY_VERSION, "refund_policy": REFUND_POLICY,
            "packages": [{"id": key, "name": value["label"],
                          "amount_kobo": value["amount_kobo"],
                          "amount_ngn": value["amount_kobo"] // 100,
                          "credits": str(value["credits"])}
                         for key, value in PACKAGES.items()],
            "live_payments_enabled": live_checkout_enabled()}


def is_play_payment_surface(user_agent: str, referer: str) -> bool:
    """Block new sales in recognized Play app clients; never block reconciliation."""
    return bool(re.match(r"^android-app://com\.neneai\.app(?:\.internal)?(?:/|$)", referer, re.I)
                or (re.search(r"android", user_agent, re.I)
                    and re.search(r";\s*wv\)|\bneneaiandroid\b", user_agent, re.I)))


async def checkout_identity(request: Request, user_id: str = Depends(get_authenticated_user_id)):
    if is_play_payment_surface(request.headers.get("user-agent", ""), request.headers.get("referer", "")):
        raise HTTPException(status_code=403, detail="New purchases are not available in this app.")
    if hosted():
        await enforce_payment_rate_limit(request, user_id=user_id, bucket="payment-checkout", limit=12, window_seconds=60, network_limit=120)
    return user_id


async def verify_identity(request: Request, user_id: str = Depends(get_authenticated_user_id)):
    if hosted():
        await enforce_payment_rate_limit(request, user_id=user_id, bucket="payment-verify", limit=60, window_seconds=60, network_limit=300)
    return user_id


@router.post("/checkout")
async def create_checkout(req: CheckoutRequest, user_id: str = Depends(checkout_identity)):
    await _require_database()
    if req.expected_mode is not None and req.expected_mode != payment_mode():
        raise HTTPException(status_code=409, detail="Payment mode changed. Refresh before starting checkout.")
    _test_mode_only()
    if payment_mode() == "live" and not live_checkout_enabled():
        raise HTTPException(status_code=503, detail="New credit purchases are closed while video generation is prepared. No payment has been started.")
    if not is_valid_checkout_email(req.email):
        raise HTTPException(status_code=400, detail="Enter a valid email address for the payment receipt.")
    package = PACKAGES.get(req.package_id)
    if not package:
        raise HTTPException(status_code=400, detail="Choose a valid NENE AI credit package.")
    reference = "nene_" + (hashlib.sha256(f"{user_id}:{req.checkout_key}".encode()).hexdigest()[:32]
                              if req.checkout_key else uuid.uuid4().hex)
    async with database._pool.connection() as conn:
        async with conn.transaction():
            agreement = await require_account_agreement(conn,user_id)
            cursor = await conn.execute(
                """INSERT INTO payment_orders
                   (id,user_id,provider,mode,reference,package_id,amount_kobo,currency,credits,status,policy_version,policy_accepted_at)
                   VALUES (%s,%s,'paystack',%s,%s,%s,%s,'NGN',%s,'initialized',%s,%s)"""
                + (' ON CONFLICT(reference) DO NOTHING RETURNING id' if req.checkout_key else ''),
                (str(uuid.uuid4()), user_id, payment_mode(), reference, req.package_id,
                 package["amount_kobo"], package["credits"],agreement["refund_policy_version"],agreement["accepted_at"]),
            )
            if req.checkout_key and not await cursor.fetchone():
                previous = await (await conn.execute(
                    """SELECT package_id,amount_kobo,mode,status,authorization_url
                       FROM payment_orders WHERE reference=%s AND user_id=%s""",
                    (reference,user_id),
                )).fetchone()
                if (not previous or previous["mode"] != payment_mode()
                        or previous["package_id"] != req.package_id
                        or int(previous["amount_kobo"]) != package["amount_kobo"]):
                    raise HTTPException(status_code=409,detail="This checkout request belongs to a different order.")
                if previous["status"] == "initialized" and not previous["authorization_url"]:
                    expired = await (await conn.execute(
                        """UPDATE payment_orders SET status='failed',updated_at=NOW()
                           WHERE reference=%s AND user_id=%s AND status='initialized'
                           AND authorization_url IS NULL AND created_at < NOW()-INTERVAL '2 minutes'
                           RETURNING status""",(reference,user_id),
                    )).fetchone()
                    if expired:
                        previous["status"] = "failed"
                return {"ok": True, "reference": reference, "mode": payment_mode(),
                        "status": previous["status"],
                        "authorization_url": previous["authorization_url"] if previous["status"] == "pending"
                            and is_valid_checkout_url(previous["authorization_url"]) else None}
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post(
                "https://api.paystack.co/transaction/initialize",
                headers={"Authorization": f"Bearer {paystack_secret()}",
                         "Content-Type": "application/json"},
                json={"email": req.email.strip(), "amount": package["amount_kobo"],
                      "currency": "NGN", "reference": reference,
                      "callback_url": "https://neneai.app/credits.html",
                      **({"channels": [req.payment_method]} if req.payment_method else {}),
                      "metadata": {"nene_user_id": user_id, "package_id": req.package_id}},
            )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        async with database._pool.connection() as conn:
            await conn.execute(
                "UPDATE payment_orders SET status='failed',updated_at=NOW() WHERE reference=%s AND status='initialized'",
                (reference,),
            )
        raise HTTPException(status_code=502, detail="Could not initialize checkout; no credits were added.")
    data = payload.get("data") if isinstance(payload, dict) and payload.get("status") is True else None
    if (not isinstance(data, dict) or not is_valid_checkout_url(data.get("authorization_url"))
            or data.get("reference", reference) != reference):
        raise HTTPException(status_code=502, detail="Payment provider returned an invalid checkout response.")
    async with database._pool.connection() as conn:
        cursor = await conn.execute(
            """UPDATE payment_orders SET status='pending',authorization_url=%s,access_code=%s,updated_at=NOW()
               WHERE reference=%s AND status='initialized' RETURNING id""",
            (data["authorization_url"], data.get("access_code"), reference),
        )
        if req.checkout_key and not await cursor.fetchone():
            raise HTTPException(status_code=409,detail="Checkout preparation was interrupted. Check the existing payment before starting again.")
    return {"ok": True, "reference": reference, "authorization_url": data["authorization_url"],
            "mode": payment_mode(), "message": "Credits are added only after verified payment success."}


@router.post("/verify")
async def verify_checkout(req: VerifyRequest, user_id: str = Depends(verify_identity)):
    if not REFERENCE_RE.fullmatch(req.reference):
        raise HTTPException(status_code=400, detail="Invalid payment reference.")
    await _require_database()
    row = await database.fetch_one(
        "SELECT reference,mode,status,amount_kobo,currency FROM payment_orders WHERE reference=%s AND user_id=%s",
        (req.reference, user_id),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Payment order was not found for this account.")
    return await reconcile_order(row)


async def reconcile_order(order: dict[str, Any]) -> dict[str, Any]:
    """Read-only provider lookup; only the existing atomic fulfilment can add credits."""
    reference = order["reference"]
    transaction = await _paystack_get(reference)
    if transaction.get("reference") != reference:
        raise HTTPException(status_code=502, detail="Payment provider returned a different payment reference.")
    if transaction.get("status") == "success":
        return await _fulfill_verified_transaction(transaction)
    # Failure signals are never allowed to override a settled order or affect
    # the wallet. Match provider mode, amount and currency before persisting.
    state = transaction.get("status")
    if state in ("failed", "abandoned"):
        if (transaction.get("domain") != order["mode"]
                or str(transaction.get("amount")) != str(order["amount_kobo"])
                or str(transaction.get("currency", "")).upper() != order["currency"]):
            raise HTTPException(status_code=502, detail="Payment details could not be matched to the order.")
        async with database._pool.connection() as conn:
            await conn.execute(
                """UPDATE payment_orders SET status=%s,updated_at=NOW()
                   WHERE reference=%s AND mode=%s AND status<>'success'""",
                (state, reference, order["mode"]),
            )
    return {"ok": True, "credited": False, "reference": reference, "status": str(state or "unknown")}


@router.get("/receipt/{reference}")
async def payment_receipt(reference: str, user_id: str = Depends(verify_identity)):
    if not REFERENCE_RE.fullmatch(reference):
        raise HTTPException(status_code=400,detail="Invalid payment reference.")
    await _require_database()
    row=await database.fetch_one(
        """SELECT p.reference,p.package_id,p.amount_kobo,p.credits,l.amount
           FROM payment_orders p JOIN credit_ledger l
             ON l.user_id=p.user_id AND l.operation_key=('payment:'||p.reference)
           WHERE p.reference=%s AND p.user_id=%s AND p.mode=%s AND p.status='success'
             AND l.entry_type='purchase' AND l.amount=p.credits
             AND l.metadata->>'provider'='paystack' AND l.metadata->>'reference'=p.reference""",
        (reference,user_id,payment_mode()),
    )
    if not row:
        raise HTTPException(status_code=404,detail="Verified credit receipt is not available.")
    return {"reference": row["reference"],"package_id": row["package_id"],
            "amount_kobo": row["amount_kobo"],"credits": str(row["credits"])}


@router.get("/recent")
async def recent_payments(user_id: str = Depends(verify_identity)):
    """Restore the owner's recent order references even if browser storage is lost."""
    await _require_database()
    rows = await database.fetch_all(
        """SELECT reference,package_id,status,authorization_url,created_at,amount_kobo,credits
           FROM payment_orders WHERE user_id=%s AND mode=%s
           AND created_at >= NOW()-INTERVAL '30 days' ORDER BY created_at DESC LIMIT 20""",
        (user_id,payment_mode()),
    )
    return {"ok": True, "orders":[
        {"reference":row["reference"],"package_id":row["package_id"],"status":row["status"],
         "created_at":row["created_at"],"amount_kobo":row["amount_kobo"],"credits":str(row["credits"]),
         "authorization_url":row["authorization_url"] if row["status"] == "pending"
                              and is_valid_checkout_url(row["authorization_url"]) else None}
        for row in rows]}


async def claim_reconciliation_batch() -> list[dict[str, Any]]:
    # Shared claim timestamp prevents multiple instances checking the same
    # order at once. No provider call occurs while a database lock is held.
    async with database._pool.connection() as conn:
        async with conn.transaction():
            cursor = await conn.execute(
                """UPDATE payment_orders AS p SET updated_at=NOW()
                   WHERE p.id IN (
                     SELECT id FROM payment_orders WHERE mode=%s AND provider='paystack'
                      AND ((status IN ('pending','initialized') AND updated_at <
                            NOW()-CASE WHEN created_at > NOW()-INTERVAL '1 day'
                                   THEN INTERVAL '2 minutes' ELSE INTERVAL '1 day' END)
                        OR (status IN ('failed','abandoned') AND authorization_url IS NOT NULL
                            AND created_at > NOW()-INTERVAL '7 days'
                            AND updated_at < NOW()-INTERVAL '6 hours'))
                      ORDER BY updated_at ASC LIMIT 5 FOR UPDATE SKIP LOCKED
                   ) RETURNING reference,mode,status,amount_kobo,currency""",(payment_mode(),))
            return await cursor.fetchall()


async def reconcile_pending_payments():
    """Recover missed webhooks or browser interruptions without initiating charges."""
    while True:
        try:
            _test_mode_only()
            if payment_mode() == "live":
                for order in await claim_reconciliation_batch():
                    try:
                        await reconcile_order(order)
                    except Exception as exc:
                        logger.warning("Payment reconciliation deferred (%s)",type(exc).__name__)
        except HTTPException:
            pass
        except Exception as exc:
            logger.warning("Payment reconciliation batch deferred (%s)",type(exc).__name__)
        await asyncio.sleep(45)


@router.post("/webhook")
async def paystack_webhook(request: Request, x_paystack_signature: str = Header(default="")):
    # Apply the same mode/key/launch gate to inbound payment events as checkout
    # and verification. A webhook must never bypass the live-payment release lock.
    _test_mode_only()
    secret = paystack_secret()
    if not secret:
        raise HTTPException(status_code=503, detail="Payment webhook is not configured.")
    raw = await request.body()
    if not is_valid_webhook_signature(secret, raw, x_paystack_signature):
        raise HTTPException(status_code=401, detail="Invalid payment webhook signature.")
    try:
        event = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Invalid payment webhook payload.")
    if not isinstance(event, dict):
        raise HTTPException(status_code=400, detail="Invalid payment webhook payload.")
    if event.get("event") != "charge.success":
        return {"ok": True, "ignored": True}
    data = event.get("data")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Invalid payment event.")
    return await _fulfill_verified_transaction(data)
