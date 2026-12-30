"""Targeted production defenses, without changing prices or generation contracts."""
import os
import time
import asyncio
import uuid

from fastapi import HTTPException, Request
from starlette.responses import JSONResponse

import database

def hosted():
    configured = os.getenv("NENE_ENV", "").strip().lower()
    return configured in {"production", "staging"} if configured else bool(
        os.getenv("RENDER_SERVICE_ID") or os.getenv("K_SERVICE") or os.getenv("FLY_APP_NAME"))

async def require_active_session(request: Request, owner: str):
    """Only verified JWT claims supplied by auth.py may reach this lookup."""
    if not hosted():
        return
    claims = request.state.auth_claims
    try:
        session = str(uuid.UUID(str(claims.get("session_id", ""))))
    except (ValueError, TypeError):
        raise HTTPException(401, "Your sign-in session is no longer valid. Please sign in again.")
    try:
        async with database._pool.connection() as conn:
            async with conn.transaction():
                # Transaction-local identity is derived only from the verified token.
                await conn.execute("SELECT set_config('request.jwt.claim.sub', %s, true)", (owner,))
                row = await (await conn.execute(
                    "SELECT nene_security_private.session_is_active(%s::uuid) AS active", (session,)
                )).fetchone()
    except Exception:
        raise HTTPException(503, "NENE AI could not verify your active session. Please retry.") from None
    if not row or row["active"] is not True:
        raise HTTPException(401, "Your sign-in session is no longer valid. Please sign in again.")

def require_recent_auth(request: Request):
    if not hosted():
        return
    # 'iat' changes on refresh, so use only the signed authentication method time.
    amr = request.state.auth_claims.get("amr", [])
    now = time.time()
    if isinstance(amr, list) and any(
        isinstance(method, dict)
        and method.get("method") in {"password", "otp", "recovery", "totp", "oauth"}
        and type(method.get("timestamp")) in {int, float}
        and -30 <= now - method["timestamp"] <= 600
        for method in amr
    ):
        return
    raise HTTPException(403, "For your security, sign in again before deleting your account or downloading your records. Then retry.")

# Routes deliberately bounded separately. Leave multipart editing and other
# media delivery contracts unchanged.
LIMITS = {
    "/api/payments/checkout": 16 * 1024,
    "/api/payments/verify": 16 * 1024,
    "/api/payments/webhook": 1024 * 1024,
    "/api/generations": 128 * 1024,
    "/api/ai-video-edit/source": 33 * 1024 * 1024,
    "/api/ai-video-edit/generations": 16 * 1024,
    "/api/image-upload": 10 * 1024 * 1024,
    "/api/speech-assets": 13 * 1024 * 1024,
    "/api/account/feedback": 512 * 1024,
    "/api/account/profile": 768 * 1024,
    "/api/privacy/account-deletion": 16 * 1024,
    "/api/pricing/quote": 16 * 1024,
}

class RequestBodyLimit:
    """Bound the bytes before FastAPI parses JSON, also for chunked requests."""
    def __init__(self, app):
        self.app = app
        # Only the new video-upload route can use this large request budget.
        # Bound concurrent parsing/decoding on each API instance without
        # changing limits, queues or requests for any other creator.
        self.video_edit_upload = asyncio.Semaphore(1)

    async def __call__(self, scope, receive, send):
        if (scope.get("type")=="http" and scope.get("method")=="POST"
                and scope.get("path","").rstrip("/") == "/api/ai-video-edit/source"):
            if self.video_edit_upload.locked():
                return await JSONResponse({"detail":"Video upload is busy. Try again shortly."},status_code=429)(scope,receive,send)
            async with self.video_edit_upload:
                return await self._bounded(scope,receive,send)
        return await self._bounded(scope,receive,send)

    async def _bounded(self, scope, receive, send):
        limit = LIMITS.get(scope.get("path", "").rstrip("/"))
        if scope["type"] != "http" or scope.get("method") not in {"POST", "PUT", "PATCH"} or limit is None:
            return await self.app(scope, receive, send)
        lengths = [value for key, value in scope.get("headers", []) if key.lower() == b"content-length"]
        if len(lengths) > 1 or (lengths and (not lengths[0].isdigit() or len(lengths[0]) > 12)):
            return await JSONResponse({"detail":"Invalid request length."}, status_code=400)(scope, receive, send)
        if lengths and int(lengths[0]) > limit:
            return await JSONResponse({"detail":"Request is too large."}, status_code=413)(scope, receive, send)
        body = bytearray()
        while True:
            chunk = await receive()
            if chunk["type"] == "http.disconnect":
                return
            if chunk["type"] != "http.request":
                continue
            piece = chunk.get("body", b"")
            if len(body) + len(piece) > limit:
                return await JSONResponse({"detail":"Request is too large."}, status_code=413)(scope, receive, send)
            body.extend(piece)
            if not chunk.get("more_body"):
                break
        first = True
        async def replay():
            nonlocal first
            if first:
                first = False
                return {"type":"http.request","body":bytes(body),"more_body":False}
            return await receive()
        return await self.app(scope, replay, send)
