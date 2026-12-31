"""Private unified feedback and narrowly scoped, step-up-authenticated owner views.

Existing support reports remain the source of truth. There are no emails,
public media URLs, user-controlled admin flags, wallet actions or code execution.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
import time
import uuid
import warnings
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

import database
from account_agreement_store import require_account_agreement
from account_profile import require_database
from account_privacy import auth_project_matches
from auth import get_authenticated_user_id
from support_feedback_rate_limit import enforce_rate_limit

router = APIRouter(prefix="/api/account", tags=["private-feedback"])
OWNER_ID = "99744e93-6ef2-44a5-8e87-8f9f1f9ab532"
STEP_UP_SECONDS = 600
MAX_IMAGE = 300 * 1024
MAX_BODY = 450 * 1024
Category = Literal["general", "rating", "problem", "suggestion", "credit_recovery", "usage", "abuse"]
Status = Literal["received", "reviewing", "closed"]
CATEGORY_KIND = {"general": "suggestion", "rating": "rating", "problem": "problem",
                 "suggestion": "suggestion", "credit_recovery": "problem", "usage": "problem", "abuse": "abuse"}


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: uuid.UUID
    category: Category
    message: str = Field(min_length=1, max_length=5000)
    rating: int | None = Field(default=None, ge=1, le=5, strict=True)
    screenshot: str | None = Field(default=None, max_length=4 * ((MAX_IMAGE + 2) // 3) + 32)

    @model_validator(mode="after")
    def rating_for_rating(self):
        if self.category == "rating" and self.rating is None:
            raise ValueError("Choose a rating.")
        return self


class StatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Status


class AdminSearch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: Status | None = None
    category: Category | None = None
    q: str = Field(default="",max_length=100)
    page: int = Field(default=0,ge=0,le=1000,strict=True)


async def parse_feedback(request: Request) -> Feedback:
    length = request.headers.get("content-length")
    if length:
        try:
            if int(length) > MAX_BODY:
                raise HTTPException(413, "Feedback is too large.")
        except ValueError:
            raise HTTPException(400, "Invalid feedback request.") from None
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "Feedback is too large.")
        raw.extend(chunk)
    try:
        return Feedback.model_validate_json(raw)
    except (ValidationError, ValueError):
        # Never reflect the input, screenshots, or invalid fields.
        raise HTTPException(422, "Choose a category and enter a message. Attach one JPG, PNG or WebP screenshot if needed.") from None


def clean_screenshot(value: str | None) -> bytes | None:
    if not value:
        return None
    try:
        match = re.fullmatch(r"data:(image/(?:jpeg|png|webp));base64,([A-Za-z0-9+/=]+)", value)
        if not match:
            raise ValueError("Unsupported image")
        data = base64.b64decode(match[2], validate=True)
        if not data or len(data) > MAX_IMAGE:
            raise ValueError("Image too large")
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as source:
                if {"JPEG":"image/jpeg","PNG":"image/png","WEBP":"image/webp"}.get(source.format) != match[1] or source.width * source.height > 3_000_000:
                    raise ValueError("Unsupported image dimensions")
                if getattr(source, "n_frames", 1) != 1:
                    raise ValueError("Animated image")
                image = ImageOps.exif_transpose(source)
                image.thumbnail((1440, 1440))
                # A fresh RGB raster discards EXIF, GPS, ICC, comments and metadata.
                converted = Image.new("RGB", image.size, "white")
                if "A" in image.getbands():
                    converted.paste(image, mask=image.getchannel("A"))
                else:
                    converted.paste(image.convert("RGB"))
                for quality in (85, 72, 60, 45):
                    output = io.BytesIO()
                    converted.save(output, format="JPEG", quality=quality, optimize=True)
                    if output.tell() <= MAX_IMAGE:
                        return output.getvalue()
    except Exception:
        raise HTTPException(422, "Screenshot could not be opened. Choose a smaller JPG, PNG or WebP screenshot.") from None
    raise HTTPException(422, "Screenshot is too large. Choose a smaller image.")


@router.post("/feedback")
async def submit_feedback(request: Request, user_id: str = Depends(get_authenticated_user_id)):
    require_database()
    await enforce_rate_limit(request, user_id=user_id, bucket="feedback-submit", limit=30, window_seconds=60)
    body = await parse_feedback(request)
    fingerprint = hashlib.sha256(json.dumps(body.model_dump(mode="json", exclude={"request_id"}), sort_keys=True).encode()).hexdigest()
    screenshot = await asyncio.to_thread(clean_screenshot, body.screenshot)
    async with database._pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,0))", ("account-lifecycle:" + user_id,))
            state = await (await conn.execute("SELECT status FROM users WHERE id=%s", (user_id,))).fetchone()
            if not state or state["status"] != "active":
                raise HTTPException(403, "This account is no longer active.")
            await require_account_agreement(conn, user_id)
            # Share the original report lock, so the total limit covers both interfaces.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("support:" + user_id,))
            old = await (await conn.execute("SELECT id,fingerprint,status,created_at FROM support_reports WHERE user_id=%s AND request_id=%s",
                                             (user_id, str(body.request_id)))).fetchone()
            if old:
                if old["fingerprint"] != fingerprint:
                    raise HTTPException(409, "This request ID belongs to a different report.")
                return {"report": {k: v for k, v in old.items() if k != "fingerprint"}, "repeated": True, "staff_notification_enabled": False}
            counts = await (await conn.execute("""SELECT count(*) AS total,
                    count(*) FILTER (WHERE screenshot_jpeg IS NOT NULL) AS screenshots
                    FROM support_reports WHERE user_id=%s AND created_at>NOW()-INTERVAL '24 hours'""", (user_id,))).fetchone()
            if counts["total"] >= 20 or (screenshot is not None and counts["screenshots"] >= 5):
                raise HTTPException(429, "Daily feedback or screenshot limit reached. Try again later.", headers={"Retry-After": "3600"})
            row = await (await conn.execute("""INSERT INTO support_reports
                (id,user_id,request_id,fingerprint,kind,message,rating,feedback_category,screenshot_jpeg)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id,status,created_at""",
                (str(uuid.uuid4()), user_id, str(body.request_id), fingerprint, CATEGORY_KIND[body.category], body.message,
                 body.rating, body.category, screenshot))).fetchone()
    return {"report": row, "repeated": False, "staff_notification_enabled": False}


def screenshot_response(raw: bytes | None) -> Response:
    if not raw:
        raise HTTPException(404, "Screenshot not found.")
    return Response(bytes(raw), media_type="image/jpeg",
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                             "Content-Disposition": 'inline; filename="feedback-screenshot.jpg"'})


@router.get("/feedback/{report_id}/screenshot")
async def own_screenshot(report_id: uuid.UUID, request: Request, user_id: str = Depends(get_authenticated_user_id)):
    require_database()
    await enforce_rate_limit(request, user_id=user_id, bucket="feedback-own-screenshot", limit=30, window_seconds=60)
    row = await database.fetch_one("SELECT screenshot_jpeg FROM support_reports WHERE id=%s AND user_id=%s", (str(report_id), user_id))
    return screenshot_response(row["screenshot_jpeg"] if row else None)


def verified_session_id(claims: dict) -> str | None:
    try:
        if claims.get("is_anonymous") is True:
            return None
        return str(uuid.UUID(str(claims.get("session_id"))))
    except (ValueError, TypeError):
        return None


def recent_totp_seconds(claims: dict, now: float | None = None) -> int:
    """Require a signed recent TOTP timestamp; refreshing a token is not step-up."""
    if claims.get("aal") != "aal2":
        return 0
    now = time.time() if now is None else now
    amr = claims.get("amr")
    if not isinstance(amr, list):
        return 0
    times = [entry["timestamp"] for entry in amr if isinstance(entry, dict) and entry.get("method") == "totp"
             and type(entry.get("timestamp")) in (int, float) and 0 <= now - entry["timestamp"] <= STEP_UP_SECONDS]
    return max(0, int(STEP_UP_SECONDS - (now - max(times)))) if times else 0


async def owner_session(conn, request: Request, user_id: str):
    if user_id != OWNER_ID or not auth_project_matches():
        return None
    claims = getattr(request.state, "auth_claims", {})
    sid = verified_session_id(claims)
    if not sid:
        return None
    # The production API role must never receive access to the auth schema.
    # The non-exposed security-barrier view contains ONLY the fixed owner's
    # live verified sessions and four non-secret columns.
    return await (await conn.execute("""SELECT s.factor_id, s.aal
        FROM nene_feedback_private.owner_sessions s JOIN users u ON u.id=s.user_id
        WHERE s.session_id=%s AND s.user_id=%s AND u.status='active'
          AND NOT EXISTS (SELECT 1 FROM privacy_deleted_subjects p WHERE p.subject_digest=%s)""",
        (sid,user_id,hashlib.sha256(user_id.encode()).hexdigest()))).fetchone()


async def pinned_factor(conn, user_id: str):
    # The factor must be explicitly activated out-of-band. No public endpoint
    # may activate or change a factor. Verify that the chosen factor still exists.
    return await (await conn.execute("""SELECT p.factor_id::text FROM support_admin_factors p
        JOIN nene_feedback_private.owner_verified_factors f ON f.factor_id=p.factor_id AND f.user_id=p.user_id
        WHERE p.user_id=%s""", (user_id,))).fetchone()


async def admin_context(conn, request: Request, user_id: str) -> int:
    session = await owner_session(conn, request, user_id)
    if not session:
        raise HTTPException(403, "Admin access is unavailable.")
    pin = await pinned_factor(conn, user_id)
    remaining = recent_totp_seconds(getattr(request.state, "auth_claims", {}))
    if not pin or session["aal"] != "aal2" or session["factor_id"] != pin["factor_id"] or not remaining:
        raise HTTPException(403, "Verify your approved authenticator to open admin feedback.")
    return remaining


@router.get("/support-admin/access")
async def admin_access(request: Request, user_id: str = Depends(get_authenticated_user_id)):
    # No owner ID, role flags, reports, or factor metadata are distributed to other accounts.
    if user_id != OWNER_ID:
        return {"owner": False}
    require_database()
    await enforce_rate_limit(request, user_id=user_id, bucket="support-admin-access", limit=30, window_seconds=60)
    async with database._pool.connection() as conn:
        session = await owner_session(conn, request, user_id)
        if not session:
            return {"owner": False}
        pin = await pinned_factor(conn, user_id)
        if not pin:
            verified = await (await conn.execute("""SELECT count(*) AS n FROM nene_feedback_private.owner_verified_factors
                WHERE user_id=%s""", (user_id,))).fetchone()
            return {"owner": True, "setup": "activation_required" if verified["n"] else "enroll", "unlocked": False}
        remaining = recent_totp_seconds(getattr(request.state, "auth_claims", {}))
        unlocked = bool(remaining and session["aal"] == "aal2" and session["factor_id"] == pin["factor_id"])
        return {"owner": True, "setup": "ready", "factor_id": pin["factor_id"],
                "unlocked": unlocked, "remaining_seconds": remaining if unlocked else 0}


async def audit(conn, user_id: str, action: str, report_id: str | None = None):
    await conn.execute("INSERT INTO support_admin_audit(id,admin_id,report_id,action) VALUES(%s,%s,%s,%s)",
                       (str(uuid.uuid4()), user_id, report_id, action))


PROJECTION = """id, COALESCE(feedback_category,kind) AS category, rating,status,created_at,
                screenshot_jpeg IS NOT NULL AS has_screenshot"""


@router.get("/support-admin/analytics")
async def admin_analytics(request: Request, response: Response,
                          period: Literal["7d", "30d"] = "7d",
                          user_id: str = Depends(get_authenticated_user_id)):
    """Aggregate operational records only; never expose account/transaction details."""
    if user_id != OWNER_ID:
        raise HTTPException(403, "Admin access is unavailable.")
    require_database()
    # Share the existing durable admin-list budget. No analytics telemetry,
    # new schema, roles, RLS grants, or unauthenticated routes are introduced.
    await enforce_rate_limit(request, user_id=user_id, bucket="support-admin-list", limit=30, window_seconds=60)
    from owner_analytics import read_owner_analytics
    try:
        async with database._pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("SET TRANSACTION READ ONLY")
                await conn.execute("SET LOCAL statement_timeout = '3000ms'")
                await admin_context(conn, request, user_id)
                snapshot = await read_owner_analytics(conn, 7 if period == "7d" else 30)
                # Recheck the existing step-up verification before disclosure.
                remaining = await admin_context(conn, request, user_id)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Private analytics is temporarily unavailable. Try again later.") from None
    response.headers["Cache-Control"] = "private, no-store"
    return {"analytics": snapshot,"remaining_seconds": remaining}


@router.post("/support-admin/reports/search")
async def list_admin_reports(request: Request, body: AdminSearch, user_id: str = Depends(get_authenticated_user_id)):
    # Search terms stay in the request body rather than URLs and access logs.
    status,category,q,page=body.status,body.category,body.q,body.page
    require_database()
    if user_id != OWNER_ID:
        raise HTTPException(403, "Admin access is unavailable.")
    await enforce_rate_limit(request, user_id=user_id, bucket="support-admin-list", limit=30, window_seconds=60)
    async with database._pool.connection() as conn:
        async with conn.transaction():
            remaining = await admin_context(conn, request, user_id)
            counts = await (await conn.execute("SELECT status,count(*) AS n FROM support_reports GROUP BY status")).fetchall()
            rows = await (await conn.execute(f"""SELECT {PROJECTION}, left(message,250) AS preview
                FROM support_reports WHERE (%s::text IS NULL OR status=%s)
                AND (%s::text IS NULL OR COALESCE(feedback_category,kind)=%s)
                AND (%s='' OR strpos(lower(message),lower(%s))>0 OR strpos(id::text,lower(%s))>0)
                ORDER BY created_at DESC,id DESC LIMIT 51 OFFSET %s""",
                (status,status,category,category,q,q,q,page*50))).fetchall()
            await audit(conn, user_id, "list")
    return {"reports": rows[:50], "has_more": len(rows)>50, "counts": {r["status"]:r["n"] for r in counts},
            "remaining_seconds": remaining}


@router.get("/support-admin/reports/{report_id}")
async def admin_detail(report_id: uuid.UUID, request: Request, user_id: str = Depends(get_authenticated_user_id)):
    require_database()
    if user_id != OWNER_ID:
        raise HTTPException(403, "Admin access is unavailable.")
    await enforce_rate_limit(request, user_id=user_id, bucket="support-admin-detail", limit=60, window_seconds=60)
    async with database._pool.connection() as conn:
        async with conn.transaction():
            remaining = await admin_context(conn, request, user_id)
            row = await (await conn.execute(f"SELECT {PROJECTION},message FROM support_reports WHERE id=%s", (str(report_id),))).fetchone()
            if not row:
                raise HTTPException(404, "Report not found.")
            await audit(conn,user_id,"detail",str(report_id))
    return {"report":row,"remaining_seconds":remaining}


@router.get("/support-admin/reports/{report_id}/screenshot")
async def admin_screenshot(report_id: uuid.UUID, request: Request, user_id: str = Depends(get_authenticated_user_id)):
    require_database()
    if user_id != OWNER_ID:
        raise HTTPException(403, "Admin access is unavailable.")
    await enforce_rate_limit(request, user_id=user_id, bucket="support-admin-screenshot", limit=30, window_seconds=60)
    async with database._pool.connection() as conn:
        async with conn.transaction():
            await admin_context(conn, request, user_id)
            row = await (await conn.execute("SELECT screenshot_jpeg FROM support_reports WHERE id=%s", (str(report_id),))).fetchone()
            if not row or not row["screenshot_jpeg"]:
                raise HTTPException(404, "Screenshot not found.")
            await audit(conn,user_id,"screenshot",str(report_id))
    return screenshot_response(row["screenshot_jpeg"])


@router.patch("/support-admin/reports/{report_id}")
async def admin_status(report_id: uuid.UUID, body: StatusUpdate, request: Request, user_id: str = Depends(get_authenticated_user_id)):
    require_database()
    if user_id != OWNER_ID:
        raise HTTPException(403, "Admin access is unavailable.")
    await enforce_rate_limit(request, user_id=user_id, bucket="support-admin-status", limit=30, window_seconds=60)
    async with database._pool.connection() as conn:
        async with conn.transaction():
            remaining = await admin_context(conn, request, user_id)
            row = await (await conn.execute("UPDATE support_reports SET status=%s WHERE id=%s RETURNING id,status",
                                            (body.status,str(report_id)))).fetchone()
            if not row:
                raise HTTPException(404, "Report not found.")
            await audit(conn,user_id,"status",str(report_id))
    return {"report":row,"remaining_seconds":remaining}
