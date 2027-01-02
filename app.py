import os
import asyncio
import json
import base64
import uuid
import mimetypes
import logging
import subprocess
import tempfile
import shutil
import socket
import ipaddress
from pathlib import Path
from decimal import Decimal
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from database import (database_configured, start_database, close_database, initialize_schema, get_idempotency as db_get_idempotency, create_idempotency as db_create_idempotency, complete_idempotency as db_complete_idempotency, delete_idempotency as db_delete_idempotency)
from pricing import quote as pricing_quote, catalog as pricing_catalog, package_economics, video_capacity
from wallet import router as wallet_router
from account_terms import router as account_terms_router
from account_profile import router as account_profile_router, initialize_profile_schema
from support_feedback import router as support_feedback_router
from account_agreement_store import initialize_account_agreement_schema
import credit_confirmations
from payments import router as payments_router, initialize_payment_schema, reconcile_pending_payments
from wallet_store import initialize_wallet_schema
from rate_limits import enforce_rate_limit, close_rate_limit_client
from auth import get_authenticated_user_id
from security_boundaries import RequestBodyLimit
from readiness import router as readiness_router
from projects import router as projects_router
from characters import router as characters_router
from stories import router as stories_router
import story_store
import speech_assets
import speech_synthesis
import subtitle_translation
import lip_sync
import ai_video_edit
import account_privacy
import editor_exports
import photo_design
from director import router as director_router, initialize_director_schema
from provider_routes import router as provider_router
import database
import generation_store
import generation_service
import media_storage
from generation_service import GenerationRequestConflict, InsufficientCredits, GenerationPriceChanged, GenerationEngineUnavailable
from generation_outbox import initialize_outbox_schema

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("nene-ai")
app = FastAPI(title="NENE AI Backend", version="0.13.0-scale-security-foundation", docs_url=None, redoc_url=None, openapi_url=None)


def _is_production_environment() -> bool:
    # Staging exercises the same security boundaries as production; only an
    # explicit local development environment may use prototype compatibility.
    configured = os.getenv("NENE_ENV", "").strip().lower()
    if configured:
        return configured in {"production", "staging"}
    # Hosted deployments must not silently inherit development-only defaults.
    return bool(os.getenv("RENDER_SERVICE_ID") or os.getenv("K_SERVICE") or os.getenv("FLY_APP_NAME"))


def _cors_origins() -> list[str]:
    configured = [
        origin.strip().rstrip("/")
        for origin in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",")
        if origin.strip()
    ]
    if configured:
        return configured
    # Development convenience only. Production must explicitly list the real
    # NENE AI web origins; native clients do not depend on browser CORS.
    if _is_production_environment():
        return []
    return ["*"]


app.add_middleware(RequestBodyLimit)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
)


@app.middleware("http")
async def security_response_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.url.path.startswith("/api/") and not (
        request.url.path.startswith("/api/story-videos/")
        or request.url.path.startswith("/api/temp-images/")
    ):
        response.headers.setdefault("Cache-Control", "no-store")
    if _is_production_environment():
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response
app.include_router(wallet_router)
app.include_router(account_terms_router)
app.include_router(account_profile_router)
app.include_router(support_feedback_router)
app.include_router(payments_router)
app.include_router(readiness_router)
app.include_router(speech_assets.router)
app.include_router(speech_synthesis.router)
app.include_router(subtitle_translation.router)
app.include_router(lip_sync.router)
app.include_router(ai_video_edit.router)
app.include_router(account_privacy.router)
app.include_router(editor_exports.router)
app.include_router(photo_design.router)
import media_retention
app.include_router(media_retention.router)
app.include_router(projects_router)
app.include_router(characters_router)
app.include_router(stories_router)
app.include_router(director_router)
app.include_router(provider_router)

LTX_API_KEY = os.getenv("LTX_API_KEY", "").strip()
PIXAZO_API_KEY = os.getenv("PIXAZO_API_KEY", "").strip()
MAGIC_HOUR_API_KEY = os.getenv("MAGIC_HOUR_API_KEY", "").strip()
MAGIC_HOUR_API_BASE_URL = os.getenv("MAGIC_HOUR_API_BASE_URL", "https://api.magichour.ai").rstrip("/")
LTX_API_BASE_URL = os.getenv("LTX_API_BASE_URL", "https://api.ltx.io").rstrip("/")
PIXAZO_API_BASE_URL = "https://gateway.pixazo.ai"
TEMP_DIR = Path("/tmp/nene_images")
TEMP_DIR.mkdir(parents=True, exist_ok=True)
STORY_VIDEO_DIR = Path("/tmp/nene_story_videos")
STORY_VIDEO_DIR.mkdir(parents=True, exist_ok=True)

# Prototype-safe idempotency registry. Production will move this to a shared
# database/Redis layer so it survives restarts and multiple backend instances.
GENERATION_IDEMPOTENCY = {}
GENERATION_IDEMPOTENCY_LOCK = asyncio.Lock()
GENERATION_IDEMPOTENCY_MAX = 1000

@app.on_event("startup")
async def _startup_database():
    if database_configured():
        await start_database()
        if os.getenv('NENE_DATABASE_MIGRATIONS_ENABLED', 'true').strip().lower() == 'true':
            await initialize_schema()
            await initialize_wallet_schema()
            await initialize_payment_schema()
            await initialize_account_agreement_schema()
            await initialize_profile_schema()
            await initialize_outbox_schema()
            await story_store.initialize_story_schema()
            await speech_assets.initialize_schema()
            await initialize_director_schema()
            await account_privacy.initialize_schema()
            await editor_exports.initialize_schema()
            await photo_design.initialize_schema()
            await media_retention.initialize_schema()
        else:
            # The restricted production runtime may only inspect a separate
            # owner-applied storage migration; do not enable general DDL.
            await media_retention.load_existing_schema()
        if credit_confirmations.configuration():
            app.state.credit_confirmation_task = asyncio.create_task(credit_confirmations.run())
        app.state.payment_reconciliation_task = asyncio.create_task(reconcile_pending_payments())
        app.state.privacy_cleanup_task = asyncio.create_task(account_privacy.cleanup_loop())
        production_photo_check = bool(os.getenv("NENE_PHOTO_PRODUCTION_SMOKE"))
        logger.info("Photo Design production verification configured: %s", production_photo_check)
        if production_photo_check:
            app.state.photo_staging_smoke = asyncio.create_task(_verify_production_photo_provider())
        elif os.getenv("NENE_PHOTO_STAGING_SMOKE") and os.getenv("NENE_ENV") == "staging":
            from photo_design_staging_smoke import run_once
            app.state.photo_staging_smoke = asyncio.create_task(run_once())
        if os.getenv("NENE_VOICE_PRODUCTION_CHECK"):
            from voice_production_check import run_once as verify_voice
            app.state.voice_production_check = asyncio.create_task(verify_voice())
        if os.getenv("NENE_LIP_SYNC_PROVIDER_CHECK"):
            from lip_sync_provider_check import run_once as verify_lip_sync
            app.state.lip_sync_provider_check = asyncio.create_task(verify_lip_sync())
        logger.info("NENE AI PostgreSQL database and wallet schema initialized.")

async def _verify_production_photo_provider():
    from photo_design_staging_smoke import run_once

    try:
        await run_once(production=True)
    except Exception as error:
        logger.error("Photo Design production verification stopped (%s)", type(error).__name__)


@app.on_event("shutdown")
async def _shutdown_database():
    payment_task = getattr(app.state, "payment_reconciliation_task", None)
    if payment_task:
        payment_task.cancel()
        await asyncio.gather(payment_task, return_exceptions=True)
    receipt_task = getattr(app.state, "credit_confirmation_task", None)
    if receipt_task:
        receipt_task.cancel()
        await asyncio.gather(receipt_task, return_exceptions=True)
    task = getattr(app.state,"privacy_cleanup_task",None)
    if task:
        task.cancel()
        try:await task
        except asyncio.CancelledError:pass
    smoke = getattr(app.state, 'photo_staging_smoke', None)
    if smoke:
        smoke.cancel()
        await asyncio.gather(smoke, return_exceptions=True)
    voice_check = getattr(app.state, 'voice_production_check', None)
    if voice_check:
        voice_check.cancel()
        await asyncio.gather(voice_check, return_exceptions=True)
    lip_check = getattr(app.state, 'lip_sync_provider_check', None)
    if lip_check:
        lip_check.cancel()
        await asyncio.gather(lip_check, return_exceptions=True)
    await close_database()
    await close_rate_limit_client()

def _trim_idempotency_registry():
    if len(GENERATION_IDEMPOTENCY) <= GENERATION_IDEMPOTENCY_MAX:
        return
    items = sorted(
        GENERATION_IDEMPOTENCY.items(),
        key=lambda item: item[1].get("created_at", 0),
        reverse=True,
    )[:GENERATION_IDEMPOTENCY_MAX]
    GENERATION_IDEMPOTENCY.clear()
    GENERATION_IDEMPOTENCY.update(items)

class GenerateRequest(BaseModel):
    type: str = Field(default="text-to-video")
    prompt: str
    model: str = "ltx"
    resolution: str = "720p"
    duration: Any = 6
    aspect_ratio: Optional[str] = None
    camera_motion: Optional[str] = None
    image_url: Optional[str] = None
    image_uri: Optional[str] = None
    audio_url: Optional[str] = None
    provider: str = "auto"

class ImageUploadRequest(BaseModel):
    data_uri: str


def pixazo_headers():
    return {"Content-Type": "application/json", "Ocp-Apim-Subscription-Key": PIXAZO_API_KEY}

def ltx_headers():
    return {"Authorization": f"Bearer {LTX_API_KEY}", "Content-Type": "application/json"}

def duration_value(value: Any) -> int:
    try: n = int(float(value))
    except Exception: n = 6
    return min([6, 8, 10], key=lambda x: abs(x-n))

def resolution_value(value: str) -> str:
    return "1080p" if "1080" in (value or "").lower() else "720p"

@app.get("/api/health")
def health():
    configured = []
    if PIXAZO_API_KEY:
        configured.append("pixazo")
    if MAGIC_HOUR_API_KEY:
        configured.append("magic-hour")
    if LTX_API_KEY:
        configured.append("ltx")
    return {
        "ok": True,
        "service": "nene-ai-backend",
        "version": "0.13.0-scale-security-foundation",
        "auth_configured": bool(os.getenv("AUTH_JWKS_URL", "").strip() and os.getenv("AUTH_ISSUER", "").strip()),
        "shared_rate_limit_configured": bool(os.getenv("REDIS_URL", "").strip() and os.getenv("RATE_LIMIT_HMAC_SECRET", "").strip()),
        "environment": os.getenv("NENE_ENV", "").strip().lower() or ("production" if _is_production_environment() else "development"),
        "database_configured": database_configured(),
        "provider": configured[0] if configured else "none",
        "providers": configured,
        "pixazo_configured": bool(PIXAZO_API_KEY),
        "magic_hour_configured": bool(MAGIC_HOUR_API_KEY),
        "ltx_configured": bool(LTX_API_KEY),
    }

@app.get("/api/provider-info")
def provider_info():
    return {
        "default_strategy": "auto",
        "providers": {
            "pixazo": {"configured": bool(PIXAZO_API_KEY)},
            "magic-hour": {"configured": bool(MAGIC_HOUR_API_KEY)},
            "ltx": {"configured": bool(LTX_API_KEY)},
        },
        "selection_order": ["pixazo", "magic-hour", "ltx"],
        "note": "Auto routing does not retry an accepted generation on another provider.",
    }

@app.get("/api/pricing/catalog")
def pricing_catalog_endpoint():
    """Return the current internal provider rate card and margin assumptions."""
    if _is_production_environment():
        raise HTTPException(404, "Not found.")
    return {"ok": True, **pricing_catalog()}


@app.get("/api/pricing/packages")
def pricing_package_economics_endpoint():
    """Return planning economics for the server-owned credit packages."""
    if _is_production_environment():
        raise HTTPException(404, "Not found.")
    return {"ok": True, **package_economics()}


@app.get("/api/pricing/capacity")
def pricing_video_capacity_endpoint():
    """Return calculated credit charges and maximum video counts per package."""
    if _is_production_environment():
        raise HTTPException(404, "Not found.")
    return {"ok": True, **video_capacity()}


class PricingQuoteRequest(BaseModel):
    provider: str
    model: str = "ltx-2-5-fast"
    resolution: str = "720p"
    duration: float = 5
    target_margin: Optional[float] = None


@app.post("/api/pricing/quote")
def pricing_quote_endpoint(req: PricingQuoteRequest):
    """Calculate provider cost, NENE credits, revenue value and expected margin."""
    try:
        result = pricing_quote(req.provider, req.model, req.resolution, req.duration, None if _is_production_environment() else req.target_margin)
        if _is_production_environment():
            return {"ok": True, "recommended_credits": result["recommended_credits"]}
        return {"ok": True, **result}
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/image-upload")
async def image_upload(req: ImageUploadRequest, request: Request):
    await enforce_rate_limit(request, bucket="image-upload", limit=10, window_seconds=60)
    user_id = None
    if _is_production_environment():
        user_id = await get_authenticated_user_id(request)
        if not database_configured():
            raise HTTPException(status_code=503, detail="Private source-image storage requires the durable database.")
    _cleanup_story_storage()
    """Accept supported browser image data URIs and normalize the file type safely.

    Some mobile browsers/file pickers can report an unusual MIME label even when the
    underlying bytes are a normal JPEG/PNG/WEBP. We therefore verify the actual file
    signature after decoding instead of trusting the MIME label alone.
    """
    if not req.data_uri.startswith("data:image/") or ";base64," not in req.data_uri:
        raise HTTPException(status_code=400, detail="Expected a base64 image data URI.")

    header, encoded = req.data_uri.split(",", 1)
    declared_mime = header.split(";", 1)[0][5:].lower().strip()
    logger.info("Image upload received: declared_mime=%s encoded_chars=%s", declared_mime, len(encoded))

    # Reject oversized encoded bodies before allocating the decoded image buffer.
    max_image_bytes = 7 * 1024 * 1024
    if len(encoded) > ((max_image_bytes + 2) // 3) * 4:
        raise HTTPException(status_code=400, detail="Image is too large.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid base64 image.")

    if len(raw) > max_image_bytes:
        raise HTTPException(status_code=400, detail="Image is too large.")
    if not raw:
        raise HTTPException(status_code=400, detail="Image data is empty.")

    # Detect the real file type from magic bytes. This handles mobile/browser MIME
    # mismatches such as image/jpg or image/pjpeg without weakening the file-type rule.
    if raw.startswith(b"\xff\xd8\xff"):
        detected_mime, ext = "image/jpeg", "jpg"
    elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
        detected_mime, ext = "image/png", "png"
    elif len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        detected_mime, ext = "image/webp", "webp"
    else:
        logger.warning("Image upload rejected: unsupported bytes declared_mime=%s", declared_mime)
        raise HTTPException(status_code=400, detail="Only PNG, JPEG and WEBP images are supported.")

    logger.info("Image upload accepted: declared_mime=%s detected_mime=%s bytes=%s", declared_mime, detected_mime, len(raw))
    if _is_production_environment():
        # Production source images must never be exposed through /api/temp-images.
        # The worker mints a short-lived provider-fetch URL only at dispatch.
        asset_id = str(uuid.uuid4())
        stored = None
        try:
            stored = await asyncio.to_thread(media_storage.upload_source_image, raw, user_id, asset_id)
            await account_privacy.ensure_active_upload(user_id)
            await database.execute(
                """INSERT INTO media_assets
                   (id,user_id,asset_type,object_key,content_type,size_bytes)
                   VALUES (%s,%s,'source_image',%s,%s,%s)""",
                (asset_id, user_id, stored["object_key"], stored["content_type"], stored["size_bytes"]),
            )
        except Exception:
            if stored and stored.get("object_key"):
                try:
                    await asyncio.to_thread(media_storage.delete_source_image, stored["object_key"])
                except Exception:
                    logger.exception("Could not clean up orphaned source image object.")
            logger.exception("Private source image could not be stored.")
            raise HTTPException(status_code=503, detail="Private source-image storage is temporarily unavailable.")
        return {
            "ok": True,
            "source_image_id": asset_id,
            "mime_type": stored["content_type"],
            "extension": ext,
            "private": True,
        }

    # Development-only compatibility for legacy provider flows. This public
    # temporary URL is deliberately unavailable in production.
    name = f"{uuid.uuid4().hex}.{ext}"
    path = TEMP_DIR / name
    path.write_bytes(raw)
    return {
        "ok": True,
        "image_url": f"https://nene-ai.onrender.com/api/temp-images/{name}",
        "mime_type": detected_mime,
        "extension": ext,
        "private": False,
    }

@app.get("/api/temp-images/{name}")
async def temp_image(name: str):
    # Public temporary source-image delivery is legacy-only and must never be
    # available in production, even for old files left on ephemeral disk.
    if _is_production_environment():
        raise HTTPException(status_code=404, detail="Temporary image not found.")
    safe = Path(name).name
    path = TEMP_DIR / safe
    if not path.exists():
        raise HTTPException(status_code=404, detail="Temporary image not found.")
    mime, _ = mimetypes.guess_type(str(path))
    return FileResponse(path, media_type=mime or "application/octet-stream", headers={"Cache-Control":"public, max-age=300"})

def magic_hour_headers():
    return {"Authorization": f"Bearer {MAGIC_HOUR_API_KEY}", "Content-Type": "application/json", "Accept": "application/json"}


def magic_hour_model(req: GenerateRequest) -> str:
    # Normalize NENE AI's internal model aliases to a model ID that Magic Hour
    # actually accepts. In particular, the frontend may send ltx-2-5-fast for
    # Auto/LTX, but Magic Hour expects the dotted ID ltx-2.5.
    model = (req.model or "").strip().lower()
    aliases = {
        "": "ltx-2.5",
        "ltx": "ltx-2.5",
        "ltx-2": "ltx-2.5",
        "ltx-2-5": "ltx-2.5",
        "ltx-2-5-fast": "ltx-2.5",
        "ltx-2.5-fast": "ltx-2.5",
        "ltx-2.5": "ltx-2.5",
    }
    return aliases.get(model, model)


def magic_hour_duration(value: Any) -> int:
    try:
        n = int(float(value))
    except Exception:
        n = 6
    return max(1, min(60, n))


def magic_hour_resolution(value: str) -> str:
    value = (value or "").lower()
    if "1080" in value:
        return "1080p"
    if "480" in value:
        return "480p"
    return "720p"


async def magic_hour_upload_image(image_url: str) -> str:
    if not image_url or not image_url.startswith("http"):
        raise HTTPException(status_code=400, detail="Magic Hour image-to-video requires an image URL.")
    _validate_public_media_url(image_url)

    async with httpx.AsyncClient(timeout=60, follow_redirects=False) as client:
        source = await client.get(image_url)
        if 300 <= source.status_code < 400:
            raise HTTPException(status_code=400, detail="Redirected image URLs are not allowed. Supply the final public image URL.")
        if source.status_code >= 400:
            raise HTTPException(status_code=400, detail="Magic Hour could not download the source image.")
        raw = source.content
        content_type = (source.headers.get("content-type") or "").lower()
        extension = "jpg"
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            extension = "png"
        elif len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            extension = "webp"

        upload_res = await client.post(
            f"{MAGIC_HOUR_API_BASE_URL}/v1/files/upload-urls",
            headers=magic_hour_headers(),
            json={"items": [{"type": "image", "extension": extension}]},
        )
        if upload_res.status_code >= 400:
            raise HTTPException(status_code=upload_res.status_code, detail=upload_res.text)
        data = upload_res.json()
        item = data.get("items", [])[0]
        upload_url = item["upload_url"]
        file_path = item["file_path"]
        put_res = await client.put(
            upload_url,
            content=raw,
            headers={"Content-Type": content_type or f"image/{extension}"},
        )
        if put_res.status_code >= 400:
            raise HTTPException(status_code=put_res.status_code, detail=put_res.text)
        return file_path


async def magic_hour_generate(req: GenerateRequest, kind: str):
    if not MAGIC_HOUR_API_KEY:
        raise HTTPException(status_code=503, detail="MAGIC_HOUR_API_KEY is not configured.")

    aspect = (req.aspect_ratio or "16:9").strip()
    if aspect not in {"16:9", "9:16", "1:1"}:
        aspect = "16:9"

    payload = {
        "end_seconds": magic_hour_duration(req.duration),
        "aspect_ratio": aspect,
        "resolution": magic_hour_resolution(req.resolution),
        "model": magic_hour_model(req),
        "audio": False,
        "style": {"prompt": req.prompt.strip()},
        "name": "NENE AI generation",
    }

    if kind == "image-to-video":
        image = req.image_url or req.image_uri
        file_path = await magic_hour_upload_image(image)
        payload["assets"] = {"image_file_path": file_path}
        endpoint = f"{MAGIC_HOUR_API_BASE_URL}/v1/image-to-video"
    else:
        endpoint = f"{MAGIC_HOUR_API_BASE_URL}/v1/text-to-video"

    async with httpx.AsyncClient(timeout=90) as client:
        response = await client.post(endpoint, headers=magic_hour_headers(), json=payload)
    if response.status_code >= 400:
        raise HTTPException(status_code=response.status_code, detail=response.text)
    data = response.json()
    job_id = data.get("id")
    if not job_id:
        raise HTTPException(status_code=502, detail=f"Magic Hour returned no project id: {data}")
    return {"ok": True, "job_id": job_id, "provider": "magic-hour", "type": kind, "raw": data}


async def pixazo_generate(req: GenerateRequest, kind: str):
    if not PIXAZO_API_KEY:
        raise HTTPException(status_code=503, detail="PIXAZO_API_KEY is not configured.")
    if kind == "text-to-video":
        endpoint = f"{PIXAZO_API_BASE_URL}/ltx-video/v1/text-to-video"
        payload = {"prompt": req.prompt}
    else:
        endpoint = f"{PIXAZO_API_BASE_URL}/ltx-video/v1/image-to-video"
        image = req.image_url or req.image_uri
        if not image or not image.startswith("http"):
            raise HTTPException(status_code=400, detail="Image-to-video requires a public image URL.")
        # Keep the user's request, but add a short, deterministic identity guard.
        # This does not replace the user's motion instruction; it tells the model
        # what must remain unchanged while that motion is applied.
        identity_guard = (
            "Preserve the exact identity and appearance of the person in the source image. "
            "Keep the same face, facial features, hair, skin tone, clothing, body proportions, "
            "and overall appearance. Apply only the requested motion. "
            f"User motion instruction: {req.prompt.strip()}"
        )
        payload = {"prompt": identity_guard, "image_url": image}
    # The current Pixazo LTX 2.5 FREE endpoint does not use the Pro/Lite
    # duration/resolution fields. It exposes quality-relevant controls such as
    # strength, negative, aspect, frame_rate, steps and cfg instead.
    # Keep the existing frontend contract, but translate it safely here.
    if kind == "image-to-video":
        payload["strength"] = 1.0
        payload["negative"] = (
            "blurry, soft focus, low detail, low quality, distorted, worst quality, "
            "jpeg artifacts, compression artifacts, camera shake, shaky camera, jitter, "
            "judder, flicker, unstable motion, temporal flicker, motion smear, excessive motion blur, "
            "face distortion, identity drift, different person, changed facial features, "
            "warped face, deformed hands, warped body, duplicated features, unnatural movement"
        )
        # Fixed seed for this controlled quality experiment so we can compare
        # changes without introducing an additional random variable. This should
        # be removed/randomized for normal production generations later.
        payload["seed"] = 42

    # Preserve the user's requested shape while staying within the free API's
    # supported pixel budget. The existing 1080p UI maps to 1920x1080 and the
    # existing 720p option maps to 1280x704 (the documented free endpoint default).
    requested = (req.resolution or "").lower()
    if "3840" in requested or "2160" in requested:
        width, height = 1920, 1080
    elif "1280" in requested or "720" in requested:
        width, height = 1280, 704
    else:
        width, height = 1920, 1080

    aspect = (req.aspect_ratio or "").strip()
    if aspect in {"16:9", "9:16", "1:1", "21:9", "4:3", "3:4", "3:2", "2:3", "4:5"}:
        payload["aspect"] = aspect
    else:
        payload["width"] = width
        payload["height"] = height

    # Keep 24 fps so we do not confuse playback smoothness with generation
    # quality. Use a modest step increase for this controlled test; Pixazo
    # documents 8 as the tuned default and notes that higher values are slower
    # with diminishing returns, so we deliberately test only 12 here.
    payload["frame_rate"] = 24
    payload["steps"] = 12
    payload["cfg"] = 3.0
    async with httpx.AsyncClient(timeout=90) as client:
        try: r = await client.post(endpoint, headers=pixazo_headers(), json=payload)
        except httpx.HTTPError as exc: raise HTTPException(status_code=502, detail=f"Pixazo connection error: {exc}")
    if r.status_code >= 400:
        logger.error("Pixazo GENERATE HTTP %s: %s", r.status_code, r.text[:4000])
        raise HTTPException(status_code=r.status_code, detail=r.text)
    try:
        data = r.json()
    except Exception:
        logger.error("Pixazo GENERATE returned non-JSON: %s", r.text[:4000])
        raise HTTPException(status_code=502, detail="Pixazo returned an invalid JSON response.")
    job_id = data.get("request_id") or data.get("id") or data.get("job_id")
    logger.info("Pixazo GENERATE accepted: job_id=%s status=%s model=%s", job_id, data.get("status"), data.get("model_id"))
    if not job_id: raise HTTPException(status_code=502, detail=f"Pixazo returned no request id: {data}")
    return {"ok": True, "job_id": job_id, "provider": "pixazo", "type": kind, "raw": data}

async def ltx_generate(req: GenerateRequest, kind: str):
    if not LTX_API_KEY: raise HTTPException(status_code=503, detail="LTX_API_KEY is not configured.")
    endpoint = f"{LTX_API_BASE_URL}/v2/{kind}"
    payload = {"prompt": req.prompt, "model": req.model or "ltx-2-5-fast", "resolution": req.resolution or "1280x720", "duration": req.duration}
    if req.aspect_ratio: payload["aspect_ratio"] = req.aspect_ratio
    if req.camera_motion: payload["camera_motion"] = req.camera_motion
    if kind == "image-to-video":
        image = req.image_uri or req.image_url
        if not image: raise HTTPException(status_code=400, detail="Image-to-video requires an image.")
        payload["image_uri"] = image
    async with httpx.AsyncClient(timeout=90) as client:
        try: r = await client.post(endpoint, headers=ltx_headers(), json=payload)
        except httpx.HTTPError as exc: raise HTTPException(status_code=502, detail=f"LTX connection error: {exc}")
    if r.status_code >= 400: raise HTTPException(status_code=r.status_code, detail=r.text)
    data=r.json(); job_id=data.get("id") or data.get("job_id")
    if not job_id: raise HTTPException(status_code=502, detail=f"LTX returned no job id: {data}")
    return {"ok":True,"job_id":job_id,"provider":"ltx","type":kind,"raw":data}


class StoryAssembleRequest(BaseModel):
    scene_urls: list[str]
    title: str = "NENE AI Story"


def _safe_story_filename(name: str) -> str:
    base = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in (name or "story").strip())
    return (base[:60] or "story")


def _cleanup_story_storage(max_age_seconds: int = 6 * 3600):
    """Best-effort cleanup for prototype files so /tmp cannot grow forever."""
    cutoff = __import__("time").time() - max_age_seconds
    for folder in (TEMP_DIR, STORY_VIDEO_DIR):
        try:
            for path in folder.iterdir():
                try:
                    if path.is_file() and path.stat().st_mtime < cutoff:
                        path.unlink(missing_ok=True)
                except OSError:
                    continue
        except OSError:
            continue


def _validate_public_media_url(url: str):
    """Reject local/private targets before the server downloads user-supplied media URLs."""
    parsed = urlparse(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Media URL must be a valid HTTP(S) URL.")
    hostname = parsed.hostname.rstrip(".").lower()
    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".local"):
        raise HTTPException(status_code=400, detail="Private/local media URLs are not allowed.")

    if _is_production_environment():
        allowed_hosts = {
            item.strip().lower().rstrip(".")
            for item in os.getenv("ALLOWED_MEDIA_HOSTS", "").split(",")
            if item.strip()
        }
        if not allowed_hosts:
            raise HTTPException(
                status_code=503,
                detail="Public media host allowlist is not configured.",
            )
        if not any(hostname == allowed or hostname.endswith("." + allowed) for allowed in allowed_hosts):
            raise HTTPException(
                status_code=400,
                detail="This media host is not on NENE AI's approved provider allowlist.",
            )
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)}
    except OSError:
        raise HTTPException(status_code=400, detail="Media host could not be resolved.")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise HTTPException(status_code=400, detail="Private/local media URLs are not allowed.")


async def _download_story_clip(client: httpx.AsyncClient, url: str, destination: Path, max_bytes: int = 80 * 1024 * 1024):
    if not url:
        raise HTTPException(status_code=400, detail="Story scene URLs must be public HTTP(S) URLs.")
    _validate_public_media_url(url)
    try:
        async with client.stream("GET", url, follow_redirects=False) as response:
            if 300 <= response.status_code < 400:
                raise HTTPException(status_code=400, detail="Redirected media URLs are not allowed. Supply the final public media URL.")
            if response.status_code >= 400:
                raise HTTPException(status_code=400, detail=f"Could not download story scene: HTTP {response.status_code}.")
            content_length = response.headers.get("content-length")
            if content_length:
                try:
                    if int(content_length) > max_bytes:
                        raise HTTPException(status_code=413, detail="A story scene is too large to assemble in the prototype.")
                except ValueError:
                    pass
            total = 0
            with destination.open("wb") as handle:
                async for chunk in response.aiter_bytes(1024 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        handle.close()
                        destination.unlink(missing_ok=True)
                        raise HTTPException(status_code=413, detail="A story scene is too large to assemble in the prototype.")
                    handle.write(chunk)
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Could not download story scene: {exc}")


def _run_ffmpeg(args: list[str], timeout: int = 300):
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        raise HTTPException(status_code=503, detail="FFmpeg is not available on the NENE AI video-processing runtime.")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Story assembly timed out. The scenes are still available individually.")
    if result.returncode != 0:
        logger.error("FFmpeg failed: %s", result.stderr[-4000:])
        raise HTTPException(status_code=502, detail="NENE AI could not assemble these scene videos. The individual scenes remain available.")
    return result


@app.post("/api/story/assemble")
async def assemble_story(req: StoryAssembleRequest, request: Request):
    await get_authenticated_user_id(request)
    raise HTTPException(status_code=503, detail="Legacy story assembly is disabled. Use the authenticated durable story workflow with paid scene generations.")


@app.get("/api/story-videos/{name}")
async def story_video(name: str):
    if _is_production_environment():
        raise HTTPException(404, "Not found.")
    _cleanup_story_storage()
    safe = Path(name).name
    path = STORY_VIDEO_DIR / safe
    if not path.exists():
        raise HTTPException(status_code=404, detail="Story video not found. Prototype storage is temporary.")
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "public, max-age=3600"})


async def _generate_uncached(req: GenerateRequest, kind: str):
    requested = (req.provider or "auto").lower().strip()
    if requested in {"pixazo", "pixazo-ltx"}:
        return await pixazo_generate(req, kind)
    if requested in {"magic-hour", "magichour", "magic_hour"}:
        return await magic_hour_generate(req, kind)
    if requested in {"ltx", "ltx-direct"}:
        return await ltx_generate(req, kind)
    if requested not in {"auto", "best", ""}:
        raise HTTPException(status_code=400, detail="Unknown provider. Use auto, pixazo, magic-hour, or ltx.")

    if PIXAZO_API_KEY:
        try:
            return await pixazo_generate(req, kind)
        except HTTPException as exc:
            detail = str(exc.detail or "")
            if exc.status_code < 500 and "card_required" not in detail.lower():
                raise
            if "card_required" in detail.lower() and MAGIC_HOUR_API_KEY:
                logger.warning("Pixazo rejected Auto request because this account requires a card; falling back to Magic Hour.")
                fallback_req = GenerateRequest(
                    type=req.type, prompt=req.prompt, model=req.model,
                    resolution="480p", duration=3,
                    aspect_ratio=req.aspect_ratio, camera_motion=req.camera_motion,
                    image_url=req.image_url, image_uri=req.image_uri,
                    audio_url=req.audio_url, provider="magic-hour",
                )
                return await magic_hour_generate(fallback_req, kind)
            raise
    if MAGIC_HOUR_API_KEY:
        return await magic_hour_generate(req, kind)
    if LTX_API_KEY:
        return await ltx_generate(req, kind)
    raise HTTPException(status_code=503, detail="No video provider is configured.")


@app.post("/api/generate")
async def generate(req: GenerateRequest, request: Request, idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")):
    # Retired in every environment: this path bypassed atomic wallet billing.
    await get_authenticated_user_id(request)
    raise HTTPException(status_code=503, detail="Legacy generation is disabled. Use /api/generations with server-side credit reservations, generation ownership, and durable job recovery. Paid credits are required.")


@app.get("/api/generation-availability")
def generation_availability():
    # Configuration state only: not a provider balance or worker health probe.
    from readiness import readiness_snapshot
    checks = readiness_snapshot(production=True)["checks"]
    enabled = os.getenv("NENE_DURABLE_GENERATION_CREATE_ENABLED", "").strip().lower() == "true"
    from provider_routing import provider_status
    from readiness import _valid_media_host_allowlist
    video_providers = provider_status()
    video_available = any(item['available'] for item in video_providers)
    accepting = enabled and video_available and _valid_media_host_allowlist(os.getenv('ALLOWED_MEDIA_HOSTS','')) and all(value for key,value in checks.items() if key!='ltx_provider_configured')
    from provider_routing import story_generation_profile
    story_profile = story_generation_profile()
    ltx_ready = bool(os.getenv("LTX_API_KEY", "").strip()) and os.getenv("NENE_LTX_VIDEO_ENABLED", "true").lower() == "true"
    return {"accepting_requests": accepting, "configuration_only": True,
            "generate_audio_supported": True,
            "story_audio_supported": story_profile is not None,
            "story_selected_scenes_supported": True,
            "story_generation": story_profile,
            "video_durations": {item["id"]: item.get("video_durations", [6, 8, 10]) for item in video_providers if item["available"]},
            "story_lip_sync_supported": False,
            "talking_character_supported": ltx_ready,
            "speech_uploads_supported": bool(speech_assets.ffmpeg_executable()),
            "paid_credits_required": True,
            "message": "Paid video submissions are enabled." if accepting else
            "Paid video generation is not enabled yet. No credits have been charged."}


class CreateGenerationRequest(BaseModel):
    type: str = "text-to-video"
    prompt: str
    provider: str
    model: str = "ltx-2-5-fast"
    resolution: str = "720p"
    duration: int = 6
    project_id: Optional[str] = None
    aspect_ratio: Optional[str] = None
    image_url: Optional[str] = None
    source_image_id: Optional[str] = None
    source_audio_id: Optional[str] = None
    generate_audio: bool = Field(default=True, strict=True)
    credit_limit: Optional[Decimal] = Field(default=None, gt=0, max_digits=14, decimal_places=2, allow_inf_nan=False)


@app.post("/api/generations", status_code=202)
async def create_generation_endpoint(
    req: CreateGenerationRequest,
    request: Request,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    """Queue a generation after server-side pricing and atomic credit reservation."""
    # Keep production closed until a supervised worker and provider reconciliation
    # loop are deployed; otherwise queued jobs could hold credits indefinitely.
    if _is_production_environment() and os.getenv("NENE_DURABLE_GENERATION_CREATE_ENABLED", "").strip().lower() != "true":
        raise HTTPException(status_code=503, detail="Durable generation processing is not enabled yet.")
    await enforce_rate_limit(request, bucket="generation-create", limit=8, window_seconds=60)
    user_id = await get_authenticated_user_id(request)
    if not database_configured():
        raise HTTPException(status_code=503, detail="Durable generation storage is unavailable.")
    if req.type not in {"text-to-video", "image-to-video", "audio-to-video"}:
        raise HTTPException(status_code=400, detail="Unsupported generation type.")
    # Fail closed before wallet reservation when the only durable worker adapter
    # is not configured. A queued job without a provider credential can strand
    # reserved credits and must never be accepted.
    selected_provider=(req.provider or '').strip().lower()
    if selected_provider not in {"ltx","magic-hour"}:
        raise HTTPException(status_code=400, detail="Choose a supported video provider.")
    if req.type == "image-to-video":
        if _is_production_environment():
            if not req.source_image_id or req.image_url:
                raise HTTPException(status_code=400, detail="Image-to-video requires a private source_image_id; public image URLs are not accepted.")
        elif not (req.source_image_id or req.image_url):
            raise HTTPException(status_code=400, detail="Image-to-video requires a source image asset.")
        if req.image_url:
            try:
                _validate_public_media_url(req.image_url)
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(status_code=400, detail="Invalid source image URL.")
    try:
        result = await generation_service.create_reserved_generation(
            user_id,
            idempotency_key or "",
            prompt=req.prompt,
            provider=(req.provider or "").strip().lower(),
            model=req.model,
            resolution=req.resolution,
            duration_seconds=req.duration,
            generation_type=req.type,
            project_id=req.project_id,
            aspect_ratio=req.aspect_ratio,
            image_url=req.image_url,
            source_image_id=req.source_image_id,
            source_audio_id=req.source_audio_id,
            generate_audio=req.generate_audio,
            credit_limit=req.credit_limit,
            ltx_available=bool(os.getenv('LTX_API_KEY', '').strip()) and
            os.getenv('NENE_LTX_VIDEO_ENABLED', 'true').strip().lower() == 'true',
        )
        return result
    except InsufficientCredits as exc:
        raise HTTPException(status_code=402, detail=str(exc))
    except GenerationEngineUnavailable:
        raise HTTPException(status_code=409, detail='generation_engine_unavailable')
    except GenerationPriceChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except GenerationRequestConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=400, detail="No active cost rate is configured for this provider/model/resolution.")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError:
        logger.exception("Durable generation creation failed")
        raise HTTPException(status_code=503, detail="Generation queue is temporarily unavailable.")


@app.get("/api/generations")
async def list_completed_videos(request: Request, include_expired: bool = False):
    await enforce_rate_limit(request, bucket="generation-library", limit=30, window_seconds=60)
    owner = await get_authenticated_user_id(request)
    if not database_configured():
        raise HTTPException(status_code=503, detail="Video library is temporarily unavailable.")
    rows = await database.fetch_all(
        """SELECT id::text, generation_type, LEFT(request->>'prompt', 100) AS title
           FROM generations
           WHERE user_id=%s AND status='succeeded' AND (result->>'removed_from_library') IS DISTINCT FROM 'true'
             AND generation_type IN ('text-to-video','image-to-video','audio-to-video','lip-sync','ai-video-edit')
           ORDER BY updated_at DESC, id DESC LIMIT 50""",
        (owner,),
    )
    recovery = await media_retention.states_for(owner, "video", [r["id"] for r in rows])
    if recovery:
        rows = [{**r, "cloud_expired": True} if recovery.get(r["id"], {}).get("state") in ("deleting", "purged") else r
                for r in rows if include_expired or recovery.get(r["id"], {}).get("state") not in ("deleting", "purged")]
    return JSONResponse({"videos": rows}, headers={"Cache-Control": "private, no-store"})


@app.delete("/api/generations/{generation_id}")
async def remove_finished_video(generation_id: uuid.UUID, request: Request):
    owner = await get_authenticated_user_id(request)
    row = await database.fetch_one(
        """UPDATE generations SET result=COALESCE(result,'{}'::jsonb) || '{"removed_from_library":true}'::jsonb
           WHERE id=%s AND user_id=%s AND status='succeeded' RETURNING id""",
        (str(generation_id), owner),
    )
    if not row:
        raise HTTPException(404, "Finished video not found.")
    return {"removed": True}


@app.get("/api/generations/{generation_id}")
async def get_generation(generation_id: str, request: Request):
    """Authenticated owner-only status polling by NENE's durable generation UUID.

    This endpoint deliberately does not accept a provider name or provider job ID
    from the client and does not return raw provider payloads/media URLs. Provider
    reconciliation and private media delivery remain separate server-side duties.
    """
    await enforce_rate_limit(request, bucket="generation-poll", limit=60, window_seconds=60)
    user_id = await get_authenticated_user_id(request)
    if not database_configured():
        raise HTTPException(status_code=503, detail="Durable generation storage is unavailable.")
    try:
        row = await generation_store.get_owned_generation(user_id, generation_id)
    except RuntimeError:
        raise HTTPException(status_code=503, detail="Durable generation storage is unavailable.")
    if not row:
        # Same response for unknown IDs and another user's IDs prevents ID probing.
        raise HTTPException(status_code=404, detail="Generation not found.")
    return {
        "ok": True,
        "generation": {
            "id": row["id"],
            "project_id": row.get("project_id"),
            "type": row["generation_type"],
            "status": row["status"],
            **({"removed_from_library": True} if row.get("removed_from_library") == "true" else {}),
            "credits_reserved": str(row.get("credits_reserved", "0.00")),
            "credits_charged": str(row.get("credits_charged", "0.00")),
            "error": row.get("error"),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "completed_at": row.get("completed_at"),
        },
    }


@app.get("/api/generations/{generation_id}/media-url")
async def get_generation_media_url(generation_id: str, request: Request):
    """Return a short-lived signed URL for a completed video owned by the caller.

    The bucket stays private. Signed URLs are bearer credentials, so the TTL is
    fixed and short; callers must not log or persist the returned URL.
    """
    await enforce_rate_limit(request, bucket="generation-media-url", limit=20, window_seconds=60)
    user_id = await get_authenticated_user_id(request)
    if not database_configured():
        raise HTTPException(status_code=503, detail="Durable generation storage is unavailable.")
    try:
        parsed_id = str(uuid.UUID(generation_id))
        owner_id = str(uuid.UUID(user_id))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=404, detail="Generation not found.")
    row = await database.fetch_one(
        """SELECT result FROM generations
           WHERE id=%s AND user_id=%s AND status='succeeded'""",
        (parsed_id, owner_id),
    )
    result = row.get("result") if row else None
    object_key = result.get("object_key") if isinstance(result, dict) else None
    if not object_key:
        # Identical response for unknown, non-owned, unfinished, and non-stored jobs.
        raise HTTPException(status_code=404, detail="Completed media not found.")
    await media_retention.require_available(owner_id, "video", parsed_id)
    try:
        from media_storage import create_signed_download_url
        signed_url = await asyncio.to_thread(create_signed_download_url, object_key, 300)
    except Exception:
        logger.exception("Private media signing failed for generation %s", parsed_id)
        raise HTTPException(status_code=503, detail="Video delivery is temporarily unavailable.")
    return {
        "ok": True,
        "generation_id": parsed_id,
        "url": signed_url,
        "expires_in": 300,
        "content_type": "video/mp4",
    }


# At most two bounded recovery reads per web instance. No generation, credit,
# retention or storage mutation occurs here. Existing signed links remain primary.
_media_recovery_slots = asyncio.Semaphore(2)


@app.get("/api/generations/{generation_id}/media-recovery")
async def get_generation_media_recovery(generation_id: str, request: Request):
    await enforce_rate_limit(request, bucket="generation-media-recovery", limit=4, window_seconds=60)
    user_id = await get_authenticated_user_id(request)
    if not database_configured():
        raise HTTPException(503, "Saved video recovery is temporarily unavailable.")
    try:
        parsed_id = str(uuid.UUID(generation_id))
        owner_id = str(uuid.UUID(user_id))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(404, "Completed media not found.")
    row = await database.fetch_one(
        """SELECT result FROM generations
           WHERE id=%s AND user_id=%s AND status='succeeded'""",
        (parsed_id, owner_id),
    )
    result = row.get("result") if row else None
    if not isinstance(result, dict) or result.get("object_key") != f"generations/{parsed_id}/video.mp4":
        raise HTTPException(404, "Completed media not found.")
    await media_retention.require_available(owner_id, "video", parsed_id)
    size = result.get("size_bytes")
    if type(size) is not int or not 12 <= size <= media_storage.RECOVERY_MAX_BYTES:
        raise HTTPException(413, "This video is too large for alternate playback. Try the normal download.")
    if _media_recovery_slots.locked():
        raise HTTPException(503, "Saved video recovery is busy. Please try again.")
    await _media_recovery_slots.acquire()
    async def read_saved_video():
        try:
            return await asyncio.to_thread(media_storage.recover_video_bytes, result["object_key"], size)
        finally:
            _media_recovery_slots.release()
    # Shield the bounded read so a disconnected client cannot release its slot
    # while S3 is still reading bytes on a background thread.
    task = asyncio.create_task(read_saved_video())
    try:
        raw = await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
        raise
    except Exception:
        logger.warning("Saved video recovery failed for generation %s", parsed_id)
        raise HTTPException(503, "Saved video recovery could not load the file. Try again without creating a new video.")
    # Check that the existing retention policy still permits access.
    await media_retention.require_available(owner_id, "video", parsed_id)
    return Response(content=raw, media_type="video/mp4", headers={
        "Cache-Control": "private, no-store", "Content-Disposition": "inline",
        "X-Content-Type-Options": "nosniff",
    })


@app.get("/api/jobs/{job_id}")
async def job(job_id: str, mode: str = "text-to-video", provider: str = ""):
    if _is_production_environment():
        raise HTTPException(status_code=503, detail="Production job polling is disabled until authenticated generation ownership is enforced.")
    kind = mode if mode in {"text-to-video", "image-to-video"} else "text-to-video"
    active = (provider or "").lower().strip()

    # The frontend sends the provider returned by /api/generate. This is important
    # for Auto, because Auto may fall back from Pixazo to Magic Hour before a job
    # is accepted.
    if not active:
        if MAGIC_HOUR_API_KEY:
            active = "magic-hour"
        elif PIXAZO_API_KEY:
            active = "pixazo"
        elif LTX_API_KEY:
            active = "ltx"

    if active in {"magic-hour", "magichour", "magic_hour"}:
        if not MAGIC_HOUR_API_KEY:
            raise HTTPException(status_code=503, detail="MAGIC_HOUR_API_KEY is not configured.")
        async with httpx.AsyncClient(timeout=60) as client:
            try:
                response = await client.get(
                    f"{MAGIC_HOUR_API_BASE_URL}/v1/video-projects/{job_id}",
                    headers=magic_hour_headers(),
                )
            except httpx.HTTPError as exc:
                raise HTTPException(status_code=502, detail=f"Magic Hour connection error: {exc}")
        if response.status_code >= 400:
            raise HTTPException(status_code=response.status_code, detail=response.text)
        data = response.json()
        status = str(data.get("status") or "").lower()
        downloads = data.get("downloads") or []
        data["_nene_status"] = status
        if status in {"complete", "completed"} and downloads:
            first = downloads[0]
            video_url = first.get("url") if isinstance(first, dict) else (first if isinstance(first, str) else None)
            if video_url:
                data["_nene_video_url"] = video_url
                data["video_url"] = video_url
        return data

    if active in {"pixazo", "pixazo-ltx"}:
        if not PIXAZO_API_KEY:
            raise HTTPException(status_code=503, detail="PIXAZO_API_KEY is not configured.")
        endpoint = f"{PIXAZO_API_BASE_URL}/v2/requests/status/{job_id}"
        async with httpx.AsyncClient(timeout=60) as client:
            try:
                r = await client.get(endpoint, headers={"Ocp-Apim-Subscription-Key": PIXAZO_API_KEY})
            except httpx.HTTPError as exc:
                raise HTTPException(status_code=502, detail=f"Pixazo connection error: {exc}")
        if r.status_code >= 400:
            logger.error("Pixazo STATUS HTTP %s job=%s: %s", r.status_code, job_id, r.text[:4000])
            raise HTTPException(status_code=r.status_code, detail=r.text)
        try:
            data = r.json()
        except Exception:
            raise HTTPException(status_code=502, detail="Pixazo returned an invalid status response.")
        status = str(data.get("status") or "").upper()
        error = data.get("error")
        output = data.get("output") or {}
        media = output.get("media_url") if isinstance(output, dict) else None
        data["_nene_status"] = status
        data["_nene_error"] = error
        if isinstance(media, list) and media:
            data["_nene_video_url"] = media[0]
            data["video_url"] = media[0]
        elif isinstance(media, str):
            data["_nene_video_url"] = media
            data["video_url"] = media
        return data

    if active in {"ltx", "ltx-direct"}:
        if not LTX_API_KEY:
            raise HTTPException(status_code=503, detail="LTX_API_KEY is not configured.")
        endpoint = f"{LTX_API_BASE_URL}/v2/{kind}/{job_id}"
        async with httpx.AsyncClient(timeout=60) as client:
            try:
                r = await client.get(endpoint, headers={"Authorization": f"Bearer {LTX_API_KEY}"})
            except httpx.HTTPError as exc:
                raise HTTPException(status_code=502, detail=f"LTX connection error: {exc}")
        if r.status_code >= 400:
            raise HTTPException(status_code=r.status_code, detail=r.text)
        try:
            data = r.json()
        except Exception:
            raise HTTPException(status_code=502, detail="LTX returned an invalid status response.")
        status = str(data.get("status") or "").lower()
        data["_nene_status"] = status
        result = data.get("result") or {}
        if isinstance(result, dict) and result.get("video_url"):
            data["_nene_video_url"] = result.get("video_url")
            data["video_url"] = result.get("video_url")
        return data

    raise HTTPException(status_code=400, detail="Unknown provider. Use pixazo, magic-hour, or ltx.")



