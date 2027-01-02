from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

import app


@pytest.mark.asyncio
async def test_media_url_is_signed_only_after_owner_scoped_success_lookup(monkeypatch):
    generation_id = "00000000-0000-4000-8000-000000000001"
    owner_id = "00000000-0000-4000-8000-000000000002"
    key = f"generations/{generation_id}/video.mp4"
    monkeypatch.setattr(app, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr(app, "get_authenticated_user_id", AsyncMock(return_value=owner_id))
    monkeypatch.setattr(app, "database_configured", lambda: True)
    monkeypatch.setattr(app.database, "fetch_one", AsyncMock(return_value={"result": {"object_key": key}}))
    monkeypatch.setattr("media_storage.create_signed_download_url", lambda object_key, ttl: "https://storage.example.test/signed")
    response = await app.get_generation_media_url(generation_id, SimpleNamespace())
    assert response == {
        "ok": True,
        "generation_id": generation_id,
        "url": "https://storage.example.test/signed",
        "expires_in": 300,
        "content_type": "video/mp4",
    }
    app.database.fetch_one.assert_awaited_once()
    sql = app.database.fetch_one.await_args.args[0]
    assert "user_id=%s" in sql
    assert "status='succeeded'" in sql


@pytest.mark.asyncio
async def test_media_url_does_not_disclose_missing_or_nonowned_generation(monkeypatch):
    generation_id = "00000000-0000-4000-8000-000000000001"
    owner_id = "00000000-0000-4000-8000-000000000002"
    monkeypatch.setattr(app, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr(app, "get_authenticated_user_id", AsyncMock(return_value=owner_id))
    monkeypatch.setattr(app, "database_configured", lambda: True)
    monkeypatch.setattr(app.database, "fetch_one", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as error:
        await app.get_generation_media_url(generation_id, SimpleNamespace())
    assert error.value.status_code == 404
    assert error.value.detail == "Completed media not found."


@pytest.mark.asyncio
async def test_media_url_does_not_sign_rows_without_private_object_key(monkeypatch):
    generation_id = "00000000-0000-4000-8000-000000000001"
    owner_id = "00000000-0000-4000-8000-000000000002"
    monkeypatch.setattr(app, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr(app, "get_authenticated_user_id", AsyncMock(return_value=owner_id))
    monkeypatch.setattr(app, "database_configured", lambda: True)
    monkeypatch.setattr(app.database, "fetch_one", AsyncMock(return_value={"result": {"provider_media_url": "https://provider.example/video.mp4"}}))
    with pytest.raises(HTTPException) as error:
        await app.get_generation_media_url(generation_id, SimpleNamespace())
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_saved_video_recovery_returns_only_owner_file_without_mutations(monkeypatch):
    job = "00000000-0000-4000-8000-000000000001"
    owner = "00000000-0000-4000-8000-000000000002"
    key = f"generations/{job}/video.mp4"
    raw = b"\x00\x00\x00\x10ftypisom0000"
    fetch = AsyncMock(return_value={"result": {"object_key": key, "size_bytes": len(raw)}})
    monkeypatch.setattr(app, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr(app, "get_authenticated_user_id", AsyncMock(return_value=owner))
    monkeypatch.setattr(app, "database_configured", lambda: True)
    monkeypatch.setattr(app.database, "fetch_one", fetch)
    retention = AsyncMock()
    monkeypatch.setattr(app.media_retention, "require_available", retention)
    monkeypatch.setattr(app.media_storage, "recover_video_bytes", lambda k, n: raw if (k, n) == (key, len(raw)) else None)
    response = await app.get_generation_media_recovery(job, SimpleNamespace())
    assert response.body == raw
    assert response.headers["content-type"] == "video/mp4"
    assert response.headers["cache-control"] == "private, no-store"
    assert int(response.headers["content-length"]) == len(raw)
    assert fetch.await_args.args[1] == (job, owner)
    assert "user_id=%s AND status='succeeded'" in fetch.await_args.args[0]
    assert retention.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("row,code", [
    (None, 404),
    ({"result": {"object_key": "generations/00000000-0000-4000-8000-000000000009/video.mp4", "size_bytes": 16}}, 404),
    ({"result": {"object_key": "generations/00000000-0000-4000-8000-000000000001/video.mp4", "size_bytes": 50*1024*1024}}, 413),
])
async def test_saved_video_recovery_refuses_other_or_oversized_file(monkeypatch, row, code):
    monkeypatch.setattr(app, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr(app, "get_authenticated_user_id", AsyncMock(return_value="00000000-0000-4000-8000-000000000002"))
    monkeypatch.setattr(app, "database_configured", lambda: True)
    monkeypatch.setattr(app.database, "fetch_one", AsyncMock(return_value=row))
    monkeypatch.setattr(app.media_retention, "require_available", AsyncMock())
    monkeypatch.setattr(app.media_storage, "recover_video_bytes", lambda *_: pytest.fail("Storage must not be read"))
    with pytest.raises(HTTPException) as err:
        await app.get_generation_media_recovery("00000000-0000-4000-8000-000000000001", SimpleNamespace())
    assert err.value.status_code == code


@pytest.mark.asyncio
async def test_saved_video_recovery_honors_expiry_and_returns_no_file(monkeypatch):
    job = "00000000-0000-4000-8000-000000000001"
    monkeypatch.setattr(app, "enforce_rate_limit", AsyncMock())
    monkeypatch.setattr(app, "get_authenticated_user_id", AsyncMock(return_value="00000000-0000-4000-8000-000000000002"))
    monkeypatch.setattr(app, "database_configured", lambda: True)
    monkeypatch.setattr(app.database, "fetch_one", AsyncMock(return_value={"result":{"object_key":f"generations/{job}/video.mp4","size_bytes":16}}))
    monkeypatch.setattr(app.media_retention, "require_available", AsyncMock(side_effect=HTTPException(410)))
    monkeypatch.setattr(app.media_storage, "recover_video_bytes", lambda *_: pytest.fail("Expired file"))
    with pytest.raises(HTTPException) as err:
        await app.get_generation_media_recovery(job, SimpleNamespace())
    assert err.value.status_code == 410
