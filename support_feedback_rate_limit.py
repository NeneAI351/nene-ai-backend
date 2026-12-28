"""Shared, durable abuse protection for private feedback and admin routes only.

The database is already required for these routes. Bound atomic counters by
both the verified account and the existing privacy-preserving network hash.
Never fall back to an in-memory counter or skip a check when storage fails.
"""
from __future__ import annotations

import hashlib
import logging
from fastapi import HTTPException, Request
import database
from rate_limits import _client_fingerprint

logger = logging.getLogger("nene-ai.security")
BUCKETS = frozenset({
    "feedback-submit", "feedback-own-screenshot", "support-admin-access",
    "support-admin-list", "support-admin-detail", "support-admin-screenshot", "support-admin-status",
    "payment-checkout", "payment-verify",
})

_COUNTER_SQL = """INSERT INTO support_rate_limits(bucket,scope_key,hits,expires_at)
    VALUES(%s,%s,1,statement_timestamp()+(%s * INTERVAL '1 second'))
    ON CONFLICT(bucket,scope_key) DO UPDATE SET
      hits=CASE WHEN support_rate_limits.expires_at<=statement_timestamp() THEN 1
                ELSE LEAST(support_rate_limits.hits+1,%s) END,
      expires_at=CASE WHEN support_rate_limits.expires_at<=statement_timestamp()
                      THEN EXCLUDED.expires_at ELSE support_rate_limits.expires_at END
    RETURNING hits,GREATEST(1,CEIL(EXTRACT(EPOCH FROM expires_at-statement_timestamp())))::integer AS retry_after"""
_CLEANUP_SQL = """DELETE FROM support_rate_limits WHERE (bucket,scope_key) IN
    (SELECT bucket,scope_key FROM support_rate_limits
     WHERE expires_at<statement_timestamp()-INTERVAL '5 minutes'
     ORDER BY expires_at LIMIT 50 FOR UPDATE SKIP LOCKED)"""


async def enforce_rate_limit(request: Request, *, user_id: str, bucket: str, limit: int, window_seconds: int, network_limit: int | None = None) -> None:
    network_limit = limit if network_limit is None else network_limit
    if not 1 <= network_limit <= 1000:
        raise ValueError("Invalid network abuse-protection configuration.")
    if bucket not in BUCKETS or not 1 <= limit <= 1000 or not 1 <= window_seconds <= 3600:
        raise ValueError("Invalid abuse-protection configuration.")
    unavailable = "Payment abuse protection is temporarily unavailable." if bucket.startswith("payment-") else "Feedback abuse protection is temporarily unavailable."
    if database._pool is None:
        raise HTTPException(503, unavailable)
    # Hash verified identity and the network independently; no raw addresses
    # or user IDs are retained in the ephemeral rate-limit table.
    account_key = "account:" + hashlib.sha256(user_id.encode()).hexdigest()
    network_key = "network:" + _client_fingerprint(request)
    try:
        async with database._pool.connection() as conn:
            async with conn.transaction():
                # Consistent key order prevents lock inversions between requests.
                results = []
                for key, cap in ((account_key,limit),(network_key,network_limit)):
                    row = await (await conn.execute(_COUNTER_SQL, (bucket,key,window_seconds,cap+1))).fetchone()
                    if row is None:
                        raise RuntimeError("Rate limit counter unavailable")
                    results.append((row,cap))
                await conn.execute(_CLEANUP_SQL)
    except HTTPException:
        raise
    except Exception:
        logger.warning("Feedback rate-limit database unavailable for bucket=%s", bucket)
        raise HTTPException(503, unavailable) from None
    # The transaction committed the counters before a denial is returned.
    blocked = [r["retry_after"] for r,cap in results if r["hits"] > cap]
    if blocked:
        raise HTTPException(429, "Too many requests. Please wait before trying again.",
                            headers={"Retry-After": str(max(blocked))})
