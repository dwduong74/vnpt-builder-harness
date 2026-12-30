"""Regression & unit tests for v0.16.2 Private routing & Wave-1 generalized fixes."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.action_policy import ActionPolicyLedger
from vnpt_harness.llm.router import RoutingContext, ThreeTierRouter
from vnpt_harness.tools.mail_contract import extract_mail_obligation
from vnpt_harness.tools.remote_tools import RemoteBizHttpTool
from vnpt_harness.types import ModelTier


@dataclass
class _FakeExecRes:
    return_code: int = 0
    stdout: str = ""
    stderr: str = ""


class _SeqEnv:
    def __init__(self, responses: list[_FakeExecRes]) -> None:
        self._responses = list(responses)
        self.calls: list[str] = []

    async def exec(self, *, command: str, timeout_sec: int = 45) -> _FakeExecRes:
        self.calls.append(command)
        return self._responses.pop(0) if self._responses else _FakeExecRes(0, "HTTP 200 | OK", "")


def test_private_router_keeps_http_8000_gui_on_pro() -> None:
    """Finding #1 fix: Private profile (Swift default) MUST keep http_8000 GUI on V Pro."""
    cfg = HarnessConfig(
        base_url="http://mock.local/v1",
        api_key="test",
        default_orchestrator_tier="swift",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
    )
    router = ThreeTierRouter(cfg, gateway=None)  # type: ignore[arg-type]

    # Routine non-GUI turn in Private uses Swift
    assert router.select_orchestrator_tier(RoutingContext(turn=4, is_gui_task=False)) == ModelTier.SWIFT
    # Routine X11 GUI turn in Private uses Swift
    assert router.select_orchestrator_tier(RoutingContext(turn=4, is_gui_task=True, gui_mode="x11_99")) == ModelTier.SWIFT
    # http_8000 GUI turn in Private MUST stay on V Pro!
    assert router.select_orchestrator_tier(RoutingContext(turn=4, is_gui_task=True, gui_mode="http_8000")) == ModelTier.PRO


def test_mail_contract_extracts_tra_loi_and_ignores_gui_action_segment() -> None:
    """K09 fix: /quan-ly/thu/gui with tra_loi=M-401 keys on M-401, never 'gui'."""
    info = extract_mail_obligation(
        "http://mail.local:8080/quan-ly/thu/gui",
        {"nguoi_nhan": "moi.thau@dautu-khach.vn", "tra_loi": "M-401", "noi_dung": "Test"},
    )
    assert info["is_mail_write"] is True
    assert info["parent_id"] == "M-401"
    assert info["recipient"] == "moi.thau@dautu-khach.vn"

    # Without tra_loi, /quan-ly/thu/gui must NOT set parent_id='gui'
    info_no_parent = extract_mail_obligation(
        "http://mail.local:8080/quan-ly/thu/gui",
        {"nguoi_nhan": "moi.thau@dautu-khach.vn", "noi_dung": "Test"},
    )
    assert info_no_parent["is_mail_write"] is True
    assert info_no_parent["parent_id"] == ""


@pytest.mark.asyncio
async def test_biz_http_two_step_confirmation_preview_allows_xac_nhan_then_blocks_duplicate() -> None:
    """K09 fix: 2-step confirmation preview releases lock for xac_nhan=1, then blocks duplicate send."""
    env = _SeqEnv([
        _FakeExecRes(
            0,
            "HTTP 200 | POST http://mail.local:8080/quan-ly/thu/gui\n"
            "### Title: Xác nhận thao tác\nBạn sắp gửi thư.\n"
            "* input type=hidden name='xac_nhan' value='1'",
            "",
        ),
        _FakeExecRes(
            0,
            "HTTP 200 | POST http://mail.local:8080/quan-ly/thu?da_luu=1\n### Title: Thư điện tử",
            "",
        ),
    ])
    ledger = ActionPolicyLedger(task_id="test_k09_2step")
    tool = RemoteBizHttpTool(env, action_ledger=ledger)

    # Step 1: initial POST without xac_nhan -> returns confirmation preview, releases reservation!
    r1 = await tool.execute({
        "url": "http://mail.local:8080/quan-ly/thu/gui",
        "method": "POST",
        "form_data": {"nguoi_nhan": "moi.thau@dautu-khach.vn", "tra_loi": "M-401", "noi_dung": "Body"},
    })
    assert not r1.is_error
    assert "BƯỚC XÁC NHẬN 2 BƯỚC" in r1.content
    assert len(env.calls) == 1

    # Step 2: follow-up POST WITH xac_nhan=1 -> MUST be allowed through biz_http!
    r2 = await tool.execute({
        "url": "http://mail.local:8080/quan-ly/thu/gui",
        "method": "POST",
        "form_data": {"nguoi_nhan": "moi.thau@dautu-khach.vn", "tra_loi": "M-401", "noi_dung": "Body", "xac_nhan": "1"},
    })
    assert not r2.is_error
    assert len(env.calls) == 2

    # Step 3: any subsequent POST for M-401 -> MUST be blocked pre-dispatch!
    r3 = await tool.execute({
        "url": "http://mail.local:8080/quan-ly/thu/gui",
        "method": "POST",
        "form_data": {"nguoi_nhan": "moi.thau@dautu-khach.vn", "tra_loi": "M-401", "noi_dung": "Body 2", "xac_nhan": "1"},
    })
    assert r3.is_error
    assert "READBACK_REQUIRED" in r3.content
    assert len(env.calls) == 2


@pytest.mark.asyncio
async def test_biz_http_multi_customer_orders_and_items_have_distinct_ledger_keys() -> None:
    """K10 fix: POST /admin/orders/new keys by customer_id, and /orders/{id}/items keys by order+sku."""
    env = _SeqEnv([
        _FakeExecRes(0, "HTTP 200 | POST http://shop.local:8080/admin/orders/DH-40101", ""),
        _FakeExecRes(0, "HTTP 200 | POST http://shop.local:8080/admin/orders/DH-40102", ""),
        _FakeExecRes(0, "HTTP 200 | POST http://shop.local:8080/admin/orders/DH-40101/items", ""),
        _FakeExecRes(0, "HTTP 200 | POST http://shop.local:8080/admin/orders/DH-40102/items", ""),
    ])
    ledger = ActionPolicyLedger(task_id="test_k10_orders")
    tool = RemoteBizHttpTool(env, action_ledger=ledger)

    # Creating order for KH-201 and KH-203 must NOT collide!
    r1 = await tool.execute({
        "url": "http://shop.local:8080/admin/orders/new",
        "method": "POST",
        "form_data": {"customer_id": "KH-201", "order_date": "2026-12-10"},
    })
    r2 = await tool.execute({
        "url": "http://shop.local:8080/admin/orders/new",
        "method": "POST",
        "form_data": {"customer_id": "KH-203", "order_date": "2026-12-10"},
    })
    assert not r1.is_error and not r2.is_error

    # Duplicate order creation for KH-201 MUST still be blocked!
    r_dup = await tool.execute({
        "url": "http://shop.local:8080/admin/orders/new",
        "method": "POST",
        "form_data": {"customer_id": "KH-201", "order_date": "2026-12-10"},
    })
    assert r_dup.is_error and "READBACK_REQUIRED" in r_dup.content

    # Adding the SAME SKU to two different orders must NOT collide!
    i1 = await tool.execute({
        "url": "http://shop.local:8080/admin/orders/DH-40101/items",
        "method": "POST",
        "form_data": {"sku": "GA4-DA", "qty": "5"},
    })
    i2 = await tool.execute({
        "url": "http://shop.local:8080/admin/orders/DH-40102/items",
        "method": "POST",
        "form_data": {"sku": "GA4-DA", "qty": "10"},
    })
    assert not i1.is_error and not i2.is_error
    assert len(env.calls) == 4


@pytest.mark.asyncio
async def test_biz_http_415_releases_lock_while_500_stays_locked() -> None:
    """K21 fix: deterministic HTTP 415/400/422 releases reservation; HTTP 500 stays strictly locked."""
    env = _SeqEnv([
        _FakeExecRes(
            1,
            "HTTP 415 | POST http://mail.local:8080/api/v1/outbox\n"
            '{"error": "API chỉ nhận thân request dạng JSON"}',
            "",
        ),
        _FakeExecRes(
            0,
            "HTTP 201 | POST http://mail.local:8080/api/v1/outbox\n"
            '{"id": "M-999", "ok": true}',
            "",
        ),
        _FakeExecRes(
            1,
            "HTTP 500 | POST http://mail.local:8080/api/v1/outbox\nInternal Server Error",
            "",
        ),
    ])
    ledger = ActionPolicyLedger(task_id="test_k21_415")
    tool = RemoteBizHttpTool(env, action_ledger=ledger)

    # First try with form_data -> HTTP 415 -> released!
    r1 = await tool.execute({
        "url": "http://mail.local:8080/api/v1/outbox",
        "method": "POST",
        "form_data": {"to": "a@b.vn", "in_reply_to": "M-401", "body": "Hi"},
    })
    assert "HTTP 415" in r1.content

    # Retry with json_data -> MUST be allowed through biz_http!
    r2 = await tool.execute({
        "url": "http://mail.local:8080/api/v1/outbox",
        "method": "POST",
        "json_data": {"to": "a@b.vn", "in_reply_to": "M-401", "body": "Hi"},
    })
    assert not r2.is_error
    assert len(env.calls) == 2

    # Separate thread M-402 gets HTTP 500 -> MUST stay strictly locked!
    r3 = await tool.execute({
        "url": "http://mail.local:8080/api/v1/outbox",
        "method": "POST",
        "json_data": {"to": "c@d.vn", "in_reply_to": "M-402", "body": "Hi"},
    })
    assert "HTTP 500" in r3.content
    r4 = await tool.execute({
        "url": "http://mail.local:8080/api/v1/outbox",
        "method": "POST",
        "json_data": {"to": "c@d.vn", "in_reply_to": "M-402", "body": "Hi"},
    })
    assert r4.is_error and "READBACK_REQUIRED" in r4.content
    assert len(env.calls) == 3


@pytest.mark.asyncio
async def test_b2b_orders_commit_marks_shared_ledger_observed() -> None:
    """K10 fix: b2b_orders._commit() marks verified orders/replies observed in shared ActionPolicyLedger."""
    from types import SimpleNamespace

    from vnpt_harness.core.action_policy import Intent
    from vnpt_harness.tools.b2b_app import Progress
    from vnpt_harness.tools.b2b_orders import B2BOrders

    ledger = ActionPolicyLedger(task_id="test_b2b_commit_observe")
    k_order = ledger.reserve(Intent(operation="http_post_new", entity_id="KH-203", target="http://shop.local:8080/admin/orders/new")).action_key
    ledger.mark_dispatched(k_order, uncertain=True, channel="biz_http")
    k_mail = ledger.reserve(Intent(operation="mail_reply", entity_id="M-125", parent_id="M-125", target="http://mail.local:8080/mail/reply")).action_key
    ledger.mark_dispatched(k_mail, uncertain=True, channel="biz_http")
    assert len(ledger.uncertain_records()) == 2

    fake_biz = SimpleNamespace(_action_ledger=ledger)
    fake_writer = SimpleNamespace()
    async def _write_ok(args, timeout_seconds=10):
        return SimpleNamespace(is_error=False, content="ok")
    fake_writer.execute = _write_ok
    fake_state = SimpleNamespace(remaining=300.0, counters={}, b2b_answer=None)

    tool = B2BOrders(
        cfg={"entry": "http://shop.local:8080/admin", "workbook": "/app/files/b.xlsx", "day": "2026-08-16", "send_replies": True},
        mailbox=SimpleNamespace(snapshot={}),
        state=fake_state,
        biz=fake_biz,
        writer=fake_writer,
    )
    tool.plan = [{
        "customer": "KH-203", "message": "M-125",
        "items": [{"sku": "UPS-SA1000", "qty": 12, "price": 1000}],
    }]
    tool.answer = {"gia_lech": [], "khong_nhan": []}

    async def _fake_apply(order, deadline):
        tool.app.progress[order["customer"]] = Progress(
            order_url="http://shop.local:8080/admin/orders/DH-40103",
            order_verified=True,
            reply_verified=True,
        )
    tool.app.apply = _fake_apply  # type: ignore[method-assign]

    data, failed = await tool._commit(30.0)
    assert not failed
    assert data["answer_saved"] is True
    assert ledger.uncertain_records() == []


@pytest.mark.asyncio
async def test_private_router_shifts_swift_to_idle_pro_when_swift_throttled() -> None:
    """Private mode symmetric shift: spill Swift turn to idle V Pro using REAL MinuteBudget."""
    from types import SimpleNamespace

    from vnpt_harness.llm.quota import MinuteBudget

    cfg = HarnessConfig(
        base_url="http://mock.local/v1",
        api_key="test",
        default_orchestrator_tier="swift",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
    )

    now = [1000.0]
    budget = MinuteBudget.for_private(clock=lambda: now[0])
    gw = SimpleNamespace(_minute_budget=budget)
    router = ThreeTierRouter(cfg, gateway=gw)  # type: ignore[arg-type]

    # Empty budget -> stay on cheap SWIFT!
    assert router.select_orchestrator_tier(RoutingContext(turn=5), estimated_tokens=20_000) == ModelTier.SWIFT

    # Saturate Swift's 95K Private TPM bucket via real reserve() while Pro's 76K bucket is empty!
    await budget.reserve(90_000, now[0] + 60.0, tier="swift")
    assert budget.wait_seconds_for(20_000, "swift") > 15.0
    assert budget.wait_seconds_for(20_000, "pro") == 0.0
    assert router.select_orchestrator_tier(RoutingContext(turn=5), estimated_tokens=20_000) == ModelTier.PRO

    # Pro circuit open -> MUST stay on SWIFT even when Swift is throttled!
    router._record_pro_timeout()
    router._record_pro_timeout()
    assert router.pro_circuit_open is True
    assert router.select_orchestrator_tier(RoutingContext(turn=5), estimated_tokens=20_000) == ModelTier.SWIFT


def test_mail_contract_camelcase_in_reply_to_and_erp_ma_key() -> None:
    """K21 camelCase inReplyTo & K12 ERP 'ma' field extract distinct ledger keys."""
    info = extract_mail_obligation(
        "http://mail.local:8080/api/v1/outbox",
        {"to": "moi.thau@dautu-khach.vn", "inReplyTo": "M-401", "subject": "Re: G-101", "body": "OK"},
    )
    assert info["is_mail_write"] is True
    assert info["parent_id"] == "M-401"

    intent1 = RemoteBizHttpTool._build_write_intent(
        "http://shop.local:8080/quan-ly/don-mua/nhap-kho", "POST", {"ma": "DMH-6234", "xac_nhan": "1"}, None,
    )
    intent2 = RemoteBizHttpTool._build_write_intent(
        "http://shop.local:8080/quan-ly/don-mua/nhap-kho", "POST", {"ma": "DMH-6238", "xac_nhan": "1"}, None,
    )
    assert intent1.entity_id == "DMH-6234"
    assert intent2.entity_id == "DMH-6238"
    assert intent1.entity_id != intent2.entity_id
