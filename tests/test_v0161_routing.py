"""Tests for A6: Routing hooks (default OFF parity with v0.16.0, Variant C & D toggles, telemetry)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from vnpt_harness.config import HarnessConfig
from vnpt_harness.llm.router import RoutingContext, ThreeTierRouter
from vnpt_harness.llm.telemetry import GatewayTelemetry
from vnpt_harness.types import ConversationMessage, LLMResponse, ModelTier, TokenUsage


class _FakeBudget:
    def __init__(self, pro_wait: float = 0.0, swift_wait: float = 0.0) -> None:
        self.tier_tokens = {"pro": 50_000, "swift": 63_000, "flash": 76_000}
        self._pro_wait = pro_wait
        self._swift_wait = swift_wait

    def tier_cap(self, tier: str) -> int:
        return self.tier_tokens.get(tier, 50_000)

    def wait_seconds_for(self, tokens: int, tier: str) -> float:
        return self._pro_wait if tier == "pro" else self._swift_wait


class _FakeGateway:
    def __init__(self, budget: _FakeBudget) -> None:
        self._minute_budget = budget
        self.telemetry = GatewayTelemetry()
        self.allow_image_attachments = True
        self.last_calls: list[dict[str, Any]] = []

    async def complete(self, **kwargs: Any) -> LLMResponse:
        self.last_calls.append(dict(kwargs))
        return LLMResponse(
            text="ok",
            tool_calls=[],
            finish_reason="stop",
            model=kwargs["model"],
            tier=kwargs["tier"],
            usage=TokenUsage(input_tokens=1000, output_tokens=50),
        )


def _make_cfg(tmp_path: Path) -> HarnessConfig:
    return HarnessConfig(
        base_url="https://vnpt.local/v1",
        api_key="test",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
        default_orchestrator_tier="pro",
        pro_routine_effort="off",
        pro_deep_effort="medium",
        swift_enable_thinking=True,
        cwd=tmp_path,
        log_dir=tmp_path,
    )


@pytest.mark.asyncio
async def test_default_off_keeps_exact_v0160_routing_and_logs_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A6 acceptance: with all new toggles OFF, routing matches 0.16.0 and records telemetry."""
    monkeypatch.delenv("VNPT_PRO_LOW_ON_DECISION", raising=False)
    monkeypatch.delenv("VNPT_PREFER_PRO_HIGH_RISK", raising=False)
    monkeypatch.delenv("VNPT_DISABLE_PRO_SWIFT_SHIFT", raising=False)

    gw = _FakeGateway(_FakeBudget(pro_wait=25.0, swift_wait=0.0))
    router = ThreeTierRouter(_make_cfg(tmp_path), gw)  # type: ignore[arg-type]

    # Routine non-GUI turn with pro_wait=25s > 20s shifts to SWIFT just like v0.16.0
    ctx = RoutingContext(turn=4, is_gui_task=False, step_phase="high_risk_decision")
    resp = await router.complete_orchestrator(
        messages=[ConversationMessage(role="user", content="hi")],
        system_prompt="sys",
        tools=[],
        ctx=ctx,
    )
    assert resp.tier == ModelTier.SWIFT
    summary = gw.telemetry.summary()
    assert summary["routing_shift_counts"]["wait_threshold"] == 1
    assert summary["routing_decisions_tail"][-1]["phase"] == "high_risk_decision"


@pytest.mark.asyncio
async def test_variant_c_pro_low_only_when_already_on_pro(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A6 6.3 Variant C: VNPT_PRO_LOW_ON_DECISION=true enables low effort ONLY on Pro decision steps."""
    monkeypatch.setenv("VNPT_PRO_LOW_ON_DECISION", "true")
    monkeypatch.delenv("VNPT_PREFER_PRO_HIGH_RISK", raising=False)

    gw = _FakeGateway(_FakeBudget(pro_wait=5.0, swift_wait=0.0))
    router = ThreeTierRouter(_make_cfg(tmp_path), gw)  # type: ignore[arg-type]

    # High-risk decision on Pro -> effort='low'
    await router.complete_orchestrator(
        messages=[ConversationMessage(role="user", content="decide")],
        system_prompt="sys",
        tools=[],
        ctx=RoutingContext(turn=4, step_phase="high_risk_decision"),
    )
    assert gw.last_calls[-1]["tier"] == ModelTier.PRO
    assert gw.last_calls[-1]["reasoning_effort"] == "low"

    # Routine read step on Pro -> effort stays None ("off")
    await router.complete_orchestrator(
        messages=[ConversationMessage(role="user", content="read")],
        system_prompt="sys",
        tools=[],
        ctx=RoutingContext(turn=5, step_phase="read"),
    )
    assert gw.last_calls[-1]["tier"] == ModelTier.PRO
    assert gw.last_calls[-1]["reasoning_effort"] is None


@pytest.mark.asyncio
async def test_variant_d_prefer_pro_on_high_risk_keeps_pro_with_baseline_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A6 6.3 Variant D: VNPT_PREFER_PRO_HIGH_RISK=true keeps Pro at pro_wait=25s with baseline effort=None."""
    monkeypatch.delenv("VNPT_PRO_LOW_ON_DECISION", raising=False)
    monkeypatch.setenv("VNPT_PREFER_PRO_HIGH_RISK", "true")

    gw = _FakeGateway(_FakeBudget(pro_wait=25.0, swift_wait=0.0))
    router = ThreeTierRouter(_make_cfg(tmp_path), gw)  # type: ignore[arg-type]

    await router.complete_orchestrator(
        messages=[ConversationMessage(role="user", content="write")],
        system_prompt="sys",
        tools=[],
        ctx=RoutingContext(turn=4, step_phase="write"),
    )
    assert gw.last_calls[-1]["tier"] == ModelTier.PRO
    assert gw.last_calls[-1]["reasoning_effort"] is None  # effort unchanged from baseline B!
