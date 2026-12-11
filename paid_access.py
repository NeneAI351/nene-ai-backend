"""Spendable balances, calculated while the caller holds the wallet lock."""
from decimal import Decimal

VIDEO_TYPES = ("text-to-video", "image-to-video", "audio-to-video")


async def spendable_balances(conn, user_id: str, wallet: dict):
    row = await (await conn.execute("""WITH purchases AS (
        SELECT COALESCE(SUM(l.amount),0) AS purchased FROM credit_ledger l
        JOIN payment_orders p ON l.operation_key='payment:' || p.reference AND l.user_id=p.user_id
        WHERE l.user_id=%s AND l.entry_type='purchase' AND l.amount=p.credits
          AND p.mode='live' AND p.status='success'
          AND p.provider_transaction_id IS NOT NULL AND p.paid_at IS NOT NULL
    ), tester AS (
        SELECT l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.operation_key='closed-testing:2026-12:two-videos'
          AND o.operation_type='tester_bonus' AND l.entry_type='bonus'
          AND l.amount=284 AND o.amount=l.amount
    )
    SELECT purchased,COALESCE(t.amount,0) AS granted,
        LEAST(COALESCE(t.amount,0),COALESCE((
            SELECT SUM(r.reserved_remaining+r.total_captured)
            FROM wallet_reservations r JOIN generations g ON g.id=r.generation_id AND g.user_id=r.user_id
            WHERE r.user_id=t.user_id AND g.created_at>=t.created_at
              AND g.generation_type=ANY(%s)
        ),0)) AS used_for_video
    FROM purchases LEFT JOIN tester t ON true""",
        (user_id, user_id, list(VIDEO_TYPES)))).fetchone()
    net_paid = Decimal(row['purchased']) - wallet['lifetime_consumed'] - wallet['reserved_credits']
    cap = wallet['available_credits']
    paid = max(Decimal('0'), min(cap, net_paid + row['used_for_video']))
    video = max(Decimal('0'), min(cap, net_paid + row['granted']))
    return paid, video


async def paid_available(conn, user_id: str, wallet: dict) -> Decimal:
    paid, _ = await spendable_balances(conn, user_id, wallet)
    return paid


async def video_available(conn, user_id: str, wallet: dict) -> Decimal:
    _, video = await spendable_balances(conn, user_id, wallet)
    return video
