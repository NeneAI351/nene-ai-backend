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
          AND NOT EXISTS (
            -- Exact owner-funded testing purchase cancelled without a refund.
            -- Preserve the original successful payment record and webhook replay guards.
            SELECT 1 FROM credit_ledger cancelled
            JOIN wallet_operations o ON o.user_id=cancelled.user_id AND o.operation_key=cancelled.operation_key
            WHERE p.id='b37c4feb-e118-4cd6-a5e2-17c95074eb71'::uuid AND l.id='50135928-6a00-4720-bc24-66a10652773e'::uuid
              AND p.user_id='59f84afe-8d9c-4cde-9938-c8b5037e6e78'::uuid AND p.credits=400
              AND cancelled.user_id=p.user_id AND cancelled.id='b527073b-396d-4a6d-a6c4-f6a9444b183f'::uuid
              AND cancelled.operation_key='closed-testing:2026-12-29:owner-funded-unused-purchase-reclaim'
              AND cancelled.entry_type='purchased_test_credit_revocation' AND cancelled.amount=-400
              AND o.id='9856756e-a8d4-463a-aaeb-cf64d39cd21c'::uuid AND o.operation_type='purchased_test_credit_revocation' AND o.amount=400
          )
    ), tester AS (
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s
          AND ((l.operation_key='closed-testing:2026-12:two-videos' AND l.amount=284)
            OR (l.operation_key='closed-testing:2026-12-26:three-photo-edits' AND l.amount=90))
          AND o.operation_type='tester_bonus' AND l.entry_type='bonus'
          AND o.amount=l.amount
        UNION ALL
        -- Existing owner-approved video grants. Match immutable ledger IDs and amounts.
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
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
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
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
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.user_id='99744e93-6ef2-44a5-8e87-8f9f1f9ab532'::uuid
          AND l.id='027c1ea4-990b-4253-8941-38db565e33c3'::uuid
          AND l.amount=106 AND l.entry_type='bonus'
          AND l.operation_key='owner-test:2026-12-28:one-six-second-video'
          AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 29: three exact owner-approved tester top-ups.
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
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
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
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
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.user_id='e9e20683-8830-439a-a416-187650950b0f'::uuid
          AND l.id='f78c557e-3b25-4a42-bf99-eaea31b100ad'::uuid AND l.amount=60 AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-29:zion-exact-60-topup'
          AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 29: one exact owner-approved 237-credit Michael top-up.
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.user_id='a0ad8a4a-7f5b-4484-9cb3-755c96f442ea'::uuid
          AND l.id='b0794c37-8988-4191-a9b4-7a877a26b3b1'::uuid AND l.amount=237 AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-29:michael-exact-237-topup'
          AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- Exact owner-approved 20-credit Vision Bee test grant.
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.user_id='869d5164-2067-41cd-99f4-b3fec70f63ed'::uuid
          AND l.id='0c94610f-aaae-4536-a0f7-b64927b91d21'::uuid AND l.amount=20 AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-29:visionbee-exact-20-director'
          AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 29: exact additional owner-approved 177-credit Zion top-up.
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.user_id='e9e20683-8830-439a-a416-187650950b0f'::uuid
          AND l.id='484ad7b3-4f1b-4825-a12a-815bbc599177'::uuid AND l.amount=177 AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-29:zion-exact-177-topup'
          AND o.id='30975129-78e5-42d8-80cc-46fb302f4b52'::uuid AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 29: exact additional owner-approved 30-credit Victor top-up.
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.user_id='c8e18163-061e-4f6f-83b9-10217eccd306'::uuid
          AND l.id='d475105b-6480-4191-a4d5-e76ff1a37db2'::uuid AND l.amount=30 AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-29:victor-exact-30-topup'
          AND o.id='8a7537b0-b834-4191-993a-2871a44d04fa'::uuid AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 29: exact additional owner-approved 30-credit Ezekiel top-up.
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.user_id='a94efe31-ccdc-43b3-ab2c-57986b3065c7'::uuid
          AND l.id='80ddfbe3-ea60-4191-aca9-05c3d617ff62'::uuid AND l.amount=30 AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-29:ezekiel-exact-30-topup'
          AND o.id='dfa59fac-4f68-4b17-9a30-720f936c28bf'::uuid AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 29: exact owner-approved Cedgoddy and Precious testing top-ups.
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        JOIN (VALUES
            ('4939e437-3058-4191-ba21-db6a2cb1cd98'::uuid,'b7983f99-6c54-43e6-abad-a09e66d7cea5'::uuid,237,'ce1829ac-35c6-4f7d-9fba-1ce2fa381660'::uuid),
            ('14e6ab99-d5a7-4ee6-939a-cc40a64b9e67'::uuid,'b56b9b29-79e4-43fd-8057-89617e185571'::uuid,142,'6bc1d3a0-f31f-45b4-b413-60210173f5be'::uuid)
        ) approved(id,owner_id,amount,operation_id) ON approved.id=l.id
          AND approved.owner_id=l.user_id AND approved.amount=l.amount AND approved.operation_id=o.id
        WHERE l.user_id=%s AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-29:cedgoddy-precious-exact-topups'
          AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 29: exact owner-approved 60-credit ijbab124 top-up.
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.user_id='21e2db03-af7d-4c87-9326-3260ca1ee508'::uuid
          AND l.id='80512cf9-3b78-4191-ad8b-0eb710936175'::uuid AND l.amount=60 AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-29:ijbab124-exact-60-topup'
          AND o.id='8593d3c0-7dbe-4989-8e98-4cfab082cb96'::uuid AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 29: exact owner-approved 190-credit EzePaul top-up.
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.user_id='0f67f603-8516-448c-8a69-5be8dd67022f'::uuid
          AND l.id='24506a39-7f7c-4191-9bbb-60220f8283da'::uuid AND l.amount=190 AND l.entry_type='bonus'
          AND l.operation_key='closed-testing:2026-12-29:ezepaul-exact-190-topup'
          AND o.id='6519d216-17e7-4c07-884c-0d2aaf8167d3'::uuid AND o.operation_type='tester_bonus' AND o.amount=l.amount
        UNION ALL
        -- December 30: recognize only the exact owner-approved 142-credit test grant.
        SELECT l.id,l.user_id,l.amount,l.created_at FROM credit_ledger l
        JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.user_id='85ed16c0-8eb4-4d9a-b495-34888a11ce3c'::uuid
          AND l.id='1d4f3d2f-0592-412d-9577-6bde86ce6495'::uuid AND l.amount=142 AND l.entry_type='bonus'
          AND left(l.operation_key,length('closed-testing:2026-12-30:'))='closed-testing:2026-12-30:'
          AND o.id='1f9da46c-bbe3-4a5a-8b9e-457267ff059a'::uuid AND o.operation_type='tester_bonus' AND o.amount=l.amount
    ), revoked_tester AS (
        -- Owner-approved exact unused-credit revocations, paired and immutable.
        -- Suppress only the original grant records reclaimed on Dec 29;
        -- later legitimate testing grants or paid purchases remain eligible.
        SELECT approved.owner_id,approved.grant_id
        FROM (VALUES
            ('59f84afe-8d9c-4cde-9938-c8b5037e6e78'::uuid,'4c75e75e-9291-4579-8497-7dfd4daa5c1a'::uuid,'a2a43ac8-2647-4b27-b8ce-fbad51e08ef0'::uuid,284,'f84a9b94-e6f8-45d0-8133-0745aaaf307e'::uuid),
            ('34a70545-201d-4387-bcaf-f762e60d9775'::uuid,'2e3d9232-688d-4ad6-a7d2-729dc2538671'::uuid,'e426443e-eb82-4309-8344-491e47a5fd51'::uuid,142,'97cef9f4-6d88-46ed-ab68-efc9a865409f'::uuid),
            ('34a70545-201d-4387-bcaf-f762e60d9775'::uuid,'2e3d9232-688d-4ad6-a7d2-729dc2538671'::uuid,'e426443e-eb82-4309-8344-491e47a5fd51'::uuid,142,'92cc41a0-b62e-41ae-b2bd-471bf7bc7a1e'::uuid),
            ('4242e418-dcf3-464b-bc2c-4fb5e12f2e45'::uuid,'c20c5b9d-80c5-4f2b-a244-a6eebe6b95a4'::uuid,'f3d1d076-dd32-4e13-abaa-52f3e183addc'::uuid,284,'97b54fa8-839c-4be5-b187-0bb0e3ef7f6e'::uuid),
            ('ed57561c-b27e-47c6-9d0c-fa45766d1bc8'::uuid,'af30f222-f287-44ff-a262-a38e83badd2a'::uuid,'cc1cf457-c107-41c7-8fd2-26b7373a0ef4'::uuid,284,'59997137-a109-4213-82c7-49bd9474f090'::uuid),
            ('8500835b-e65b-4c95-bdd8-bb8ed440fa99'::uuid,'cff0a203-388a-4bd8-b5b5-30a9b3bc8d2f'::uuid,'8233d83d-7272-407a-baf4-fdba1a08a341'::uuid,284,'9893afed-40bf-420f-ac44-7d5accb94ff0'::uuid)
        ) approved(owner_id,debit_id,operation_id,amount,grant_id)
        JOIN credit_ledger l ON l.id=approved.debit_id AND l.user_id=approved.owner_id
        JOIN wallet_operations o ON o.id=approved.operation_id AND o.user_id=l.user_id AND o.operation_key=l.operation_key
        WHERE l.user_id=%s AND l.operation_key='closed-testing:2026-12-29:never-used-reclaim'
          AND l.entry_type='tester_bonus_revocation' AND l.amount=-approved.amount
          AND o.operation_type='tester_bonus_revocation' AND o.amount=approved.amount
    ), partial_tester_reclaims AS (
        -- Owner-approved partial revocations preserve the 142 already spent
        -- from each 284 grant, while excluding the other 142 permanently.
        SELECT approved.owner_id,approved.grant_id,142::numeric AS amount
        FROM (VALUES
            ('35646eeb-5fab-4b71-8be0-7cb0a41f9654'::uuid,'364224a4-5e7f-4cac-8cb3-40079b5a719c'::uuid,'8a57b67b-090a-4300-a4de-8eef87cd64fd'::uuid,'f0813fb4-ec6b-48b4-ba58-6e16cf4c4a52'::uuid),
            ('d1fa795c-3488-48c5-81fc-5c54ce2d822d'::uuid,'a0999a8f-7b6a-43f9-aa47-813df0323040'::uuid,'59c09caf-8d92-4840-a782-87cd551ab9cf'::uuid,'2e0ca28d-9285-4a5e-b7e3-d1830d387182'::uuid)
        ) approved(owner_id,grant_id,debit_id,operation_id)
        JOIN credit_ledger l ON l.id=approved.debit_id AND l.user_id=approved.owner_id
        JOIN wallet_operations o ON o.id=approved.operation_id AND o.user_id=l.user_id AND o.operation_key=l.operation_key
        WHERE l.operation_key='closed-testing:2026-12-29:wonderful-uche-unused-142-reclaim'
          AND l.entry_type='tester_bonus_revocation' AND l.amount=-142
          AND o.operation_type='tester_bonus_revocation' AND o.amount=142
    ), periods AS (
        SELECT t.user_id,t.created_at,SUM(GREATEST(0,t.amount-COALESCE(partial.amount,0))) AS amount,
               LEAD(created_at) OVER (ORDER BY created_at) AS next_grant
        FROM tester t LEFT JOIN partial_tester_reclaims partial ON partial.owner_id=t.user_id AND partial.grant_id=t.id
        WHERE NOT EXISTS (SELECT 1 FROM revoked_tester v WHERE v.owner_id=t.user_id AND v.grant_id=t.id)
        GROUP BY t.user_id,t.created_at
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
        (user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, list(VIDEO_TYPES + (VOICE_TEST_TYPES if str(user_id) == VOICE_TEST_ACCOUNT else ()))))).fetchall()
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
