import json
import uuid
from decimal import Decimal as D
from hashlib import sha256

import pytest
import database
import paid_access
from test_generation_service_postgres import generation_service_db, _user_with_credits


@pytest.mark.asyncio
async def test_additional_grant_is_shared_only_for_approved_account(generation_service_db, monkeypatch):
    user = await _user_with_credits("0")
    monkeypatch.setattr(paid_access, "JAN1_EXTRA_SHARED_OWNERS", {sha256(user.encode()).hexdigest()})
    baseline = {k: 0 for k in ("available", "consumed", "reserved", "paid", "video", "edit", "used_video", "used_edit")}
    data = json.dumps({"scope": "all_creation_tools", "credit_floor": baseline})
    await database.execute("UPDATE wallets SET available_credits=30,lifetime_bonus=30 WHERE user_id=%s", (user,))
    async with database._pool.connection() as conn:
        async with conn.transaction():
            w = await (await conn.execute("SELECT * FROM wallets WHERE user_id=%s",(user,))).fetchone()
            assert await paid_access.spendable_balances(conn,user,w,include_ai_edit=True) == (D(0),)*3
            await conn.execute("INSERT INTO credit_ledger(id,user_id,entry_type,amount,balance_after,metadata,operation_key) VALUES(%s,%s,'bonus',30,30,%s::jsonb,%s)",(str(uuid.uuid4()),user,data,paid_access.JAN1_EXTRA_SHARED_KEY))
            assert await paid_access.spendable_balances(conn,user,w,include_ai_edit=True) == (D(0),)*3
            await conn.execute("INSERT INTO wallet_operations(id,user_id,operation_key,operation_type,amount,result) VALUES(%s,%s,%s,'tester_bonus',30,%s::jsonb)",(str(uuid.uuid4()),user,paid_access.JAN1_EXTRA_SHARED_KEY,data))
            assert await paid_access.spendable_balances(conn,user,w,include_ai_edit=True) == (D(30),)*3
    await database.execute("UPDATE wallets SET available_credits=0,lifetime_consumed=30 WHERE user_id=%s",(user,))
    async with database._pool.connection() as conn:
        w = await (await conn.execute("SELECT * FROM wallets WHERE user_id=%s",(user,))).fetchone()
        assert await paid_access.spendable_balances(conn,user,w,include_ai_edit=True) == (D(0),)*3
