"""Tests for A5: Per-record GUI confirmation, target guard, dept guard, and partial export (v0.16.1)."""

from __future__ import annotations

from collections import Counter

import pytest

from vnpt_harness.tools.gui_ledger import GuiLedger


class _StubGui:
    def __init__(self, frame_id: int = 1) -> None:
        self.visible_full_id = frame_id
        self.last_full_id = frame_id


@pytest.mark.asyncio
async def test_gui_ledger_partial_confirmation_1_of_3_and_stale_frame_rejection() -> None:
    """A5 acceptance: 1/3 confirmed shows missing 2/3, rejects stale frame, blocks double-submit."""
    gui = _StubGui(frame_id=2)
    ledger = GuiLedger(gui, Counter())

    r_start = await ledger.execute({
        "action": "start",
        "frame_id": 2,
        "rows": [
            {"id": "ORD-1", "amount": 1000000},
            {"id": "ORD-2", "amount": 2000000},
            {"id": "ORD-3", "amount": 3000000},
        ],
    })
    assert not r_start.is_error

    # Confirm active target with stale frame_id=1 -> blocked!
    ok_stale, msg_stale = ledger.confirm_active_target("ORD-1", frame_id=1)
    assert ok_stale is False and "READBACK_REQUIRED" in msg_stale

    # Out-of-scope target -> blocked!
    ok_oos, msg_oos = ledger.confirm_active_target("ORD-999", frame_id=2)
    assert ok_oos is False and "OUT_OF_SCOPE" in msg_oos

    # Valid target on current frame -> allowed
    ok_valid, _ = ledger.confirm_active_target("ORD-1", frame_id=2)
    assert ok_valid is True

    # Mark ORD-1 requested -> second attempt on ORD-1 blocked until verified!
    await ledger.execute({"action": "mark_requested", "rows": [{"id": "ORD-1", "amount": 1000000, "decision": "approve"}]})
    ok_dup, msg_dup = ledger.confirm_active_target("ORD-1", frame_id=2)
    assert ok_dup is False and "READBACK_REQUIRED" in msg_dup

    # New frame arrives -> verify ONLY ORD-1 (partial 1/3)
    gui.visible_full_id = gui.last_full_id = 3
    r_ver = await ledger.execute({
        "action": "verify",
        "frame_id": 3,
        "rows": [{"id": "ORD-1", "amount": 1000000, "status": "approved"}],
    })
    assert not r_ver.is_error

    # Partial export must report confirmed=1/3, missing=['ORD-2', 'ORD-3'], approved_amount=1000000 ONLY!
    exp = ledger.export_confirmed_summary()
    assert exp["scoped"] == 3
    assert exp["confirmed_count"] == 1
    assert exp["missing"] == ["ORD-2", "ORD-3"]
    assert exp["approved_amount"] == 1000000
    assert exp["complete"] is False


@pytest.mark.asyncio
async def test_gui_ledger_rejects_mixed_department_even_when_count_matches() -> None:
    """A5 5.4: Mixing a wrong-department record into a department-scoped ledger is rejected."""
    gui = _StubGui(frame_id=5)
    ledger = GuiLedger(gui, Counter())
    res = await ledger.execute({
        "action": "start",
        "frame_id": 5,
        "department": "Phòng Kế toán",
        "rows": [
            {"id": "PC-1", "amount": 100000, "dept": "Phòng Kế toán"},
            {"id": "PC-2", "amount": 200000, "dept": "Phòng Kinh doanh"},
        ],
    })
    assert res.is_error
    assert "OUT_OF_SCOPE" in res.content
