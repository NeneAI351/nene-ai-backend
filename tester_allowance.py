"""One capped, explicitly selected video generation per invited app account."""
import os
from decimal import Decimal, InvalidOperation

from pricing import quote

ESTIMATE = Decimal(str(quote("ltx", "ltx-2-5-fast", "720p", 6)["provider_cost_with_risk_buffer_usd"]))


def signed_email(request):
    email = getattr(request.state, "auth_claims", {}).get("email")
    return email if isinstance(email, str) else None


def settings():
    if os.getenv("NENE_TEST_VIDEO_ENABLED") != "true":
        return set(), Decimal(0)
    emails = {email.strip().casefold() for email in os.getenv("NENE_TEST_VIDEO_EMAILS", "").split(",") if email.strip()}
    try:
        cap = Decimal(os.environ.get("NENE_TEST_VIDEO_BUDGET_USD", "0"))
    except InvalidOperation:
        return set(), Decimal(0)
    return (emails, cap) if cap.is_finite() and cap >= ESTIMATE else (set(), Decimal(0))


async def available(conn, owner, email):
    emails, cap = settings()
    if not email or email.casefold() not in emails:
        return False
    row = await (await conn.execute(
        """SELECT COALESCE(SUM(estimated_usd),0) AS allocated,
                  COUNT(*) FILTER (WHERE user_id=%s) AS used FROM tester_video_allowances""", (owner,),
    )).fetchone()
    return row["used"] == 0 and row["allocated"] + ESTIMATE <= cap


async def claim(conn, owner, email, generation_id, estimate):
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('tester-video-allowance',0))")
    if not await available(conn, owner, email):
        raise ValueError("This tester allowance is unavailable or has already been used.")
    await conn.execute(
        """INSERT INTO tester_video_allowances (user_id,generation_id,estimated_usd)
           VALUES (%s,%s,%s)""", (owner, generation_id, estimate),
    )
