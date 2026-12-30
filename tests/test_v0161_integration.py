"""Tests for A0: End-to-end integration of shared ActionPolicyLedger across loop, registry, transport, and verifier (v0.16.1)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.action_policy import ActionPolicyLedger, Observation
from vnpt_harness.core.loop import BuilderAgentLoop
from vnpt_harness.llm.router import TokenLedger
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.tools.remote_tools import RemoteBizHttpTool
from vnpt_harness.types import LLMResponse, ModelTier, TokenUsage, ToolCall


@dataclass
class _ExecRes:
    return_code: int = 0
    stdout: str = "HTTP 200 OK"
    stderr: str = ""


class _FakeEnv:
    def __init__(self, responses: list[_ExecRes] | None = None) -> None:
        self.commands: list[str] = []
        self._responses = list(responses or [])

    async def exec(self, command: str, timeout_sec: int = 30) -> _ExecRes:
        self.commands.append(command)
        if self._responses:
            return self._responses.pop(0)
        return _ExecRes()


class _ScriptedRouter:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.ledger = TokenLedger()
        self._gateway = None
        self.pro_fallbacks: list[dict[str, object]] = []

    async def complete_orchestrator(self, **kwargs: Any) -> LLMResponse:
        if self._responses:
            return self._responses.pop(0)
        return LLMResponse(
            text="Hoàn tất.",
            tool_calls=[],
            finish_reason="stop",
            model="vnptai-hackathon-2026/v-pro",
            tier=ModelTier.PRO,
            usage=TokenUsage(input_tokens=100, output_tokens=20),
        )


def _cfg(tmp_path: Path) -> HarnessConfig:
    return HarnessConfig(
        base_url="https://vnpt.local/v1",
        api_key="test",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
        enable_critic=False,
        max_turns=10,
        cwd=tmp_path,
        log_dir=tmp_path,
    )


@pytest.mark.asyncio
async def test_integration_same_turn_two_channels_hit_transport_only_once_and_tasks_isolated(tmp_path: Path) -> None:
    """A0 acceptance: Full loop + registry + shared ledger -> two writes to same thread hit transport once; second task isolated."""
    env = _FakeEnv()
    ledger1 = ActionPolicyLedger(task_id="sim-task-1")
    reg = ToolRegistry()
    reg.register(RemoteBizHttpTool(env, action_ledger=ledger1))

    # Turn 1: sends two POSTs to same thread M-401 with different bodies in the SAME turn -> only 1 hits transport!
    # Turn 2: GET readback + finalize.
    router = _ScriptedRouter([
        LLMResponse(
            text="",
            tool_calls=[
                ToolCall(
                    id="tc1",
                    name="biz_http",
                    arguments={
                        "url": "http://mail.local:8080/mail/send",
                        "method": "POST",
                        "json_data": {"to": "v@example.test", "in_reply_to": "M-401", "body": "Body A"},
                    },
                ),
                ToolCall(
                    id="tc2",
                    name="biz_http",
                    arguments={
                        "url": "http://mail.local:8080/mail/send",
                        "method": "POST",
                        "json_data": {"to": "v@example.test", "in_reply_to": "M-401", "body": "Body B"},
                    },
                ),
            ],
            finish_reason="tool_calls",
            model="vnptai-hackathon-2026/v-pro",
            tier=ModelTier.PRO,
            usage=TokenUsage(input_tokens=500, output_tokens=80),
        ),
        LLMResponse(
            text="",
            tool_calls=[
                ToolCall(id="tc3", name="biz_http", arguments={"url": "http://mail.local:8080/mail/outbox", "method": "GET"}),
            ],
            finish_reason="tool_calls",
            model="vnptai-hackathon-2026/v-pro",
            tier=ModelTier.PRO,
            usage=TokenUsage(input_tokens=600, output_tokens=30),
        ),
        LLMResponse(
            text="Xong.",
            tool_calls=[],
            finish_reason="stop",
            model="vnptai-hackathon-2026/v-pro",
            tier=ModelTier.PRO,
            usage=TokenUsage(input_tokens=650, output_tokens=15),
        ),
    ])

    # Confirm the outbox observation after GET so Stage A ledger reconciles cleanly
    async def _stage_a_probe() -> dict[str, Any]:
        ledger1.observe(Observation(action_key="mail_reply:thread=m-401", observed_id="outbox-1", exists=True))
        return {"issues": [], "evidence_blocks": ["ok"]}

    loop = BuilderAgentLoop(
        config=_cfg(tmp_path),
        router=router,  # type: ignore[arg-type]
        tools=reg,
        system_prompt="sys",
        trace_file=tmp_path / "trace.jsonl",
        remote_stage_a_checker=_stage_a_probe,
        action_ledger=ledger1,
        agent_version="0.16.1",
    )
    await loop.run("Gửi phản hồi thư M-401")

    # Transport called exactly TWICE: 1 POST (Body A) + 1 GET (outbox); Body B was blocked pre-dispatch!
    assert len(env.commands) == 2
    snap = ledger1.snapshot_summary()
    assert snap["blocked_events"] == 1
    assert "mail_reply:thread=m-401" in snap["confirmed_keys"]

    # Task 2 with the exact same entity ID M-401 has its own fresh ledger and succeeds!
    env2 = _FakeEnv()
    ledger2 = ActionPolicyLedger(task_id="sim-task-2")
    biz2 = RemoteBizHttpTool(env2, action_ledger=ledger2)
    r2 = await biz2.execute({
        "url": "http://mail.local:8080/mail/send",
        "method": "POST",
        "json_data": {"to": "v@example.test", "in_reply_to": "M-401", "body": "Fresh task"},
    })
    assert not r2.is_error
    assert len(env2.commands) == 1


@pytest.mark.asyncio
async def test_integration_failed_write_in_turn_invalidates_dependent_write_same_turn(tmp_path: Path) -> None:
    """A0 0.3: A failed mutating call in a multi-tool turn blocks follow-up writes in that same turn."""
    env = _FakeEnv([_ExecRes(return_code=1, stdout="", stderr="HTTP 500 Internal Error")])
    ledger = ActionPolicyLedger(task_id="sim-invalidate")
    reg = ToolRegistry()
    reg.register(RemoteBizHttpTool(env, action_ledger=ledger))

    router = _ScriptedRouter([
        LLMResponse(
            text="",
            tool_calls=[
                ToolCall(
                    id="tc1",
                    name="biz_http",
                    arguments={"url": "http://shop.local:8080/api/v1/orders/ORD-1/approve", "method": "POST"},
                ),
                ToolCall(
                    id="tc2",
                    name="biz_http",
                    arguments={"url": "http://shop.local:8080/api/v1/orders/ORD-2/approve", "method": "POST"},
                ),
            ],
            finish_reason="tool_calls",
            model="vnptai-hackathon-2026/v-pro",
            tier=ModelTier.PRO,
            usage=TokenUsage(input_tokens=400, output_tokens=60),
        ),
        LLMResponse(
            text="Dừng đọc lại.",
            tool_calls=[],
            finish_reason="stop",
            model="vnptai-hackathon-2026/v-pro",
            tier=ModelTier.PRO,
            usage=TokenUsage(input_tokens=450, output_tokens=15),
        ),
    ])

    loop = BuilderAgentLoop(
        config=_cfg(tmp_path),
        router=router,  # type: ignore[arg-type]
        tools=reg,
        system_prompt="sys",
        trace_file=tmp_path / "trace2.jsonl",
        action_ledger=ledger,
        agent_version="0.16.1",
    )
    await loop.run("Duyệt đơn")
    # Only the first failed POST reached transport; the second dependent POST in the same turn was blocked!
    assert len(env.commands) == 1
