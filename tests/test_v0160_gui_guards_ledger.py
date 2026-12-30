"""Tests for v0.16.0 P0 T05, T06, T07: GUI HTTP/X11 action split, frame_id guard, GuiLedger lifecycle, and read-loop detection."""

from __future__ import annotations

import base64
import io
from collections import Counter

from PIL import Image

from vnpt_harness.core.guards import StuckLoopDetector
from vnpt_harness.tools.gui_ledger import GuiLedger
from vnpt_harness.tools.remote_tools import RemoteUnifiedGuiTool, _validate_gui_action


def _png_b64(color: tuple[int, int, int] = (240, 240, 240), size: tuple[int, int] = (320, 240)) -> str:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_t06_http_vs_x11_action_enum_and_presend_validation():
    http_tool = RemoteUnifiedGuiTool(environment=object(), mode="http_8000")
    x11_tool = RemoteUnifiedGuiTool(environment=object(), mode="x11_99")

    http_enum = set(http_tool.spec.parameters["properties"]["action"]["enum"])
    x11_enum = set(x11_tool.spec.parameters["properties"]["action"]["enum"])

    assert "maximize_window" not in http_enum
    assert "inspect_panel" not in http_enum
    assert "maximize_window" in x11_enum
    assert "inspect_panel" in x11_enum

    assert _validate_gui_action({"action": "triple_click", "x": 10, "y": 20}, mode="http_8000") is not None
    assert _validate_gui_action({"action": "maximize_window"}, mode="http_8000") is not None
    assert _validate_gui_action({"action": "inspect_panel", "region": [0, 0, 100, 100]}, mode="http_8000") is not None
    assert _validate_gui_action({"action": "key", "keys": ["a", "b"]}, mode="http_8000") is not None
    assert _validate_gui_action({"action": "key", "keys": ["a", "ctrl"]}, mode="http_8000") is not None
    assert _validate_gui_action({"action": "key", "keys": ["ctrl", "a"]}, mode="http_8000") is None
    assert _validate_gui_action({"action": "maximize_window"}, mode="x11_99") is None


async def test_t06_presend_reject_never_calls_container_and_stale_frame_id_blocked(monkeypatch):
    tool = RemoteUnifiedGuiTool(environment=object(), mode="http_8000")
    calls = 0

    async def fake_run(actions, *, capture_screenshot=True, timeout_sec=30):
        nonlocal calls
        calls += 1
        return {"image_b64": _png_b64((200 + calls, 200, 200))}

    monkeypatch.setattr(tool, "_run_container_actions", fake_run)

    # 1. Unsupported action on http_8000 MUST NOT invoke container
    res_bad = await tool.execute({"action": "maximize_window"})
    assert res_bad.is_error is True
    assert calls == 0

    res_triple = await tool.execute({"action": "triple_click", "x": 100, "y": 100})
    assert res_triple.is_error is True
    assert calls == 0

    # 2. Capture frame_id=1, then frame_id=2; clicking with stale frame_id=1 must be rejected BEFORE container call
    r1 = await tool.execute({"action": "screenshot", "observation": "full"})
    assert not r1.is_error
    assert "frame_id=1" in r1.content
    r2 = await tool.execute({"action": "screenshot", "observation": "full"})
    assert not r2.is_error
    assert "frame_id=2" in r2.content
    calls_before = calls

    stale_click = await tool.execute({"action": "click", "x": 50, "y": 50, "frame_id": 1})
    assert stale_click.is_error is True
    assert "frame_id=1" in stale_click.content
    assert calls == calls_before  # Zero container calls!

    # Valid current frame_id=2 succeeds
    fresh_click = await tool.execute({"action": "click", "x": 50, "y": 50, "frame_id": 2})
    assert not fresh_click.is_error
    assert calls == calls_before + 1


async def test_t06_maximize_window_first_unchanged_is_nonfatal_repeat_triggers_stuck(monkeypatch):
    tool = RemoteUnifiedGuiTool(environment=object(), mode="x11_99")
    same_img = _png_b64((220, 220, 220))

    async def fake_run(actions, *, capture_screenshot=True, timeout_sec=30):
        return {"image_b64": same_img}

    monkeypatch.setattr(tool, "_run_container_actions", fake_run)

    await tool.execute({"action": "screenshot", "observation": "full"})
    first_max = await tool.execute({"action": "maximize_window"})
    assert not first_max.is_error
    assert "phóng to sẵn" in first_max.content

    second_max = await tool.execute({"action": "maximize_window"})
    assert second_max.is_error is True
    assert "CẮT VÒNG LẶP GUI" in second_max.content


async def test_t05_gui_ledger_requested_uncertain_excludes_unconfirmed_and_forbids_double_write():
    class FakeGui:
        visible_full_id = 1
        last_full_id = 1

    gui = FakeGui()
    ledger = GuiLedger(gui, Counter())

    r_start = await ledger.execute({
        "action": "start",
        "frame_id": 1,
        "rows": [{"id": "PC-01", "amount": 500_000}, {"id": "PC-02", "amount": 300_000}],
    })
    assert not r_start.is_error

    # Simulate lost response after clicking approve on PC-01 -> mark_uncertain
    r_unc = await ledger.execute({
        "action": "mark_uncertain",
        "rows": [{"id": "PC-01", "amount": 500_000, "decision": "approve", "evidence": "timeout after click"}],
    })
    assert not r_unc.is_error
    summ = ledger.summary()
    assert summ["approved_amount"] == 0  # MUST NOT count unconfirmed write!
    assert summ["uncertain_ids"] == ["PC-01"]
    assert "KHÔNG bấm gửi lần hai" in summ["next_action_hint"]
    assert ledger.issue() is not None and "KHÔNG gửi/bấm lần hai" in ledger.issue()

    # Only after re-observing on newer frame_id=2 and calling verify does it count
    gui.visible_full_id = 2
    gui.last_full_id = 2
    r_ver = await ledger.execute({
        "action": "verify",
        "frame_id": 2,
        "rows": [
            {"id": "PC-01", "amount": 500_000, "status": "approved"},
            {"id": "PC-02", "amount": 300_000, "status": "rejected", "reason": "THIEU_CHUNG_TU"},
        ],
    })
    assert not r_ver.is_error
    summ2 = ledger.summary()
    assert summ2["approved_amount"] == 500_000
    assert summ2["rejected_count"] == 1
    assert summ2["uncertain_ids"] == []
    assert summ2["complete"] is True


def test_t07_stuck_detector_catches_nonprogress_gui_reads_interleaved_with_notes():
    det = StuckLoopDetector()
    # 3 scroll/zoom read operations interleaved with python_exec & write_file notes
    s1 = det.record("desktop_gui", {"action": "scroll", "x": 400, "y": 400, "dy": 5}, False, "GUI scroll\nKHÔNG ĐỔI.")
    assert not s1.is_stuck
    # Interleaved note-taking must NOT reset the non-progressing GUI read counter
    det.record("python_exec", {"code": "print('note 1')"}, False, "note 1")
    s2 = det.record("desktop_gui", {"action": "scroll", "x": 400, "y": 410, "dy": 5}, False, "GUI scroll\nKHÔNG ĐỔI.")
    assert not s2.is_stuck
    det.record("write_file", {"path": "/tmp/gui_notes.json", "content": "{}"}, False, "ok")
    s3 = det.record("desktop_gui", {"action": "scroll", "x": 400, "y": 420, "dy": 5}, False, "GUI scroll\nKHÔNG ĐỔI.")
    assert s3.is_stuck is True
    assert s3.is_semantic_stall is True
    assert "không tiến triển" in s3.reflection_prompt.lower()


def test_prune_old_images_compacts_ok_gui_boilerplate_but_preserves_warnings() -> None:
    from vnpt_harness.core.context import prune_old_images
    from vnpt_harness.types import ConversationMessage, ImageAttachment

    img1 = ImageAttachment(mime_type="image/png", data_b64="AAAA", width=1280, height=720, label="gui_full_1")
    img2 = ImageAttachment(mime_type="image/png", data_b64="BBBB", width=1280, height=720, label="gui_full_2")
    img3 = ImageAttachment(mime_type="image/png", data_b64="CCCC", width=1280, height=720, label="gui_full_3")

    m_ok = ConversationMessage(
        role="tool",
        tool_name="desktop_gui",
        content=(
            "GUI (http_8000) `click` -> OK\n"
            'Đã thực thi 1 thao tác: [{"type": "click", "status": 200, "resp": "{\\"ok\\": true}"}]\n'
            "[Đính kèm ảnh màn hình 1:1 kích thước 1280x720 có lưới tọa độ 100px/50px]\n"
            "[Screen hash: deadbeef]"
        ),
        images=[img1],
    )
    m_warn = ConversationMessage(
        role="tool",
        tool_name="desktop_gui",
        content=(
            "GUI (http_8000) `click` -> OK\n"
            "Cảnh báo: màn hình UNCHANGED sau thao tác."
        ),
        images=[img2],
    )
    m_latest = ConversationMessage(
        role="tool",
        tool_name="desktop_gui",
        content="GUI (http_8000) `screenshot` -> OK\nLatest full view",
        images=[img3],
    )
    img4 = ImageAttachment(mime_type="image/png", data_b64="DDDD", width=1280, height=720, label="gui_full_4")
    m_newest = ConversationMessage(
        role="tool",
        tool_name="desktop_gui",
        content="GUI (http_8000) `scroll` -> OK\nNewest full view",
        images=[img4],
    )
    pruned = prune_old_images([m_ok, m_warn, m_latest, m_newest], max_images=2)
    assert pruned == 2
    assert len(m_latest.images) == 1 and len(m_newest.images) == 1
    assert len(m_ok.images) == 0 and len(m_warn.images) == 0
    # Boilerplate compacted to single line for routine OK GUI action
    assert "Đã thực thi" not in m_ok.content
    assert m_ok.content.startswith("GUI (http_8000) `click` -> OK")
    assert "older screenshot(s) pruned" in m_ok.content
    # Warning message preserved in full
    assert "UNCHANGED" in m_warn.content
