"""Regression tests for v0.13.0 systemic fixes (b0004_r1 audit)."""

from __future__ import annotations

import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.verifier import TwoStageVerifier, parse_remote_stage_a_output
from vnpt_harness.llm.router import RoutingContext, ThreeTierRouter
from vnpt_harness.tools.b2b_orders import _updates
from vnpt_harness.tools.b2b_orders import configuration as b2b_configuration
from vnpt_harness.tools.gui_ledger import GuiLedger
from vnpt_harness.tools.remote_tools import RemoteBashTool, RemotePythonTool
from vnpt_harness.types import ConversationMessage, LLMResponse, ModelTier, TokenUsage


def test_parse_remote_stage_a_output_with_marker_and_noise() -> None:
    stdout = (
        "some binary warning line\n"
        '__STAGE_A_JSON__{"issues": [], "evidence_blocks": ["ok"]}\n'
    )
    payload = parse_remote_stage_a_output(0, stdout, "")
    assert payload == {"issues": [], "evidence_blocks": ["ok"]}


def test_classify_mutation_readback_covers_bash_python_curl_opener_b2b() -> None:
    # bash python3 POST + GET (d1.cap-nhat-gia-hang-loat.s0101 regression)
    mut, rb = TwoStageVerifier._classify_mutation_readback(
        "bash",
        {"command": "python3 -c \"import urllib.request; req=urllib.request.Request(u, data=b'x', method='POST'); urllib.request.urlopen(req)\""},
        "OK",
    )
    assert mut is True

    # curl compact flags & --data-raw
    mut2, rb2 = TwoStageVerifier._classify_mutation_readback(
        "bash",
        {"command": "curl -sXPOST http://shop.local:8080/api --data-raw '{\"a\":1}'"},
        "200",
    )
    assert mut2 is True and rb2 is False

    # python_exec with opener.open(req) and sess.get(...)
    mut3, rb3 = TwoStageVerifier._classify_mutation_readback(
        "python_exec",
        {
            "code": (
                "import urllib.request\n"
                "opener = urllib.request.build_opener()\n"
                "req = urllib.request.Request('http://erp.local:8080/save', data=b'ok', method='POST')\n"
                "opener.open(req)\n"
                "opener.open('http://erp.local:8080/list')\n"
            )
        },
        "OK",
    )
    assert mut3 is True and rb3 is True

    # b2b_orders commit
    mut4, rb4 = TwoStageVerifier._classify_mutation_readback("b2b_orders", {"action": "commit"}, "verified")
    assert mut4 is True and rb4 is True


def test_action_history_preserves_full_readback_and_policy_reads(tmp_path: Path) -> None:
    v = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Đọc quy chế bảo hành trên web rồi xuất /app/output/answer.json",
        contract=TaskContract(),
        enable_critic=False,
    )
    long_table = "\n".join(f"SP{i:06d} cost=100 price=200 OK" for i in range(20))
    v.note_tool_execution("bash", {"command": "python3 check.py"}, long_table, is_error=False)
    assert "SP000015" in v._action_history[-1]

    # Policy read via biz_http HTML page (d5.tra-cuu-bao-hanh regression)
    v.note_tool_execution(
        "biz_http",
        {"method": "GET", "url": "http://shop.local:8080/erp?m=chinh-sach"},
        "<html>Chính sách bảo hành thiết bị</html>",
        is_error=False,
    )
    issues = v.pending_evidence_issues(include_unread=True)
    assert not any("quy chế/quy trình" in iss for iss in issues)


@pytest.mark.asyncio
async def test_wrapup_does_not_deadlock_on_unread_pages(tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "answer.json").write_text('{"trung_lap": [], "giu_lai": []}', encoding="utf-8")

    v = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Ghi /app/output/answer.json",
        contract=TaskContract(),
        enable_critic=False,
    )
    v._pending_coverage["/app/chia_se/a.pdf"] = {"pages_unread": [3]}

    # Outside wrap-up: Stage A catches unread page
    outcome_normal = await v.verify_before_finish(in_wrapup=False)
    assert outcome_normal.stage == "stage_a"
    assert any("trang chưa đọc" in d for d in outcome_normal.defects)

    # Reset and check in_wrapup=True: must NOT deadlock demanding unread pages when read tools are locked
    v.stage_a_failures = 0
    outcome_wrapup = await v.verify_before_finish(in_wrapup=True)
    assert outcome_wrapup.stage != "stage_a"


@pytest.mark.asyncio
async def test_gui_ledger_optional_mode_last_full_id_and_scope_merge() -> None:
    gui = SimpleNamespace(visible_full_id=None, last_full_id=4)
    ledger = GuiLedger(gui, Counter(), required=False)
    assert ledger.issue() is None

    res1 = await ledger.execute({"action": "start", "frame_id": 4, "rows": [{"id": "PC-1", "amount": 1000}]})
    assert not res1.is_error
    assert ledger.issue() is not None  # Once opted in, missing readback is enforced

    # Merge page 2 IDs cleanly
    gui.last_full_id = 5
    res2 = await ledger.execute({"action": "start", "frame_id": 5, "rows": [{"id": "PC-2", "amount": 2000}]})
    assert not res2.is_error
    assert set(ledger.scope) == {"PC-1", "PC-2"}

    # Conflicting amount for same ID still rejected
    res_bad = await ledger.execute({"action": "start", "frame_id": 5, "rows": [{"id": "PC-1", "amount": 9999}]})
    assert res_bad.is_error


def test_b2b_updates_normalizes_group_names() -> None:
    messages = {"M-102": {"timestamp": "2026-08-16 09:00"}}
    buyers = {"KH-203": {"group": "le"}}
    res = _updates(
        [{"message": "M-102", "customer": "KH-203", "value": "dai_ly"}],
        messages,
        buyers,
        "customer",
        ("le", "dai ly", "du an"),
    )
    assert res == {"KH-203": "dai ly"}


def test_b2b_configuration_matches_root_shop_url() -> None:
    instr = (
        "Hãy xử lý các thư nhận được trong ngày 12/08/2026 ở hộp thư của phần mềm quản trị bán hàng tại "
        "http://shop.local:8080/ . Đối chiếu bảng giá /app/files/bang_gia.xlsx cùng thông báo nhóm giá. "
        "Tạo một đơn mới. Gửi thư trả lời có dòng Tổng cộng: X đ. "
        'Ghi /app/output/answer.json {"gia_lech": [], "khong_nhan": []}.'
    )
    cfg = b2b_configuration(instr)
    assert cfg is not None
    assert cfg["day"] == "2026-08-12"
    assert cfg["entry"] == "http://shop.local:8080/"
    assert cfg["send_replies"] is True


@pytest.mark.asyncio
async def test_gui_mode_blocks_shell_and_python_network_probing() -> None:
    bash = RemoteBashTool(None, gui_mode=True)
    res_b = await bash.execute({"command": "curl -s http://erp.local:8080/quy_che.pdf"})
    assert res_b.is_error and "desktop_gui" in res_b.content

    py = RemotePythonTool(None, gui_mode=True)
    res_p = await py.execute({"code": "import socket; socket.create_connection(('172.22.0.1', 8080))"})
    assert res_p.is_error and "desktop_gui" in res_p.content


@pytest.mark.asyncio
async def test_router_falls_back_to_swift_when_request_deadline_expires_but_task_has_time() -> None:
    calls: list[tuple[ModelTier, float | None]] = []

    class FakeGateway:
        async def complete(self, *, model, tier, deadline_monotonic=None, **_kw):
            calls.append((tier, deadline_monotonic))
            if tier == ModelTier.PRO:
                raise TimeoutError("pro hung")
            return LLMResponse(
                text="ok",
                tool_calls=[],
                finish_reason="stop",
                model=model,
                tier=tier,
                usage=TokenUsage(input_tokens=10, output_tokens=5),
            )

    now = time.monotonic()
    cfg = HarnessConfig(
        base_url="http://gateway.local/v1",
        api_key="test",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
        default_orchestrator_tier="pro",
    )
    router = ThreeTierRouter(cfg, FakeGateway(), deadline_monotonic=now + 120.0)
    resp = await router.complete_orchestrator(
        messages=[ConversationMessage(role="user", content="hi")],
        system_prompt="sys",
        tools=[],
        ctx=RoutingContext(
            turn=5,
            deadline_monotonic=now - 1.0,  # Per-turn allowance already expired
            task_deadline_monotonic=now + 120.0,  # Whole task still has 120s left
        ),
    )
    assert resp.tier == ModelTier.SWIFT
    assert len(calls) == 2
    assert calls[1][0] == ModelTier.SWIFT
    assert calls[1][1] is not None and calls[1][1] > now + 20.0



