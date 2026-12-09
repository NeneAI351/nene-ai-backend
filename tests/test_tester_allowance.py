from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

import tester_allowance


@pytest.mark.asyncio
async def test_allowlist_spend_cap_and_one_video(monkeypatch):
    monkeypatch.setenv("NENE_TEST_VIDEO_ENABLED", "true")
    monkeypatch.setenv("NENE_TEST_VIDEO_EMAILS", "tester@example.com")
    monkeypatch.setenv("NENE_TEST_VIDEO_BUDGET_USD", "1")
    conn = AsyncMock()
    cursor = conn.execute.return_value
    cursor.fetchone.return_value = {"allocated": Decimal("0"), "used": 0}

    assert not await tester_allowance.available(conn, "owner", "other@example.com")
    conn.execute.assert_not_awaited()
    assert await tester_allowance.available(conn, "owner", "TESTER@example.com")

    cursor.fetchone.return_value = {"allocated": Decimal("0.5"), "used": 0}
    assert not await tester_allowance.available(conn, "owner", "tester@example.com")

    cursor.fetchone.return_value = {"allocated": Decimal("0"), "used": 1}
    with pytest.raises(ValueError, match="already been used"):
        await tester_allowance.claim(conn, "owner", "tester@example.com", "job", tester_allowance.ESTIMATE)
    assert not any("INSERT" in call.args[0] for call in conn.execute.await_args_list)
