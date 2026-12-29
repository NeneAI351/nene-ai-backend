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
        UNION ALL
        -- December 28: exact owner-approved top-ups for one six-second video each.
        -- Match immutable ledger ID, amount, campaign, and paired wallet operation.
        SELECT l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        JOIN (VALUES
            ('50fe4df5-07d1-40e0-8384-34acb96bd4f0'::uuid,142),
            ('d73e5262-da4f-483b-b121-a0e88700ae44'::uuid,142),
            ('70c1d437-7a82-49fc-8bfb-fefaae470b69'::uuid,142),
            ('e2f68cd4-8ef2-4eba-8358-d07fe5a77718'::uuid,142),
            ('53788f49-5087-4049-8e56-c86d392dd5e9'::uuid,112),
            ('01740469-8f5c-49e7-a9bf-b5582e40c16c'::uuid,112),
            ('a1b14856-59bf-42de-bfdb-63029425baf2'::uuid,112),
            ('ee5867c7-db54-477e-a8fa-7c48f6803b68'::uuid,112),
            ('8e121d10-ee81-483b-b589-74cc027c36b7'::uuid,82),
            ('12d932a0-c2e1-455d-8c53-d926efbd04c2'::uuid,82),
            ('118e957b-e975-4766-8af3-1b27eee725aa'::uuid,82),
            ('3e538794-6b25-40c9-84ee-adf0d643c5fd'::uuid,82),
            ('92cc41a0-b62e-41ae-b2bd-471bf7bc7a1e'::uuid,52),
            ('553891a2-b814-486a-b5b5-1593619ca4c5'::uuid,52),
            ('09451fe0-699a-4ede-8fdd-5baba2424aab'::uuid,52),
            ('4a7cdc74-7a35-4a4a-ba72-af64b5b8e4fa'::uuid,60)
        ) approved(id,amount) ON approved.id=l.id AND approved.amount=l.amount
        WHERE l.user_id=%s AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-28:one-six-second-video'
          AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 28: owner-approved one-time 106-credit top-up, owner account only.
        SELECT l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.user_id='99744e93-6ef2-44a5-8e87-8f9f1f9ab532'::uuid
          AND l.id='027c1ea4-990b-4253-8941-38db565e33c3'::uuid
          AND l.amount=106 AND l.entry_type='bonus'
          AND l.operation_key='owner-test:2026-12-28:one-six-second-video'
          AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 29: three exact owner-approved tester top-ups.
        SELECT l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        JOIN (VALUES
            ('9cd1258b-e84e-482d-9756-e54c44a75242'::uuid,'85ed16c0-8eb4-4d9a-b495-34888a11ce3c'::uuid,142),
            ('57d4b599-a51f-46b5-b4ce-2ddb4228f8f9'::uuid,'1c2286ed-64bb-4049-a073-828d341cd831'::uuid,710),
            ('4f68332c-6321-4c21-8625-0338fcf0a778'::uuid,'a94efe31-ccdc-43b3-ab2c-57986b3065c7'::uuid,60)
        ) approved(id,owner_id,amount) ON approved.id=l.id
          AND approved.owner_id=l.user_id AND approved.amount=l.amount
        WHERE l.user_id=%s AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-29:three-exact-topups'
          AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 29: two additional exact owner-approved tester top-ups.
        SELECT l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        JOIN (VALUES
            ('a0289fe8-b869-4155-a866-e00dcf0aa4e0'::uuid,'14bbe3c9-b18b-4557-870f-d493316d68ae'::uuid,60),
            ('7175cf2f-eef4-4848-9b2a-8ddde1d97287'::uuid,'869d5164-2067-41cd-99f4-b3fec70f63ed'::uuid,142)
        ) approved(id,owner_id,amount) ON approved.id=l.id
          AND approved.owner_id=l.user_id AND approved.amount=l.amount
        WHERE l.user_id=%s AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-29:miracle-visionbee-topups'
          AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 29: one exact owner-approved 60-credit Zion top-up.
        SELECT l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.user_id='e9e20683-8830-439a-a416-187650950b0f'::uuid
          AND l.id='f78c557e-3b25-4a42-bf99-eaea31b100ad'::uuid AND l.amount=60 AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-29:zion-exact-60-topup'
          AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 29: one exact owner-approved 237-credit Michael top-up.
        SELECT l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.user_id='a0ad8a4a-7f5b-4484-9cb3-755c96f442ea'::uuid
          AND l.id='b0794c37-8988-4191-a9b4-7a877a26b3b1'::uuid AND l.amount=237 AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-29:michael-exact-237-topup'
          AND o.operation_type='tester_bonus' AND o.amount=l.amount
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
        (user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, list(VIDEO_TYPES + (VOICE_TEST_TYPES if str(user_id) == VOICE_TEST_ACCOUNT else ()))))).fetchall()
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
