from fastapi import HTTPException
import pytest

import payments


def test_packages_are_fixed_server_side_values():
    assert payments.PACKAGES["starter"]["amount_kobo"] == 500000
    assert str(payments.PACKAGES["starter"]["credits"]) == "400"
    assert payments.PACKAGES["creator"]["amount_kobo"] == 1500000
    assert str(payments.PACKAGES["creator"]["credits"]) == "1300"
    assert payments.PACKAGES["studio"]["amount_kobo"] == 5000000
    assert str(payments.PACKAGES["studio"]["credits"]) == "4500"


def test_payment_reference_format_is_unambiguous():
    assert payments.REFERENCE_RE.fullmatch("nene_" + "a" * 32)
    assert not payments.REFERENCE_RE.fullmatch("nene_" + "A" * 32)
    assert not payments.REFERENCE_RE.fullmatch("other_" + "a" * 32)
    assert not payments.REFERENCE_RE.fullmatch("nene_" + "a" * 31)


def test_test_mode_rejects_missing_or_live_secret(monkeypatch):
    monkeypatch.setenv("PAYSTACK_MODE", "test")
    monkeypatch.delenv("PAYSTACK_SECRET_KEY", raising=False)
    with pytest.raises(HTTPException) as exc:
        payments._test_mode_only()
    assert exc.value.status_code == 503

    monkeypatch.setenv("PAYSTACK_SECRET_KEY", "sk_live_not-for-test")
    with pytest.raises(HTTPException) as exc:
        payments._test_mode_only()
    assert exc.value.status_code == 503


def test_test_mode_accepts_only_test_secret_shape(monkeypatch):
    monkeypatch.setenv("PAYSTACK_MODE", "test")
    monkeypatch.setenv("PAYSTACK_SECRET_KEY", "sk_test_example_only")
    payments._test_mode_only()


def test_live_mode_has_an_explicit_launch_lock(monkeypatch):
    monkeypatch.setenv("PAYSTACK_MODE", "live")
    monkeypatch.setenv("PAYSTACK_SECRET_KEY", "sk_live_example_only")
    monkeypatch.delenv("PAYSTACK_LIVE_PAYMENTS_APPROVED", raising=False)
    with pytest.raises(HTTPException) as exc:
        payments._test_mode_only()
    assert exc.value.status_code == 503

    monkeypatch.setenv("PAYSTACK_LIVE_PAYMENTS_APPROVED", "true")
    payments._test_mode_only()


def test_package_values_match_pricing_economics():
    import pricing
    for package_id, package in payments.PACKAGES.items():
        economics = pricing.CREDIT_PACKAGES[package_id]
        assert package["amount_kobo"] == economics["price_ngn"] * 100
        assert str(package["credits"]) == str(economics["credits"])


def test_checkout_email_validation_accepts_normal_addresses_and_trims_spaces():
    assert payments.is_valid_checkout_email("customer@example.com")
    assert payments.is_valid_checkout_email("  customer.name+video@example.co.ng  ")


def test_checkout_email_validation_rejects_whitespace_and_malformed_addresses():
    for email in ("", "not-an-email", "customer @example.com", "customer@example", "@example.com", "customer@@example.com"):
        assert not payments.is_valid_checkout_email(email), email


def test_webhook_signature_accepts_exact_raw_body_signature():
    import hashlib
    import hmac

    secret = "sk_test_unit_test_secret"
    raw_body = b'{"event":"charge.success","data":{"reference":"nene_abc"}}'
    signature = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()
    assert payments.is_valid_webhook_signature(secret, raw_body, signature)


def test_webhook_signature_rejects_wrong_secret_body_or_missing_signature():
    import hashlib
    import hmac

    secret = "sk_test_unit_test_secret"
    raw_body = b'{"event":"charge.success","data":{"reference":"nene_abc"}}'
    signature = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()
    assert not payments.is_valid_webhook_signature("different-secret", raw_body, signature)
    assert not payments.is_valid_webhook_signature(secret, raw_body + b" ", signature)
    assert not payments.is_valid_webhook_signature(secret, raw_body, "")
    assert not payments.is_valid_webhook_signature("", raw_body, signature)


def _valid_transaction(**overrides):
    transaction = {
        "reference": "nene_" + "a" * 32,
        "status": "success",
        "currency": "NGN",
        "id": 123456789,
        "amount": 500000,
    }
    transaction.update(overrides)
    return transaction


def test_verified_payment_validator_returns_normalized_success_transaction():
    assert payments.validate_verified_transaction(_valid_transaction()) == (
        "nene_" + "a" * 32, "123456789", 500000
    )


def test_verified_payment_validator_ignores_non_success_without_crediting():
    assert payments.validate_verified_transaction(_valid_transaction(status="pending")) is None
    assert payments.validate_verified_transaction(_valid_transaction(status="failed")) is None


@pytest.mark.parametrize("overrides, message", [
    ({"reference": "invalid"}, "reference"),
    ({"currency": "USD"}, "currency"),
    ({"id": "tx-not-numeric"}, "transaction ID"),
    ({"id": None}, "transaction ID"),
    ({"amount": -1}, "amount"),
    ({"amount": "500000.5"}, "amount"),
    ({"amount": True}, "amount"),
])
def test_verified_payment_validator_rejects_malformed_success_transactions(overrides, message):
    with pytest.raises(HTTPException) as exc:
        payments.validate_verified_transaction(_valid_transaction(**overrides))
    assert exc.value.status_code == 400
    assert message.lower() in str(exc.value.detail).lower()


@pytest.mark.asyncio
async def test_webhook_obeys_live_payment_launch_gate(monkeypatch):
    class FakeRequest:
        async def body(self):
            return b'{}'

    def locked_gate():
        raise HTTPException(status_code=503, detail="Live payments are locked.")

    monkeypatch.setattr(payments, "_test_mode_only", locked_gate)
    with pytest.raises(HTTPException) as exc:
        await payments.paystack_webhook(FakeRequest(), "")
    assert exc.value.status_code == 503
    assert "locked" in str(exc.value.detail).lower()


@pytest.mark.parametrize("url", [
    "https://checkout.paystack.com/token", "https://checkout.paystack.com:443/token",
])
def test_checkout_url_accepts_paystack_https_only(url):
    assert payments.is_valid_checkout_url(url)


@pytest.mark.parametrize("url", [
    None, {}, "https://evil.test/token", "https://checkout.paystack.com.evil.test/token",
    "http://checkout.paystack.com/token", "https://checkout.paystack.com/",
    "https://buyer:secret@checkout.paystack.com/token", "https://checkout.paystack.com:80/token",
    "https://checkout.paystack.com:invalid/token", "https://checkout.paystack.com/token\n",
])
def test_checkout_url_rejects_untrusted_or_malformed_links(url):
    assert not payments.is_valid_checkout_url(url)


@pytest.mark.asyncio
async def test_verification_rejects_provider_reference_mismatch_before_fulfillment(monkeypatch):
    from unittest.mock import AsyncMock
    requested = "nene_" + "a" * 32
    monkeypatch.setattr(payments, "_require_database", AsyncMock())
    monkeypatch.setattr(payments.database, "fetch_one", AsyncMock(return_value={"reference": requested}))
    monkeypatch.setattr(payments, "_paystack_get", AsyncMock(return_value=_valid_transaction(reference="nene_" + "b" * 32)))
    fulfill = AsyncMock()
    monkeypatch.setattr(payments, "_fulfill_verified_transaction", fulfill)
    with pytest.raises(HTTPException) as exc:
        await payments.verify_checkout(payments.VerifyRequest(reference=requested), "owner")
    assert exc.value.status_code == 502
    fulfill.assert_not_awaited()


@pytest.mark.asyncio
async def test_test_checkout_refuses_server_switch_to_live_before_any_provider_request(monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(payments, '_require_database', AsyncMock())
    monkeypatch.setenv('PAYSTACK_MODE', 'live')
    provider = AsyncMock()
    monkeypatch.setattr(payments.httpx, 'AsyncClient', provider)
    with pytest.raises(HTTPException) as error:
        await payments.create_checkout(payments.CheckoutRequest(package_id='starter', email='buyer@example.test', expected_mode='test'), 'owner')
    assert error.value.status_code == 409
    provider.assert_not_called()

@pytest.mark.parametrize("method", ["card", "bank", "bank_transfer", "ussd"])
def test_checkout_payment_method_is_allowlisted(method):
    req = payments.CheckoutRequest(package_id="starter", email="customer@example.test", payment_method=method)
    assert req.payment_method == method

def test_checkout_refuses_unknown_client_payment_method():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        payments.CheckoutRequest(package_id="starter", email="customer@example.test", payment_method="arbitrary")

def test_play_webview_payment_surface_detection():
    assert payments.is_play_payment_surface("Mozilla/5.0 (Linux; Android 16; Phone; wv) AppleWebKit/537.36 Version/4.0 Chrome/140 Mobile Safari/537.36", "")
    assert payments.is_play_payment_surface("Mozilla/5.0 Android Chrome", "android-app://com.neneai.app/")
    assert not payments.is_play_payment_surface("Mozilla/5.0 (Linux; Android 16; Pixel 9) AppleWebKit/537.36 Chrome/140 Mobile Safari/537.36", "https://neneai.app/")
    assert not payments.is_play_payment_surface("Mozilla/5.0 Chrome/140", "")

@pytest.mark.asyncio
async def test_native_checkout_identity_stops_before_any_rate_limit_or_order(monkeypatch):
    from starlette.requests import Request
    def unexpected(*args, **kwargs):
        raise AssertionError("Must not reach rate limiter")
    monkeypatch.setattr(payments, "enforce_payment_rate_limit", unexpected)
    req = Request({"type": "http", "headers": [(b"user-agent", b"Android; wv)")]})
    with pytest.raises(HTTPException) as exc:
        await payments.checkout_identity(req, "owner")
    assert exc.value.status_code == 403

@pytest.mark.asyncio
@pytest.mark.parametrize("method", [None,"card","bank","bank_transfer","ussd"])
@pytest.mark.parametrize("package_id,amount_kobo", [("starter",500000),("pro",3500000),("business",10000000),("business_plus",20000000),("enterprise",50000000)])
async def test_initialize_preserves_trusted_price_and_verifies_selected_channel(monkeypatch,method,package_id,amount_kobo):
    from unittest.mock import AsyncMock, MagicMock
    from datetime import datetime, timezone
    monkeypatch.setenv("PAYSTACK_MODE","test")
    monkeypatch.setenv("PAYSTACK_SECRET_KEY","sk_test_fixture_only")
    monkeypatch.setattr(payments,"_require_database",AsyncMock())
    monkeypatch.setattr(payments,"require_account_agreement",AsyncMock(return_value={"refund_policy_version":"fixture","accepted_at":datetime.now(timezone.utc)}))
    conn=MagicMock()
    conn.execute=AsyncMock()
    pool=MagicMock()
    pool.connection.return_value.__aenter__.return_value=conn
    monkeypatch.setattr(payments.database,"_pool",pool)
    client=MagicMock()
    response=MagicMock()
    response.json.return_value={"status":True,"data":{"authorization_url":"https://checkout.paystack.com/fixture","access_code":"fixture"}}
    client.post=AsyncMock(return_value=response)
    factory=MagicMock()
    factory.return_value.__aenter__.return_value=client
    monkeypatch.setattr(payments.httpx,"AsyncClient",factory)
    result=await payments.create_checkout(payments.CheckoutRequest(package_id=package_id,email="owner@example.test",payment_method=method),"owner")
    data=client.post.call_args.kwargs["json"]
    assert data["amount"]==amount_kobo and data["currency"]=="NGN"
    assert data["reference"]==result["reference"]
    assert data.get("channels") == ([method] if method else None)
    assert result["mode"]=="test"

def test_seven_approved_packages_are_exact_and_generation_pricing_floor_unchanged():
    import pricing
    expected = [
        ("starter", 5000, 400), ("creator", 15000, 1300), ("pro", 35000, 3100),
        ("studio", 50000, 4500), ("business", 100000, 9000),
        ("business_plus", 200000, 18000), ("enterprise", 500000, 45000),
    ]
    assert [(k,v["amount_kobo"]//100,int(v["credits"])) for k,v in payments.PACKAGES.items()] == expected
    assert [(k,v["price_ngn"],v["credits"]) for k,v in pricing.CREDIT_PACKAGES.items()] == expected
    assert pricing.CREDIT_VALUE_NGN == 50000/4500

@pytest.mark.asyncio
async def test_checkout_public_catalog_lists_all_seven_packages_without_changing_existing_prices():
    result = await payments.list_credit_packages()
    assert result["currency"] == "NGN"
    assert [(item["id"],item["amount_ngn"],int(item["credits"])) for item in result["packages"]] == [
        ("starter",5000,400), ("creator",15000,1300), ("pro",35000,3100),
        ("studio",50000,4500), ("business",100000,9000),
        ("business_plus",200000,18000), ("enterprise",500000,45000),
    ]
