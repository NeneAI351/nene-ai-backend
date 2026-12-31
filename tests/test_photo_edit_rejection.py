"""Photo editor rejection diagnostics; fake provider only, no network or spending."""
import logging

import httpx
import pytest

from photo_design_provider import PhotoEditError, edit_photo

SOURCE = b"\xff\xd8\xff" + b"fake-example"
OUTPUT = b"RIFF\x00\x00\x00\x00WEBPfake-output"

@pytest.fixture
def configure(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-secret")
    monkeypatch.setenv("NENE_PHOTO_EDIT_MODEL", "synthetic-model")


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code,category", [
    (400, "moderation_blocked", "safety"),
    (400, "content_policy_violation", "safety"),
    (400, "invalid_image_format", "image"),
    (400, "unknown_code", "rejected"),
    (400, None, "rejected"),
    (429, "rate_limit_exceeded", "temporary"),
    (503, None, "temporary"),
    (401, None, "unknown"),
])
async def test_rejection_classification(configure, caplog, status, code, category):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={"error": {"code": code, "message": "private prompt synthetic-secret"}},
                              headers={"x-request-id": "req_1234567890"})
    with caplog.at_level(logging.WARNING):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(PhotoEditError) as err:
                await edit_photo(client, SOURCE, "private prompt")
    assert err.value.category == category
    assert len(calls) == 1
    assert "req_1234567890" in caplog.text
    assert "private prompt" not in caplog.text
    assert "synthetic-secret" not in caplog.text
    assert "private prompt" not in str(err.value)


@pytest.mark.asyncio
async def test_unknown_untrusted_error(configure, caplog):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(400, json={"error": {"code": ["private prompt"]}},
                                       headers={"x-request-id": "arbitrary-private-data"})
    )) as client:
        with pytest.raises(PhotoEditError) as err:
            await edit_photo(client, SOURCE, "private prompt")
    assert err.value.category == "rejected"
    assert "private prompt" not in caplog.text
    assert "arbitrary-private-data" not in caplog.text


@pytest.mark.asyncio
async def test_success_returns_original_provider_bytes(configure):
    import base64
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(OUTPUT).decode()}]})
    )) as client:
        assert await edit_photo(client, SOURCE, "Make the red object blue.") == OUTPUT


@pytest.mark.asyncio
async def test_timeout_does_not_reissue_request(configure):
    calls = []
    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("synthetic-secret", request=request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(PhotoEditError) as err:
            await edit_photo(client, SOURCE, "private prompt")
    assert err.value.category == "temporary"
    assert len(calls) == 1
