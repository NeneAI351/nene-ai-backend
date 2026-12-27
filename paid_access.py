"""Spendable balances, calculated while the caller holds the wallet lock."""
from decimal import Decimal

EDIT_PRICE = Decimal("30")

VIDEO_TYPES = ("text-to-video", "image-to-video", "audio-to-video")


VOICE_TEST_ACCOUNT = "99744e93-6ef2-44a5-8e87-8f9f1f9ab532"
VOICE_TEST_TYPES = ("text-to-speech", "lip-sync")


async def spendable_balances(conn, user_id: str, wallet: dict):
    rows = await (await conn.execute("""WITH purchases AS (
        SELECT COALESCE(SUM(l.amount),0) AS purchased FROM credit_ledger l
        JOIN payment_orders p ON l.operation_key='payment:' || p.reference AND l.user_id=p.user_id
        WHERE l.user_id=%s AND l.entry_type='purchase' AND l.amount=p.credits
          AND p.mode='live' AND p.status='success'
          AND p.provider_transaction_id IS NOT NULL AND p.paid_at IS NOT NULL
    ), tester AS (
        SELECT l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s
          AND ((l.operation_key='closed-testing:2026-12:two-videos' AND l.amount=284)
            OR (l.operation_key='closed-testing:2026-12-26:three-photo-edits' AND l.amount=90))
          AND o.operation_type='tester_bonus' AND l.entry_type='bonus'
          AND o.amount=l.amount
        UNION ALL
        -- Existing owner-approved video grants. Match immutable ledger IDs and amounts.
        SELECT l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN (VALUES
            ('e84caaef-b47d-4f45-ab3a-03077a60807e'::uuid,400),
            ('e5d86cfa-b832-45d5-8896-99efaa7ae708'::uuid,500),
            ('b17d2c84-8988-4dcc-9ffa-312ad7977814'::uuid,600),
            ('b55956b9-ba1f-41bf-aff5-57da513661f5'::uuid,500),
            ('45dab05c-16b7-44d6-a4b5-462fb713c755'::uuid,500)
        ) approved(id,amount) ON approved.id=l.id AND approved.amount=l.amount
        WHERE l.user_id=%s AND l.entry_type='bonus'
    ), periods AS (
        SELECT user_id,created_at,SUM(amount) AS amount,
               LEAD(created_at) OVER (ORDER BY created_at) AS next_grant
        FROM tester GROUP BY user_id,created_at
    )
    SELECT purchased,COALESCE(t.amount,0) AS granted,
        COALESCE((
            SELECT SUM(r.reserved_remaining+r.total_captured)
            FROM wallet_reservations r JOIN generations g ON g.id=r.generation_id AND g.user_id=r.user_id
            WHERE r.user_id=t.user_id AND g.created_at>=t.created_at
              AND (t.next_grant IS NULL OR g.created_at<t.next_grant)
              AND g.generation_type=ANY(%s)
        ),0) + COALESCE((
            SELECT SUM(-l.amount) FROM credit_ledger l
            WHERE l.user_id=t.user_id AND l.created_at>=t.created_at
              AND (t.next_grant IS NULL OR l.created_at<t.next_grant)
              AND l.entry_type IN ('editor_export_charge','photo_design_charge')
              AND l.metadata->>'tester_eligible'='true' AND l.amount<0
        ),0) AS eligible_usage
    FROM purchases LEFT JOIN periods t ON true ORDER BY t.created_at""",
        (user_id, user_id, user_id, list(VIDEO_TYPES + (VOICE_TEST_TYPES if str(user_id) == VOICE_TEST_ACCOUNT else ()))))).fetchall()
    granted = used_for_video = Decimal('0')
    for period in rows:
        granted += period['granted']
        used_for_video = min(granted, used_for_video + period['eligible_usage'])
    net_paid = Decimal(rows[0]['purchased']) - wallet['lifetime_consumed'] - wallet['reserved_credits']
    cap = wallet['available_credits']
    paid = max(Decimal('0'), min(cap, net_paid + used_for_video))
    video = max(Decimal('0'), min(cap, net_paid + granted))
    return paid, video


async def paid_available(conn, user_id: str, wallet: dict) -> Decimal:
    paid, _ = await spendable_balances(conn, user_id, wallet)
    return paid


async def video_available(conn, user_id: str, wallet: dict) -> Decimal:
    _, video = await spendable_balances(conn, user_id, wallet)
    return video
