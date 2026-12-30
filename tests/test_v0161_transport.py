"""Tests for A2: Transport, mail obligation dedup, and output scratch guards (v0.16.1)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from vnpt_harness.core.action_policy import ActionPolicyLedger, Scope
from vnpt_harness.tools.mail_contract import extract_mail_obligation
from vnpt_harness.tools.remote_tools import RemoteBizHttpTool, RemoteWriteFileTool


@dataclass
class _FakeExecResult:
    return_code: int = 0
    stdout: str = "HTTP 200 OK\nSaved."
    stderr: str = ""


class _FakeEnv:
    def __init__(self, responses: list[_FakeExecResult] | None = None) -> None:
        self.calls: list[str] = []
        self._responses = list(responses or [])

    async def exec(self, command: str, timeout_sec: int = 30) -> _FakeExecResult:
        self.calls.append(command)
        if self._responses:
            return self._responses.pop(0)
        return _FakeExecResult()


@pytest.mark.asyncio
async def test_biz_http_mail_a_a_b_reaches_transport_only_once() -> None:
    """A2 2.1 / K01: Sending body A, A, then B to same in_reply_to hits transport ONLY ONCE."""
    env = _FakeEnv()
    ledger = ActionPolicyLedger(task_id="test-mail-aab")
    tool = RemoteBizHttpTool(env, action_ledger=ledger)

    r1 = await tool.execute({
        "url": "http://mail.local:8080/erp",
        "method": "POST",
        "form_data": {"m": "thu", "MOI[DEN]": "vendor@example.test", "MOI[TRA_LOI]": "M-401", "MOI[NOI_DUNG]": "Noi dung A"},
    })
    assert not r1.is_error
    assert len(env.calls) == 1

    # Same payload A -> blocked pre-dispatch
    r2 = await tool.execute({
        "url": "http://mail.local:8080/erp",
        "method": "POST",
        "form_data": {"m": "thu", "MOI[DEN]": "vendor@example.test", "MOI[TRA_LOI]": "M-401", "MOI[NOI_DUNG]": "Noi dung A"},
    })
    assert r2.is_error
    assert len(env.calls) == 1

    # Different payload B (e.g. after Critic) on SAME thread M-401, even with allow_duplicate=True -> STILL BLOCKED!
    r3 = await tool.execute({
        "url": "http://mail.local:8080/erp",
        "method": "POST",
        "allow_duplicate": True,
        "form_data": {"m": "thu", "MOI[DEN]": "vendor@example.test", "MOI[TRA_LOI]": "M-401", "MOI[NOI_DUNG]": "Noi dung B khac"},
    })
    assert r3.is_error
    assert "READBACK_REQUIRED" in r3.content
    assert len(env.calls) == 1


@pytest.mark.asyncio
async def test_biz_http_timeout_or_error_blocks_blind_retry_until_readback() -> None:
    """A2 2.1: Failed/timed-out first POST transitions to sent_uncertain and blocks blind second POST."""
    env = _FakeEnv([_FakeExecResult(return_code=1, stdout="", stderr="TimeoutError: read timed out")])
    ledger = ActionPolicyLedger(task_id="test-timeout")
    tool = RemoteBizHttpTool(env, action_ledger=ledger)

    r1 = await tool.execute({
        "url": "http://shop.local:8080/api/v1/refunds",
        "method": "POST",
        "json_data": {"order_id": "ORD-1", "sku": "SKU-1", "amount": 500000},
    })
    assert r1.is_error
    assert len(env.calls) == 1

    # Second identical POST must NOT reach transport!
    r2 = await tool.execute({
        "url": "http://shop.local:8080/api/v1/refunds",
        "method": "POST",
        "json_data": {"order_id": "ORD-1", "sku": "SKU-1", "amount": 500000},
    })
    assert r2.is_error
    assert "READBACK_REQUIRED" in r2.content
    assert len(env.calls) == 1


@pytest.mark.asyncio
async def test_biz_http_enforces_scope_for_decisions_and_allows_valid_in_scope() -> None:
    """A2 2.2 / K02: Out-of-scope decision blocked before transport; valid in-scope succeeds."""
    env = _FakeEnv()
    ledger = ActionPolicyLedger(task_id="test-scope-http")
    ledger.register_scope(
        Scope(operation="chung-tu_decision", allowed_ids={"DN-100", "DN-101"}, excluded_ids={"DN-999"}, complete=True)
    )
    tool = RemoteBizHttpTool(env, action_ledger=ledger)

    # Out of scope -> blocked before transport!
    r_bad = await tool.execute({"url": "http://erp.local:8080/admin/chung-tu/DN-999/duyet", "method": "POST"})
    assert r_bad.is_error
    assert "OUT_OF_SCOPE" in r_bad.content
    assert len(env.calls) == 0

    # Valid in-scope -> reaches transport!
    r_ok = await tool.execute({"url": "http://erp.local:8080/admin/chung-tu/DN-100/duyet", "method": "POST"})
    assert not r_ok.is_error
    assert len(env.calls) == 1


@pytest.mark.asyncio
async def test_shared_ledger_blocks_second_channel_instance() -> None:
    """Two RemoteBizHttpTool instances sharing one ledger (e.g. main biz_http + B2B tool) share locks."""
    env = _FakeEnv()
    shared = ActionPolicyLedger(task_id="test-two-tools")
    t1 = RemoteBizHttpTool(env, action_ledger=shared)
    t2 = RemoteBizHttpTool(env, action_ledger=shared)

    r1 = await t1.execute({
        "url": "http://mail.local:8080/mail/send",
        "method": "POST",
        "json_data": {"to": "c@example.test", "in_reply_to": "M-777", "body": "First"},
    })
    assert not r1.is_error
    r2 = await t2.execute({
        "url": "http://mail.local:8080/mail/send",
        "method": "POST",
        "json_data": {"to": "c@example.test", "in_reply_to": "M-777", "body": "Second"},
    })
    assert r2.is_error
    assert len(env.calls) == 1


@pytest.mark.asyncio
async def test_write_file_blocks_scratch_in_output_but_allows_tmp_and_requested_md() -> None:
    """A2 2.4 / K13 / K22: Scratch notes blocked in /app/output; allowed in /tmp and when explicitly requested."""
    env = _FakeEnv()
    writer = RemoteWriteFileTool(env, expected_output_paths=["/app/output/answer.json", "/app/output/bao_cao.md"])

    r_scratch = await writer.execute({"path": "/app/output/quy_che_ghi_chu.txt", "content": "note"})
    assert r_scratch.is_error and "INVALID_OUTPUT" in r_scratch.content
    assert len(env.calls) == 0

    r_md_scratch = await writer.execute({"path": "/app/output/quy_che_da_doc.md", "content": "note"})
    assert r_md_scratch.is_error and "INVALID_OUTPUT" in r_md_scratch.content
    assert len(env.calls) == 0

    # /tmp scratch is ALWAYS allowed
    r_tmp = await writer.execute({"path": "/tmp/quy_che_ghi_chu.txt", "content": "note"})
    assert not r_tmp.is_error

    # Legitimate requested markdown in /app/output is allowed
    r_req_md = await writer.execute({"path": "/app/output/bao_cao.md", "content": "# Report"})
    assert not r_req_md.is_error
    assert len(env.calls) == 2


def test_extract_mail_obligation_handles_form_and_url() -> None:
    info = extract_mail_obligation("http://mail.local:8080/mail/M-304/reply", {"body": "Hi", "to": "x@y.test"})
    assert info["is_mail_write"] is True
    assert info["parent_id"] == "M-304"
    assert info["recipient"] == "x@y.test"


@pytest.mark.asyncio
async def test_biz_http_get_readback_confirms_sent_uncertain_mail_reply() -> None:
    """K01 fix: GET /erp?m=thu showing sent-mail table flips mail_reply from sent_uncertain to confirmed."""
    responses = [
        _FakeExecResult(return_code=0, stdout="HTTP 200 | POST http://mail.local:8080/erp?m=thu&da_luu=1", stderr=""),
        _FakeExecResult(
            return_code=0,
            stdout=(
                "HTTP 200 | GET http://mail.local:8080/erp?m=thu | Content-Type: text/html\n"
                "### Title: Thư điện tử\n### Thư đã gửi:\nRe: Thư mời nộp hồ sơ | moi.thau@dautu-khach.vn"
            ),
            stderr="",
        ),
    ]
    env = _FakeEnv(responses)
    ledger = ActionPolicyLedger(task_id="test_k01_get")
    tool = RemoteBizHttpTool(env, action_ledger=ledger)

    r1 = await tool.execute({
        "url": "http://mail.local:8080/erp?m=thu&hanh_dong=gui",
        "method": "POST",
        "form_data": {"in_reply_to": "M-401", "to": "moi.thau@dautu-khach.vn", "body": "Số tài liệu hợp lệ: 4"},
    })
    assert not r1.is_error
    assert ledger.reconcile().status == "readback_required"

    r2 = await tool.execute({"url": "http://mail.local:8080/erp?m=thu", "method": "GET"})
    assert not r2.is_error
    assert ledger.reconcile().status == "confirmed"
    assert ledger.snapshot_summary()["by_state"].get("confirmed") == 1
