"""Spendable balances, calculated while the caller holds the wallet lock."""
from decimal import Decimal
from hashlib import sha256

EDIT_PRICE = Decimal("30")

VIDEO_TYPES = ("text-to-video", "image-to-video", "audio-to-video")


VOICE_TEST_ACCOUNT = "99744e93-6ef2-44a5-8e87-8f9f1f9ab532"
VOICE_TEST_TYPES = ("text-to-speech", "lip-sync")


# Exact, owner-approved, one-time AI Video Edit grants. The grant is not a purchase
# and is edit-only except for a separately approved shared grant. Only the paired immutable receipts activate it.
AI_EDIT_TEST_GRANTS = {
    '5ca72aaf-cb3d-4ae3-bc9d-4ca5eaad01fd': ('795e53ef-adf5-413c-9f66-1f83b8fa4ed7', '5f410f5f-a5a3-4b20-9991-7aa61516f315'),
    'b7983f99-6c54-43e6-abad-a09e66d7cea5': ('8bf484a0-5b0b-48da-9b54-fdc58d03abad', '187b34ba-e271-4997-9cc0-139f2e19e42a'),
    '85ed16c0-8eb4-4d9a-b495-34888a11ce3c': ('69c5694e-b527-4d37-b4c7-a66c2b4e9a66', '08b50dcc-48c1-4b04-9dc1-130721667102'),
    '3a1b1ef4-aeb6-4e95-baec-aab1d400a414': ('033b1861-1882-4e0f-a8e8-f222066c87d6', 'f34baa1f-c8d5-4e80-a7e8-f6070be3ba20'),
    '0f67f603-8516-448c-8a69-5be8dd67022f': ('d7a743e6-3ebd-40ae-abec-539837189c0d', '2af08e46-6161-422d-9a65-aebac7b543e8'),
    '701ebf50-d91d-4e0f-b591-f2adacb60c55': ('fe607940-93dc-40e1-b95a-063fa839e3f8', '1b6ebaba-c960-40d5-b84f-e75220584b92'),
    'a588a29c-a657-41de-ad48-6cf60ec093c0': ('83d39783-c866-4ff6-add1-7b2c30aff855', 'd01acdd5-bd53-4604-805c-fc12da98f959'),
    '21e2db03-af7d-4c87-9326-3260ca1ee508': ('33a6cbb7-ea64-404f-9af9-de6130b353d2', 'a1ca2161-1b66-4947-b088-cbdcdad9ae1b'),
    '7afcc81f-05d7-4723-abc1-dec2da32877f': ('1b6cd3d1-de4d-4ceb-b1d6-c7039147cdc9', 'f06d7034-36db-4fca-ad4b-a6be8fdafd9e'),
    'a94efe31-ccdc-43b3-ab2c-57986b3065c7': ('a7c5f531-3793-4b91-aee7-86cc002c9392', 'edf10a6f-9439-4225-8efa-d686373433eb'),
    '1c2286ed-64bb-4049-a073-828d341cd831': ('a4e96dd8-c36f-41e1-a697-b8fb32483412', 'db2a0f5d-4198-4d72-a7bc-e3f3e79e2fc0'),
    'a0ad8a4a-7f5b-4484-9cb3-755c96f442ea': ('c211e6eb-e05c-4dfb-a7e2-04993d35aaeb', 'f6463d6f-a245-43ef-9b8f-af2eefbb5da0'),
    '14bbe3c9-b18b-4557-870f-d493316d68ae': ('49dbef8e-a94d-4ed7-8560-a3db751a7d70', '6965e38a-ce0e-45a3-ac06-5f6663e27eac'),
    '6ef0a863-3e6d-4272-a6e7-f8d16e32b316': ('24e69e28-7739-4eaf-98d7-2df1feb95b8d', '07478024-a0dd-4a00-976f-c8f8d6cec499'),
    'b56b9b29-79e4-43fd-8057-89617e185571': ('ab9e6d29-ab25-4f29-9652-f997bce747c4', 'f6f4f288-695f-4e94-9b84-33a77061a08f'),
    'c8e18163-061e-4f6f-83b9-10217eccd306': ('f481e1b6-c3b9-4c80-907b-9ae134355bd5', 'a2f75236-020a-4104-9409-042bde82182b'),
    '869d5164-2067-41cd-99f4-b3fec70f63ed': ('96b7e716-e64c-4c99-839e-a6ecd1b4afa9', 'a6290bf5-276d-4aaf-82ad-868abd4de07e'),
    'e9e20683-8830-439a-a416-187650950b0f': ('eaec401f-e114-4e9e-8da6-ce03711e27ad', '90ad8546-26dd-4660-8aa0-ca270e86cb50'),
}
AI_EDIT_TEST_KEY = 'closed-testing:2026-12-30:ai-video-edit:142'
AI_EDIT_TEST_AMOUNT = Decimal('142')

# Owner separately approved these exact existing edit grants for all creation tools.
# Each had 142 unused edit credits and zero reserved at approval. Count all subsequent
# consumption/reservations against each single allowance; never treat a grant
# as a purchase or extend eligibility to another grant or account.
SHARED_EDIT_GRANT_BASELINES = {
    'b7983f99-6c54-43e6-abad-a09e66d7cea5': Decimal('409'),
    'e9e20683-8830-439a-a416-187650950b0f': Decimal('469'),
    'a94efe31-ccdc-43b3-ab2c-57986b3065c7': Decimal('546'),
}



# Dec 31: the owner approved the exact 30 remaining older tester credits
# for Ezekiel's current shared allowance. Bind this to the five original
# immutable receipts (576 total; 546 consumed before the 142 grant).
# This changes eligibility only, not the wallet, purchases, or grant amount.
SHARED_EXISTING_OLDER_RECEIPTS = {
    'a94efe31-ccdc-43b3-ab2c-57986b3065c7': (
        ('edc319c5-5bd3-4c03-a22a-97df7cc901b8','e3d4292c-61fa-433d-92e5-6344c27bbe15',284),
        ('887ddcf3-728d-4bf3-9191-01a81f057ecc','1a979d8f-6c91-4453-8808-b06f9b1c9f39',90),
        ('53788f49-5087-4049-8e56-c86d392dd5e9','3426f8b6-a72f-4078-8204-4073b66d574e',112),
        ('4f68332c-6321-4c21-8625-0338fcf0a778','87b3bf4c-c6fa-4fdb-97df-5616336d709c',60),
        ('80ddfbe3-ea60-4191-aca9-05c3d617ff62','dfa59fac-4f68-4b17-9a30-720f936c28bf',30),
    ),
}


async def shared_existing_older_budget(conn, user_id, baseline):
    receipts = SHARED_EXISTING_OLDER_RECEIPTS.get(str(user_id))
    if not receipts:
        return Decimal('0')
    ledger_ids, operation_ids, amounts = zip(*receipts)
    current_grant_id = AI_EDIT_TEST_GRANTS[str(user_id)][0]
    verified = await (await conn.execute("""
        SELECT COUNT(*) AS n, COALESCE(SUM(l.amount),0) AS total
        FROM unnest(%s::uuid[],%s::uuid[],%s::numeric[]) AS approved(ledger_id,operation_id,amount)
        JOIN credit_ledger l ON l.id=approved.ledger_id AND l.amount=approved.amount
        JOIN wallet_operations o ON o.user_id=l.user_id AND o.operation_key=l.operation_key
          AND o.id=approved.operation_id AND o.amount=l.amount
        JOIN credit_ledger current_grant ON current_grant.id=%s AND current_grant.user_id=l.user_id
        WHERE l.user_id=%s AND l.entry_type='bonus' AND o.operation_type='tester_bonus'
          AND l.created_at<current_grant.created_at
        """,(list(ledger_ids),list(operation_ids),list(amounts),current_grant_id,user_id))).fetchone()
    if verified['n'] != len(receipts) or Decimal(verified['total']) != sum(amounts):
        return Decimal('0')
    return max(Decimal('0'), min(Decimal('30'), Decimal(verified['total'])-baseline))


async def ai_edit_test_budget(conn, user_id: str):
    approved = AI_EDIT_TEST_GRANTS.get(str(user_id))
    if not approved:
        return Decimal('0'), Decimal('0')
    grant = await (await conn.execute("""SELECT l.amount,
        COALESCE((SELECT SUM(r.reserved_remaining+r.total_captured)
          FROM wallet_reservations r JOIN generations g
          ON g.id=r.generation_id AND g.user_id=r.user_id
          WHERE r.user_id=l.user_id AND g.generation_type='ai-video-edit'
            AND g.created_at>=l.created_at),0) AS used
        FROM credit_ledger l JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.id=%s AND o.id=%s
          AND l.operation_key=%s AND l.amount=%s AND l.entry_type='bonus'
          AND o.operation_type='tester_bonus' AND o.amount=l.amount""",
        (user_id, approved[0], approved[1], AI_EDIT_TEST_KEY, AI_EDIT_TEST_AMOUNT))).fetchone()
    if not grant:
        return Decimal('0'), Decimal('0')
    amount = Decimal(grant['amount'])
    used = min(amount, max(Decimal('0'), Decimal(grant['used'])))
    return amount-used, used


# Exact existing owner-requested 200-credit test grant, approved across tools.
# This is eligibility only, not a paid purchase or a new grant.
OWNER_SHARED_GRANT = (
    '99744e93-6ef2-44a5-8e87-8f9f1f9ab532',
    '13712345-7e5a-4bac-b95d-cfea5cdfbeb4',
    '670b080d-affc-45af-9fc3-b7ee52d273d1',
    'owner-test:2026-12-30:200:Sentinel_6b2d11645e6c8191bf335ec56a253004',
    Decimal('200'), Decimal('2890'),
)


async def owner_shared_remaining(conn, user_id, wallet):
    owner, ledger_id, operation_id, key, amount, baseline = OWNER_SHARED_GRANT
    if str(user_id) != owner:
        return Decimal('0')
    grant = await (await conn.execute("""
        SELECT l.amount, COALESCE((SELECT SUM(-r.amount) FROM credit_ledger r
          WHERE r.user_id=l.user_id AND r.created_at>=l.created_at
            AND r.entry_type='tester_bonus_revocation' AND r.amount<0),0) AS revoked
        FROM credit_ledger l JOIN wallet_operations o USING (user_id,operation_key)
        WHERE l.user_id=%s AND l.id=%s AND o.id=%s
          AND l.operation_key=%s AND l.amount=%s AND l.entry_type='bonus'
          AND o.operation_type='tester_bonus' AND o.amount=l.amount
        """, (user_id,ledger_id,operation_id,key,amount))).fetchone()
    if not grant:
        return Decimal('0')
    consumed = max(Decimal('0'),wallet['lifetime_consumed']+wallet['reserved_credits']-baseline)
    return max(Decimal('0'), min(wallet['available_credits'],
        amount-consumed-max(Decimal('0'), Decimal(grant['revoked']))))



# One owner-approved Dec 31 distribution, exact 30-credit paired ledger and
# operation receipts. The baseline is captured under the wallet lock before
# the grant and is server-only. No account IDs or private email addresses
# are embedded in this public repository. This is not a purchase.
DEC31_SHARED_KEY = "closed-testing:2026-12-31:shared-30"
DEC31_SHARED_AMOUNT = Decimal("30")
DEC31_SHARED_OWNERS = frozenset({
    "00f9c3df98fe1d6cfd84a26e9524f1c307bfc04db6e2e78a87a391a9fca3079c",
    "033eb7dc688c05b9559fffe7d03421ee89551eb988419d25e4d54f1f1994ce7b",
    "057d513aef5cef781b1c894a5cdac1cf64c26120cac053522c7a0d452f6e27ad",
    "2366f6e7990247f4ba86dc77ed598d207fdd3325bd9c2cb704c237d1ce476d09",
    "503693cd9226399da98bc62b63cc640bb311af40692ea1c83941495877bf05df",
    "56abaf3e0cbeb7567101fe1c894eec6bbb1039c5688001a68a227f5dda5e5aca",
    "61d182994ebd6e532ad522ec7ffa2beae1db0d9122a6eb034f0d769cfda603f5",
    "6b20a878dcb6091263bba9b109187b0f6c3a7e247fa9f94a8d94531de3ffff06",
    "738a65137b60e0ecebf8d048511310073dbcdbb3e9d94d284eb294f902152558",
    "7de2d26c21bbcf452c48a19f0dc9adeae8fa3d116ccd27802973d6f4ed8aed33",
    "83e32fdc9b0568d1d27168ac542f572095ff90183c16ab1469526bb7dd9ef20b",
    "8a7ff91d56b133883bedd85796bd8645b79b453bde5b05ac6aa607936e48d7e2",
    "8db5846883e7bffd691fdc7b30edbaac389d02060f2cc56317b9289b413e584c",
    "98f22d5e51d129d20c29c96d2819312ccd4d69ff8001011056b9f673a844305b",
    "9c95e0ffdcd935b6274863877f9d606701d6e2620c989c300284e2bfa83b2061",
    "b870595db579c97a24f902421d96953c0f6f173027cf396c566e63f69e74a55d",
    "c83d78177d846b3bde225c13f22cff11509a1a0a32cf5a46fa42034f24072d0a",
    "c854f8ffc72dcf6a12205015efdf8be0ea13f1ce76eafa5924156368f0fb58a3",
    "dc49b28388a91b3ff3e86cf39d6b3b04578ce5a18a474cd3546d7a33200a9ffe",
})

async def dec31_shared_entitlement(conn, user_id, wallet, used_for_video, edit_used, *, key=DEC31_SHARED_KEY, amount=DEC31_SHARED_AMOUNT, owners=None, previous_shared_remaining=Decimal('0')):
    owners = DEC31_SHARED_OWNERS if owners is None else owners
    if sha256(str(user_id).encode()).hexdigest() not in owners:
        return Decimal("0"), (Decimal("0"),)*3
    row = await (await conn.execute("""
        SELECT l.metadata->'credit_floor' AS baseline,
          COALESCE((SELECT SUM(-r.amount) FROM credit_ledger r
            WHERE r.user_id=l.user_id AND r.created_at>=l.created_at
              AND r.entry_type='tester_bonus_revocation' AND r.amount<0),0) AS revoked
        FROM credit_ledger l JOIN wallet_operations o USING(user_id,operation_key)
        WHERE l.user_id=%s AND l.operation_key=%s AND l.entry_type='bonus'
          AND l.amount=%s AND o.operation_type='tester_bonus' AND o.amount=l.amount
          AND l.metadata->>'scope'='all_creation_tools'
          AND o.result->>'scope'='all_creation_tools'
          AND l.metadata->'credit_floor'=o.result->'credit_floor'
        """,(user_id,key,amount))).fetchone()
    if not row:
        return Decimal("0"), (Decimal("0"),)*3
    try:
        b=row["baseline"]
        fields=("available","consumed","reserved","paid","video","edit","used_video","used_edit")
        values={k:Decimal(str(b[k])) for k in fields}
        if any(not v.is_finite() or v<0 or v!=v.quantize(Decimal(".01")) for v in values.values()):
            raise ValueError("invalid baseline")
        if any(values[k]>values["available"] for k in ("paid","video","edit")):
            raise ValueError("invalid scope")
        if values["reserved"]!=0:
            raise ValueError("nonzero reservation")
        delta=wallet["lifetime_consumed"]+wallet["reserved_credits"]-values["consumed"]-values["reserved"]
        if delta<0:
            raise ValueError("invalid wallet counter")
        allowance=max(Decimal("0"),amount-min(amount,max(Decimal("0"),Decimal(row["revoked"]))))
        consumed=min(allowance,max(Decimal('0'),delta-previous_shared_remaining))
        # Old receipt accounting may already credit some subsequent usage. Do
        # not double-credit that usage when preserving later paid purchases.
        overlap=max(Decimal("0"),used_for_video-values["used_video"])+max(Decimal("0"),edit_used-values["used_edit"])
        offset=max(Decimal("0"),consumed-overlap)
        # Maintain the prior scope plus exactly the new grant, decreasing by
        # actual consumption/reservations once. Clamp to the real wallet.
        floors=tuple(max(Decimal("0"),min(wallet["available_credits"],values[k]+allowance-delta))
                     for k in ("paid","video","edit"))
        return offset, floors
    except (KeyError,ValueError,TypeError,ArithmeticError,AttributeError):
        return Decimal("0"),(Decimal("0"),)*3


# Exact Jan 1 top-ups for the existing closed-testing cohort. A separately
# verified receipt is required; no new purchases or account permissions.
JAN1_SHARED_KEY = "closed-testing:2027-01-01:photo-test-topup"
JAN1_SHARED_AMOUNTS = {
    "61d182994ebd6e532ad522ec7ffa2beae1db0d9122a6eb034f0d769cfda603f5": Decimal("30"),
    "8db5846883e7bffd691fdc7b30edbaac389d02060f2cc56317b9289b413e584c": Decimal("30"),
    "2366f6e7990247f4ba86dc77ed598d207fdd3325bd9c2cb704c237d1ce476d09": Decimal("30"),
    "6b20a878dcb6091263bba9b109187b0f6c3a7e247fa9f94a8d94531de3ffff06": Decimal("30"),
    "98f22d5e51d129d20c29c96d2819312ccd4d69ff8001011056b9f673a844305b": Decimal("30"),
    "00f9c3df98fe1d6cfd84a26e9524f1c307bfc04db6e2e78a87a391a9fca3079c": Decimal("30"),
    "dc49b28388a91b3ff3e86cf39d6b3b04578ce5a18a474cd3546d7a33200a9ffe": Decimal("30"),
    "b870595db579c97a24f902421d96953c0f6f173027cf396c566e63f69e74a55d": Decimal("30"),
    "738a65137b60e0ecebf8d048511310073dbcdbb3e9d94d284eb294f902152558": Decimal("30"),
    "033eb7dc688c05b9559fffe7d03421ee89551eb988419d25e4d54f1f1994ce7b": Decimal("30"),
    "7de2d26c21bbcf452c48a19f0dc9adeae8fa3d116ccd27802973d6f4ed8aed33": Decimal("7"),
}

async def jan1_shared_entitlement(conn, user_id, wallet, used_for_video, edit_used):
    amount = JAN1_SHARED_AMOUNTS.get(sha256(str(user_id).encode()).hexdigest())
    if amount is None:
        return Decimal("0"), (Decimal("0"),)*3
    return await dec31_shared_entitlement(conn, user_id, wallet, used_for_video, edit_used,
        key=JAN1_SHARED_KEY, amount=amount, owners=JAN1_SHARED_AMOUNTS)


# One additional exact owner-authorized shared tester grant, independent of the
# morning's seven-credit receipt. Only the paired server-side records enable it.
JAN1_EXTRA_SHARED_KEY = "closed-testing:2027-01-01:zion-shared-30"
JAN1_EXTRA_SHARED_OWNERS = frozenset({
    "7de2d26c21bbcf452c48a19f0dc9adeae8fa3d116ccd27802973d6f4ed8aed33",
})

async def jan1_extra_shared_entitlement(conn, user_id, wallet, used_for_video, edit_used):
    return await dec31_shared_entitlement(conn, user_id, wallet, used_for_video, edit_used,
        key=JAN1_EXTRA_SHARED_KEY, amount=Decimal("30"), owners=JAN1_EXTRA_SHARED_OWNERS)


# Exact owner-approved January 2 video-editor top-ups. Only matching paired
# receipts enable these tester credits, with existing scope floors preserved.
JAN2_SHARED_KEY = "closed-testing:2027-01-02:ai-video-edit-topup"
JAN2_SHARED_AMOUNTS = {
    "00f9c3df98fe1d6cfd84a26e9524f1c307bfc04db6e2e78a87a391a9fca3079c": Decimal("142"),
    "033eb7dc688c05b9559fffe7d03421ee89551eb988419d25e4d54f1f1994ce7b": Decimal("142"),
    "057d513aef5cef781b1c894a5cdac1cf64c26120cac053522c7a0d452f6e27ad": Decimal("142"),
    "2366f6e7990247f4ba86dc77ed598d207fdd3325bd9c2cb704c237d1ce476d09": Decimal("142"),
    "61d182994ebd6e532ad522ec7ffa2beae1db0d9122a6eb034f0d769cfda603f5": Decimal("142"),
    "6b20a878dcb6091263bba9b109187b0f6c3a7e247fa9f94a8d94531de3ffff06": Decimal("142"),
    "738a65137b60e0ecebf8d048511310073dbcdbb3e9d94d284eb294f902152558": Decimal("142"),
    "7de2d26c21bbcf452c48a19f0dc9adeae8fa3d116ccd27802973d6f4ed8aed33": Decimal("142"),
    "83e32fdc9b0568d1d27168ac542f572095ff90183c16ab1469526bb7dd9ef20b": Decimal("112"),
    "8a7ff91d56b133883bedd85796bd8645b79b453bde5b05ac6aa607936e48d7e2": Decimal("142"),
    "b870595db579c97a24f902421d96953c0f6f173027cf396c566e63f69e74a55d": Decimal("142"),
    "c83d78177d846b3bde225c13f22cff11509a1a0a32cf5a46fa42034f24072d0a": Decimal("142"),
    "c854f8ffc72dcf6a12205015efdf8be0ea13f1ce76eafa5924156368f0fb58a3": Decimal("119"),
    "dc49b28388a91b3ff3e86cf39d6b3b04578ce5a18a474cd3546d7a33200a9ffe": Decimal("142"),
}


# One recipient still has the entire previously eligible 30-credit grant.
# Allocate consumption there before offsetting this new receipt, never twice.
JAN2_PRIOR_UNSPENT_SHARED = {"83e32fdc9b0568d1d27168ac542f572095ff90183c16ab1469526bb7dd9ef20b": Decimal("30")}


async def jan2_shared_entitlement(conn, user_id, wallet, used_for_video, edit_used):
    amount = JAN2_SHARED_AMOUNTS.get(sha256(str(user_id).encode()).hexdigest())
    if amount is None:
        return Decimal("0"), (Decimal("0"),)*3
    return await dec31_shared_entitlement(conn, user_id, wallet, used_for_video, edit_used,
        key=JAN2_SHARED_KEY, amount=amount, owners=JAN2_SHARED_AMOUNTS,
        previous_shared_remaining=JAN2_PRIOR_UNSPENT_SHARED.get(sha256(str(user_id).encode()).hexdigest(), Decimal('0')))


async def spendable_balances(conn, user_id: str, wallet: dict, *, include_ai_edit=False):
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
    # Compute the separate edit grant under the same wallet lock. Captured and
    # reserved grant-funded edits must not reduce other paid/video entitlements.
    edit_remaining, edit_used = await ai_edit_test_budget(conn, user_id)
    shared = (str(user_id) in SHARED_EDIT_GRANT_BASELINES
              and edit_remaining + edit_used == AI_EDIT_TEST_AMOUNT)
    if shared:
        baseline = SHARED_EDIT_GRANT_BASELINES[str(user_id)]
        # Generation captures, direct charges and planning share these wallet
        # counters and the same lock. Use the greater of recorded edit use
        # and all consumption after the verified baseline.
        combined_limit = AI_EDIT_TEST_AMOUNT + await shared_existing_older_budget(conn,user_id,baseline)
        edit_used = min(combined_limit, max(
            edit_used, Decimal('0'),
            wallet['lifetime_consumed'] + wallet['reserved_credits'] - baseline))
        # Conservatively respect any subsequent explicit promotional revocation.
        # It is not generation use and must never increase the paid allowance.
        approved = AI_EDIT_TEST_GRANTS[str(user_id)]
        revoked_row = await (await conn.execute("""SELECT COALESCE(SUM(-r.amount),0) AS revoked
            FROM credit_ledger r JOIN credit_ledger grant_row
              ON grant_row.user_id=r.user_id AND grant_row.id=%s
            WHERE r.user_id=%s AND r.created_at>=grant_row.created_at
              AND r.entry_type='tester_bonus_revocation' AND r.amount<0""",
            (approved[0], user_id))).fetchone()
        revoked = max(Decimal('0'), Decimal(revoked_row['revoked']))
        edit_remaining = max(Decimal('0'), combined_limit - edit_used - revoked)
    shared_offset, shared_floors = await dec31_shared_entitlement(conn,user_id,wallet,used_for_video,edit_used)
    jan1_offset, jan1_floors = await jan1_shared_entitlement(conn,user_id,wallet,used_for_video,edit_used)
    shared_floors = tuple(max(a,b) for a,b in zip(shared_floors,jan1_floors))
    shared_offset += jan1_offset
    extra_offset, extra_floors = await jan1_extra_shared_entitlement(conn,user_id,wallet,used_for_video,edit_used)
    shared_floors = tuple(max(a,b) for a,b in zip(shared_floors,extra_floors))
    shared_offset += extra_offset
    jan2_offset, jan2_floors = await jan2_shared_entitlement(conn,user_id,wallet,used_for_video,edit_used)
    shared_floors = tuple(max(a,b) for a,b in zip(shared_floors,jan2_floors))
    shared_offset += jan2_offset
    net_paid = Decimal(rows[0]['purchased']) - wallet['lifetime_consumed'] - wallet['reserved_credits'] + edit_used + shared_offset
    cap = max(Decimal('0'), wallet['available_credits'] - edit_remaining)
    paid = max(Decimal('0'), min(cap, net_paid + used_for_video))
    video = max(Decimal('0'), min(cap, net_paid + granted))
    if shared:
        # The same spendable amount is visible to both paths; every generation
        # reserves/deducts from the same locked wallet, not two allowances.
        paid = min(wallet['available_credits'], paid + edit_remaining)
        video = min(wallet['available_credits'], video + edit_remaining)
    owner_remaining = await owner_shared_remaining(conn,user_id,wallet)
    if include_ai_edit:
        edit = max(Decimal('0'), min(wallet['available_credits'], paid + (Decimal('0') if shared else edit_remaining)))
        return max(paid,owner_remaining,shared_floors[0]), max(video,owner_remaining,shared_floors[1]), max(edit,owner_remaining,shared_floors[2])
    return max(paid,owner_remaining,shared_floors[0]), max(video,owner_remaining,shared_floors[1])


async def paid_available(conn, user_id: str, wallet: dict) -> Decimal:
    paid, _ = await spendable_balances(conn, user_id, wallet)
    return paid


async def video_available(conn, user_id: str, wallet: dict) -> Decimal:
    _, video = await spendable_balances(conn, user_id, wallet)
    return video


async def ai_edit_available(conn, user_id: str, wallet: dict) -> Decimal:
    _, _, edit = await spendable_balances(conn, user_id, wallet, include_ai_edit=True)
    return edit
