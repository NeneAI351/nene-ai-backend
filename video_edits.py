"""Authenticated source upload and submission for prompt-based video edits."""
import asyncio
import os
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

import account_privacy
import database
import generation_service
import media_storage
from auth import get_authenticated_user_id
from rate_limits import enforce_rate_limit
from video_edit_pricing import quote_video_edit
from video_edit_provider import LONG_MODEL, MODEL
from video_edit_source import MAX_SOURCE_BYTES, cut_segment, inspect_source, merge_segment

router = APIRouter(prefix="/api/video-edits")


def quote(duration):
    model = MODEL if duration <= 5 else LONG_MODEL
    result = quote_video_edit(
        duration=Decimal(duration), model=model,
        usd_to_ngn=Decimal(os.environ.get("NENE_VIDEO_EDIT_USD_TO_NGN", "1700")),
        payment_fee=Decimal(os.environ.get("NENE_VIDEO_EDIT_PAYMENT_FEE", ".15")),
    )
    return {**result, "provider_usd": str(result["provider_usd"]),
            "recommended_credits": result["credit_cost"], "resolution": "720p" if model == MODEL else "source"}


def enabled():
    if not (database._pool and os.getenv("NENE_VIDEO_EDIT_ENABLED") == "true"
            and os.getenv("RUNWAY_API_KEY", "").strip()
            and os.getenv("NENE_VIDEO_EDIT_USD_TO_NGN")
            and os.getenv("NENE_VIDEO_EDIT_PAYMENT_FEE")
            and os.getenv("ALLOWED_MEDIA_HOSTS") and shutil.which("ffprobe") and shutil.which("ffmpeg")):
        return False
    try:
        quote(5)
    except (ValueError, ArithmeticError):
        return False
    return True


def store_source(path, owner, asset_id, *, original=False):
    suffix = "-original" if original else ""
    key = f"source-videos/{UUID(owner)}/{asset_id}{suffix}.mp4"
    with path.open("rb") as body:
        media_storage._client().put_object(
            Bucket=media_storage._storage_config()["bucket"], Key=key, Body=body,
            ContentLength=path.stat().st_size, ContentType="video/mp4", CacheControl="private, no-store",
        )
    return key


@router.get("/availability")
async def availability(owner: str = Depends(get_authenticated_user_id)):
    return {"available": enabled()}


@router.post("/sources", status_code=201)
async def source(
    request: Request, owner: str = Depends(get_authenticated_user_id),
    start: Decimal = Query(Decimal(0), ge=0, le=115, decimal_places=2),
    seconds: Decimal | None = Query(None, ge=5, le=30, decimal_places=2),
):
    if not enabled():
        raise HTTPException(503, "AI scene editing is temporarily unavailable.")
    await enforce_rate_limit(request, bucket="video-edit-upload", limit=5, window_seconds=60)
    await account_privacy.ensure_active_upload(owner)
    asset_id = uuid4()
    with TemporaryDirectory() as directory:
        path = Path(directory) / "source.mp4"
        size = 0
        with path.open("wb") as file:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_SOURCE_BYTES:
                    raise HTTPException(413, "Choose an MP4 up to 100 MB.")
                file.write(chunk)
        try:
            duration = await asyncio.to_thread(inspect_source, path)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        if seconds is None:
            if start or duration > 30:
                raise HTTPException(422, "Select a 5–30 second segment to edit.")
            seconds = duration
        if start + seconds > duration:
            raise HTTPException(422, "The selected segment extends beyond the end of the video.")
        full_video = start > 0 or seconds < duration
        clip = path
        if full_video:
            clip = Path(directory) / "segment.mp4"
            try:
                await asyncio.to_thread(cut_segment, path, clip, start, seconds)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                raise HTTPException(422, "Could not prepare the selected video segment.") from None
        estimate = quote(seconds)
        async with database.transaction_connection() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,0))", ("account-lifecycle:" + owner,))
                active = await (await conn.execute("SELECT status FROM users WHERE id=%s FOR SHARE", (owner,))).fetchone()
                if not active or active["status"] != "active":
                    raise HTTPException(403, "This account is not active.")
                key = await asyncio.to_thread(store_source, clip, owner, asset_id)
                if full_video:
                    await asyncio.to_thread(store_source, path, owner, asset_id, original=True)
                await conn.execute(
                    """INSERT INTO media_assets (id,user_id,asset_type,object_key,content_type,size_bytes,duration_seconds,edit_start_seconds)
                       VALUES (%s,%s,'source_video',%s,'video/mp4',%s,%s,%s)""",
                    (asset_id, owner, key, size, seconds, start if full_video else None),
                )
    return {"source_id": asset_id, "credits": estimate["credit_cost"], "billed_seconds": estimate["billed_seconds"]}


class EditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: UUID
    prompt: str = Field(min_length=1, max_length=4000)
    billed_seconds: int = Field(ge=5, le=30, strict=True)
    credit_limit: int = Field(ge=1, strict=True)


@router.post("/generations", status_code=202)
async def submit(body: EditRequest, request: Request, key: UUID = Header(alias="Idempotency-Key"),
                 owner: str = Depends(get_authenticated_user_id)):
    await enforce_rate_limit(request, bucket="video-edit-submit", limit=8, window_seconds=60)
    try:
        estimate = quote(body.billed_seconds)
        return await generation_service.create_reserved_generation(
            owner, str(key), prompt=body.prompt, provider="runway", model=estimate["model"], resolution=estimate["resolution"],
            duration_seconds=body.billed_seconds, generation_type="video-edit",
            source_video_id=str(body.source_id), credit_limit=Decimal(body.credit_limit),
        )
    except generation_service.GenerationEngineUnavailable:
        raise HTTPException(503, "AI scene editing is temporarily unavailable.") from None
    except generation_service.InsufficientCredits as error:
        raise HTTPException(402, str(error)) from None
    except (generation_service.GenerationPriceChanged, generation_service.GenerationRequestConflict) as error:
        raise HTTPException(409, str(error)) from None
    except LookupError:
        raise HTTPException(404, "Source video not found.") from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None


def sign_source(key: str, owner: str, asset_id: str) -> str:
    expected = f"source-videos/{UUID(owner)}/{UUID(asset_id)}.mp4"
    if key != expected:
        raise ValueError("Invalid video source reference.")
    return media_storage._client().generate_presigned_url(
        "get_object",
        Params={"Bucket": media_storage._storage_config()["bucket"], "Key": key},
        ExpiresIn=600,
    )


@router.get("/generations")
async def history(request: Request, owner: str = Depends(get_authenticated_user_id)):
    await enforce_rate_limit(request, bucket="video-edit-history", limit=20, window_seconds=60)
    if not database._pool:
        return {"edits": []}
    rows = await database.fetch_all(
        """SELECT id::text, status, left(request->>'prompt',100) AS title
           FROM generations WHERE user_id=%s AND generation_type='video-edit'
           ORDER BY created_at DESC, id DESC LIMIT 50""", (owner,),
    )
    return {"edits": rows}



def assemble_full_video(owner, asset_id, result_key, generation_id, start, duration):
    cfg = media_storage._storage_config()
    client = media_storage._client()
    original_key = f"source-videos/{UUID(owner)}/{UUID(asset_id)}-original.mp4"
    expected_result = f"generations/{UUID(generation_id)}/video.mp4"
    if result_key != expected_result:
        raise ValueError("Invalid edited video reference.")
    with TemporaryDirectory() as directory:
        original, edited, output = (Path(directory) / name for name in ("original.mp4", "edited.mp4", "output.mp4"))
        client.download_file(cfg["bucket"], original_key, str(original))
        client.download_file(cfg["bucket"], result_key, str(edited))
        merge_segment(original, edited, output, start, duration)
        return media_storage.upload_video_file(str(output), generation_id)
