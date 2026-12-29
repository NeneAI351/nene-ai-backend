import pytest
from fastapi import HTTPException
from starlette.requests import Request

import rate_limits


def make_request(host="203.0.113.10"):
    return Request({
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/api/generate",
        "raw_path": b"/api/generate",
        "query_string": b"",
        "headers": [],
        "client": (host, 12345),
        "server": ("testserver", 443),
    })


@pytest.mark.asyncio
async def test_production_fails_closed_without_shared_rate_limit_service(monkeypatch):
    monkeypatch.setenv("NENE_ENV", "production")
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("RATE_LIMIT_HMAC_SECRET", "test-only-secret-that-is-at-least-32-bytes-long")

    with pytest.raises(HTTPException) as error:
        await rate_limits.enforce_rate_limit(
            make_request(), bucket="generate", limit=5, window_seconds=60
        )

    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_production_requires_hmac_secret(monkeypatch):
    monkeypatch.setenv("NENE_ENV", "production")
    monkeypatch.setenv("REDIS_URL", "rediss://localhost:6379/0")
    monkeypatch.delenv("RATE_LIMIT_HMAC_SECRET", raising=False)

    with pytest.raises(HTTPException) as error:
        await rate_limits.enforce_rate_limit(
            make_request(), bucket="generate", limit=5, window_seconds=60
        )

    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_distributed_limit_returns_429_after_threshold(monkeypatch):
    monkeypatch.setenv("NENE_ENV", "production")
    monkeypatch.setenv("REDIS_URL", "rediss://localhost:6379/0")
    monkeypatch.setenv("RATE_LIMIT_HMAC_SECRET", "test-only-secret-that-is-at-least-32-bytes-long")

    class FakeRedis:
        def __init__(self):
            self.count = 0

        async def eval(self, script, numkeys, key, window):
            self.count += 1
            return [self.count, 42]

    fake = FakeRedis()
    monkeypatch.setattr(rate_limits, "_redis_client", lambda url: fake)

    request = make_request()
    for _ in range(5):
        await rate_limits.enforce_rate_limit(
            request, bucket="generate", limit=5, window_seconds=60
        )

    with pytest.raises(HTTPException) as error:
        await rate_limits.enforce_rate_limit(
            request, bucket="generate", limit=5, window_seconds=60
        )

    assert error.value.status_code == 429
    assert error.value.headers["Retry-After"] == "42"


@pytest.mark.asyncio
async def test_client_ip_is_hmac_fingerprinted(monkeypatch):
    monkeypatch.setenv("NENE_ENV", "production")
    monkeypatch.setenv("RATE_LIMIT_HMAC_SECRET", "test-only-secret-that-is-at-least-32-bytes-long")
    monkeypatch.setenv("REDIS_URL", "rediss://localhost:6379/0")

    class FakeRedis:
        async def eval(self, script, numkeys, key, window):
            assert "203.0.113.10" not in key
            assert key.startswith("nene:rl:v1:generate:")
            return [1, 60]

    monkeypatch.setattr(rate_limits, "_redis_client", lambda url: FakeRedis())
    await rate_limits.enforce_rate_limit(
        make_request(), bucket="generate", limit=5, window_seconds=60
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,expected", [([1, 60], 200), ([6, 42], 429), (None, 503)])
async def test_playback_check_after_connection_loss(monkeypatch, outcome, expected):
    from redis.exceptions import ConnectionError

    monkeypatch.setenv("NENE_ENV", "production")
    monkeypatch.setenv("REDIS_URL", "rediss://localhost:6379/0")
    monkeypatch.setenv("RATE_LIMIT_HMAC_SECRET", "test-only-secret-that-is-at-least-32-bytes-long")
    attempts = []

    class InterruptedRedis:
        async def eval(self, *args):
            attempts.append(args)
            if len(attempts) == 1 or outcome is None:
                raise ConnectionError("Connection closed by server")
            return outcome

    monkeypatch.setattr(rate_limits, "_redis_client", lambda url: InterruptedRedis())
    try:
        await rate_limits.enforce_rate_limit(
            make_request(), bucket="generation-media-url", limit=5, window_seconds=60
        )
        status = 200
    except HTTPException as error:
        status = error.status_code
    assert status == expected
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]


@pytest.mark.asyncio
async def test_director_account_window_is_shared_across_devices_not_other_accounts(monkeypatch):
    import uuid
    monkeypatch.setenv("NENE_ENV", "production")
    monkeypatch.setenv("REDIS_URL", "rediss://localhost:6379/0")
    monkeypatch.setenv("RATE_LIMIT_HMAC_SECRET", "test-only-secret-that-is-at-least-32-bytes-long")
    owner, other = str(uuid.uuid4()), str(uuid.uuid4())

    class FakeRedis:
        counts = {}
        async def eval(self, script, numkeys, key, window):
            assert window == "30"
            assert owner not in key and other not in key
            assert key.startswith("nene:rl:v1:director-create-account:")
            self.counts[key] = self.counts.get(key, 0) + 1
            return [self.counts[key], 17]

    fake = FakeRedis()
    monkeypatch.setattr(rate_limits, "_redis_client", lambda url: fake)
    async def request(uid, host="203.0.113.10"):
        await rate_limits.enforce_rate_limit(make_request(host),
            bucket="director-create-account", limit=10, window_seconds=30,
            authenticated_user_id=uid)

    for _ in range(10):
        await request(owner)
    with pytest.raises(HTTPException) as error:
        await request(owner, "203.0.113.20")
    assert error.value.status_code == 429
    assert error.value.headers["Retry-After"] == "17"
    await request(other)  # Same connection, distinct authenticated account.
    assert len(fake.counts) == 2
    fake.counts.clear()  # Simulate Redis expiry.
    await request(owner)


@pytest.mark.asyncio
async def test_unverified_account_scope_fails_closed(monkeypatch):
    monkeypatch.setenv("NENE_ENV", "production")
    monkeypatch.setenv("REDIS_URL", "rediss://localhost:6379/0")
    monkeypatch.setenv("RATE_LIMIT_HMAC_SECRET", "test-only-secret-that-is-at-least-32-bytes-long")
    with pytest.raises(HTTPException) as error:
        await rate_limits.enforce_rate_limit(make_request(), bucket="director-create-account",
            limit=10, window_seconds=30, authenticated_user_id="not-a-verified-uuid")
    assert error.value.status_code == 401
