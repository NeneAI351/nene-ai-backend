from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

import generation_worker as worker
import video_edit_provider as provider
from video_edit_pricing import quote_video_edit

OWNER = str(uuid4())
GENERATION = str(uuid4())
ASSET = str(uuid4())
JOB = str(uuid4())
GEN = {
    "id": GENERATION, "user_id": OWNER, "status": "queued",
    "provider": "runway", "generation_type": "video-edit",
    "credits_reserved": "160", "credits_charged": "0",
    "request": {"source_video_id": ASSET, "model": provider.MODEL, "prompt": "Remove the bucket"},
}


def test_price_covers_fractional_seconds():
    price = quote_video_edit(
        duration=Decimal("5"), usd_to_ngn=Decimal(1700),
        payment_fee=Decimal(".15"), model=provider.MODEL,
    )
    assert price["billed_seconds"] == 5
    assert price["credit_cost"] == 160


@pytest.mark.asyncio
async def test_ambiguous_submit_does_not_resubmit(monkeypatch):
    import video_edits

    monkeypatch.setenv("RUNWAY_API_KEY", "test")
    monkeypatch.setattr(video_edits, "sign_source", lambda *_: "https://storage.example/clip")
    monkeypatch.setattr(worker.database, "fetch_one", AsyncMock(return_value={"object_key": "test"}))
    monkeypatch.setattr(worker.generation_store, "begin_submission", AsyncMock())
    unknown = AsyncMock()
    monkeypatch.setattr(worker.generation_store, "mark_submission_unknown", unknown)
    monkeypatch.setattr(worker.generation_outbox, "enqueue_generation_event", AsyncMock())
    send = AsyncMock(side_effect=httpx.ReadTimeout("test"))
    monkeypatch.setattr(provider, "submit", send)
    await worker._dispatch(GEN)
    await worker._dispatch({**GEN, "status": "submission_unknown"})
    send.assert_awaited_once()
    unknown.assert_awaited_once_with(OWNER, GENERATION)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED"])
async def test_terminal_edit_stores_before_capture_and_releases_on_failure(monkeypatch, status):
    monkeypatch.setenv("RUNWAY_API_KEY", "test")
    monkeypatch.setattr(provider, "get_task", AsyncMock(return_value={
        "status": status, "output": ["https://storage.example/result.mp4"],
    }))
    monkeypatch.setattr(worker.database, "fetch_one", AsyncMock(return_value={"edit_start_seconds": None}))
    store = AsyncMock(return_value={"object_key": f"generations/{GENERATION}/video.mp4"})
    transition = AsyncMock()
    capture = AsyncMock()
    release = AsyncMock()
    monkeypatch.setattr(worker, "_download_and_store_video", store)
    monkeypatch.setattr(worker, "_load_generation", AsyncMock(return_value={**GEN, "status": "succeeded"}))
    monkeypatch.setattr(worker.generation_store, "transition_generation", transition)
    monkeypatch.setattr(worker, "wallet_capture", capture)
    monkeypatch.setattr(worker, "wallet_release", release)
    assert await worker._reconcile({**GEN, "status": "running", "provider_job_id": JOB}) == 0
    if status == "FAILED":
        store.assert_not_awaited()
        capture.assert_not_awaited()
        release.assert_awaited_once()
    else:
        store.assert_awaited_once()
        transition.assert_awaited_once_with(OWNER, GENERATION, "succeeded", result=store.return_value)
        capture.assert_awaited_once()
        release.assert_not_awaited()


def test_long_edit_uses_aleph_rate():
    price = quote_video_edit(
        duration=Decimal("29.1"), usd_to_ngn=Decimal(1700),
        payment_fee=Decimal(".15"), model=provider.LONG_MODEL,
    )
    assert price["billed_seconds"] == 30
    assert price["credit_cost"] == 3330
