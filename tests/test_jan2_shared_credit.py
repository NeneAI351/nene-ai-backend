import asyncio
from decimal import Decimal as D
from hashlib import sha256

import paid_access


class Row:
    def __init__(self, row):
        self.row = row

    async def fetchone(self):
        return self.row


class Conn:
    def __init__(self, row):
        self.row = row
        self.calls = []

    async def execute(self, sql, params):
        self.calls.append((sql, params))
        return Row(self.row)


def test_exact_topup_preserves_prior_scopes_and_expires_on_consumption(monkeypatch):
    owner = "synthetic-owner"
    monkeypatch.setattr(paid_access, "JAN2_SHARED_AMOUNTS", {
        sha256(owner.encode()).hexdigest(): D(7)
    })
    base = dict(available=23, consumed=100, reserved=0, paid=23,
                video=23, edit=23, used_video=100, used_edit=0)
    conn = Conn({"baseline": base, "revoked": 0})

    async def run():
        wallet = dict(available_credits=D(30), lifetime_consumed=D(100),
                      reserved_credits=D(0))
        assert await paid_access.jan2_shared_entitlement(conn, owner, wallet, D(100), D(0)) == (D(0), (D(30),)*3)
        assert conn.calls[-1][1] == (owner, paid_access.JAN2_SHARED_KEY, D(7))
        n = len(conn.calls)
        assert await paid_access.jan2_shared_entitlement(conn, "not-eligible", wallet, D(100), D(0)) == (D(0), (D(0),)*3)
        assert len(conn.calls) == n
        wallet.update(available_credits=D(0), lifetime_consumed=D(130))
        assert (await paid_access.jan2_shared_entitlement(conn, owner, wallet, D(130), D(0)))[1] == (D(0),)*3
        conn.row = None
        assert await paid_access.jan2_shared_entitlement(conn, owner, wallet, D(130), D(0)) == (D(0), (D(0),)*3)

    asyncio.run(run())


def test_restricted_edit_balance_is_not_converted(monkeypatch):
    owner = "synthetic-edit-only"
    monkeypatch.setattr(paid_access, "JAN2_SHARED_AMOUNTS", {
        sha256(owner.encode()).hexdigest(): D(30)
    })
    base = dict(available=142, consumed=100, reserved=0, paid=0,
                video=0, edit=142, used_video=100, used_edit=0)
    conn = Conn({"baseline": base, "revoked": 0})

    async def run():
        wallet = dict(available_credits=D(172), lifetime_consumed=D(100),
                      reserved_credits=D(0))
        assert await paid_access.jan2_shared_entitlement(conn, owner, wallet, D(100), D(0)) == (D(0), (D(30),D(30),D(172)))
        wallet.update(available_credits=D(142), lifetime_consumed=D(130))
        assert (await paid_access.jan2_shared_entitlement(conn, owner, wallet, D(130), D(0)))[1] == (D(0),D(0),D(142))
        conn.row["revoked"] = 30
        wallet.update(available_credits=D(142), lifetime_consumed=D(100))
        assert (await paid_access.jan2_shared_entitlement(conn, owner, wallet, D(100), D(0)))[1] == (D(0),D(0),D(142))

    asyncio.run(run())



def test_new_grant_does_not_offset_previous_unspent_shared_credits_twice(monkeypatch):
    owner = "synthetic-overlap"
    key = sha256(owner.encode()).hexdigest()
    monkeypatch.setattr(paid_access, "JAN2_SHARED_AMOUNTS", {key: D(112)})
    monkeypatch.setattr(paid_access, "JAN2_PRIOR_UNSPENT_SHARED", {key: D(30)})
    base = dict(available=30, consumed=0, reserved=0, paid=30,
                video=30, edit=30, used_video=0, used_edit=0)
    conn = Conn({"baseline": base, "revoked": 0})
    async def run():
        wallet = dict(available_credits=D(112), lifetime_consumed=D(30), reserved_credits=D(0))
        assert await paid_access.jan2_shared_entitlement(conn, owner, wallet,D(0),D(0)) == (D(0),(D(112),)*3)
        wallet.update(available_credits=D(82),lifetime_consumed=D(60))
        assert await paid_access.jan2_shared_entitlement(conn, owner, wallet,D(0),D(0)) == (D(30),(D(82),)*3)
    asyncio.run(run())
