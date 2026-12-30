"""Tests for v0.16.0 P0 T02, T03, T04 and P2 T19: telemetry breakdown, unsent vs sent timeouts, circuit breaker, Private per-model caps."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from vnpt_harness.config import HarnessConfig
from vnpt_harness.llm.gateway import OpenAIGatewayProvider
from vnpt_harness.llm.quota import LocalQuotaDeadlineError, MinuteBudget
from vnpt_harness.llm.router import RoutingContext, ThreeTierRouter
from vnpt_harness.llm.telemetry import GatewayTelemetry
from vnpt_harness.types import ConversationMessage, LLMResponse, ModelTier, TokenUsage


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    async def sleep(self, dt: float) -> None:
        self.sleeps.append(dt)
        self.now += dt


def _make_config() -> HarnessConfig:
    return HarnessConfig(
        base_url="http://mock.vnpt.local/v1",
        api_key="test-key",
        model_pro="vnptai-hackathon-2026/v-pro",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_flash="vnptai-hackathon-2026/v-flash",
        default_orchestrator_tier="pro",
        gateway_stream=False,
    )


async def test_t02_t04_wait_breakdown_no_double_counting_and_exact_prediction():
    clock = FakeClock(0.0)
    tel = GatewayTelemetry()
    budget = MinuteBudget(
        requests=3,
        tokens=90_000,
        tier_tokens={"pro": 50_000, "swift": 63_000},
        spacing=2.0,
        clock=lambda: clock.now,
        sleep=clock.sleep,
    )

    # 1. Book two Pro requests (2x25K = 50K -> hits pro tier cap)
    s1 = await budget.reserve(25_000, deadline=300.0, tier="pro", on_wait=tel.record_wait)
    assert s1.sent == 0.0
    clock.now = 10.0
    s2 = await budget.reserve(25_000, deadline=300.0, tier="pro", on_wait=tel.record_wait)
    assert s2.sent == 10.0

    # Next Pro request must wait for tier TPM until s1 expires at 60.05
    pred = budget.wait_seconds_for(25_000, "pro")
    assert pred == pytest.approx(50.05, abs=1e-6)
    t_before = clock.now
    s3 = await budget.reserve(25_000, deadline=300.0, tier="pro", on_wait=tel.record_wait)
    assert (clock.now - t_before) == pytest.approx(pred, abs=1e-6)
    assert s3.sent == pytest.approx(60.05, abs=1e-6)
    assert tel.tpm_tier_wait_s == pytest.approx(50.05, abs=1e-6)
    assert tel.rpm_wait_s == 0.0
    assert tel.tpm_total_wait_s == 0.0

    # Book 2 more tiny requests to hit RPM=3 within 60s
    clock.now = 65.0
    await budget.reserve(1_000, deadline=300.0, tier="swift", on_wait=tel.record_wait)
    clock.now = 70.0
    # RPM window now has s2(10.0) pruned? No, 70-60=10 -> s2 pruned! Window has s3(60.05), swift(65.0)
    await budget.reserve(1_000, deadline=300.0, tier="swift", on_wait=tel.record_wait)
    # Now window has 3 slots: 60.05, 65.0, 70.0 -> 4th request hits RPM wait until 60.05+60.05=120.10
    clock.now = 75.0
    await budget.reserve(1_000, deadline=300.0, tier="swift", on_wait=tel.record_wait)
    assert tel.rpm_wait_s > 0.0

    # Total quota_wait_s equals sum of sub-buckets (no double counting)
    summary = tel.summary()
    wb = summary["wait_breakdown_s"]
    bucket_sum = wb["rpm"] + wb["tpm_total"] + wb["tpm_tier"] + wb["pacing"] + wb["unclassified"]
    assert summary["quota_wait_s"] == pytest.approx(bucket_sum, abs=0.01)


async def test_t03_unsent_local_quota_errors_never_open_pro_circuit_breaker():
    cfg = _make_config()
    gw = OpenAIGatewayProvider(base_url=cfg.base_url, api_key=cfg.api_key, client=object())
    router = ThreeTierRouter(cfg, gw)

    calls: list[str] = []

    async def fake_complete(**kwargs):
        calls.append(kwargs["tier"].value)
        if kwargs["tier"] == ModelTier.PRO:
            raise LocalQuotaDeadlineError("Quota wait exceeds remaining task time", reason="quota_wait_exceeds_deadline")
        return LLMResponse(text="ok", tool_calls=[], finish_reason="stop", usage=TokenUsage(100, 20), model=kwargs["model"], tier=ModelTier.SWIFT)

    gw.complete = fake_complete  # type: ignore[method-assign]
    msgs = [ConversationMessage(role="user", content="test")]

    # Even 3 consecutive unsent local quota aborts MUST NOT open the Pro circuit breaker!
    for turn in (1, 2, 3):
        resp = await router.complete_orchestrator(
            messages=msgs,
            system_prompt="sys",
            tools=[],
            ctx=RoutingContext(turn=turn, deadline_monotonic=time.monotonic() + 120.0),
        )
        assert resp.tier == ModelTier.SWIFT
        assert router.pro_circuit_open is False
        assert gw.telemetry.pro_circuit_opens == 0

    # Same for Critic unsent local quota aborts
    for _ in range(3):
        verdict = await router.run_critic(
            task_prompt="task",
            contract_block="contract",
            artifacts_evidence="ev",
            action_summary="act",
            deadline_monotonic=time.monotonic() + 120.0,
        )
        assert verdict is not None
        assert router.pro_circuit_open is False
        assert gw.telemetry.pro_circuit_opens == 0

    # Now simulate 2 REAL sent network TimeoutErrors -> MUST open Pro circuit breaker!
    async def fake_real_timeout(**kwargs):
        if kwargs["tier"] == ModelTier.PRO:
            raise TimeoutError("real gateway read timeout")
        return LLMResponse(text="ok", tool_calls=[], finish_reason="stop", usage=TokenUsage(100, 20), model=kwargs["model"], tier=ModelTier.SWIFT)

    gw.complete = fake_real_timeout  # type: ignore[method-assign]
    await router.complete_orchestrator(
        messages=msgs, system_prompt="sys", tools=[], ctx=RoutingContext(turn=4, deadline_monotonic=time.monotonic() + 120.0)
    )
    assert router.pro_circuit_open is False
    await router.complete_orchestrator(
        messages=msgs, system_prompt="sys", tools=[], ctx=RoutingContext(turn=5, deadline_monotonic=time.monotonic() + 120.0)
    )
    assert router.pro_circuit_open is True
    assert gw.telemetry.pro_circuit_opens == 1


async def test_t03_sent_timeout_preserves_slot_tokens_while_unsent_zeroes_slot(monkeypatch):
    clock = FakeClock(0.0)
    budget = MinuteBudget(requests=20, tokens=190_000, tier_tokens={"pro": 50_000}, spacing=0.0, clock=lambda: clock.now, sleep=clock.sleep)
    gw = OpenAIGatewayProvider(base_url="http://mock", api_key="k", client=object(), minute_budget=budget, default_stream=False)

    # 1. Unsent abort (insufficient HTTP budget < 15s for Pro) -> slot tokens zeroed, unsent_local_aborts += 1, timeouts unchanged
    with pytest.raises(LocalQuotaDeadlineError):
        await gw.complete(
            model="vnptai-hackathon-2026/v-pro",
            tier=ModelTier.PRO,
            messages=[ConversationMessage(role="user", content="hi")],
            system_prompt="sys",
            deadline_monotonic=time.monotonic() + 10.0,
        )
    assert gw.telemetry.unsent_local_aborts == 1
    assert gw.telemetry.sent_network_timeouts == 0
    assert gw.telemetry.timeouts == 0
    assert all(r.tokens == 0 for r in budget._window)

    # 2. Real sent timeout during _dispatch -> slot tokens PRESERVED (counts toward BTC quota!), sent_network_timeouts += 1
    async def hanging_call(**_kwargs):
        raise TimeoutError("server hang")

    monkeypatch.setattr(gw, "_call_non_streaming", hanging_call)
    with pytest.raises(TimeoutError) as exc_info:
        await gw.complete(
            model="vnptai-hackathon-2026/v-pro",
            tier=ModelTier.PRO,
            messages=[ConversationMessage(role="user", content="hi")],
            system_prompt="sys",
            deadline_monotonic=time.monotonic() + 60.0,
        )
    assert not isinstance(exc_info.value, LocalQuotaDeadlineError)
    assert gw.telemetry.sent_network_timeouts == 1
    assert gw.telemetry.timeouts == 1
    assert any(r.tokens > 0 for r in budget._window)


async def test_t04_both_tiers_exceed_deadline_stops_without_pingpong():
    clock = FakeClock(0.0)
    budget = MinuteBudget(
        requests=20,
        tokens=190_000,
        tier_tokens={"pro": 50_000, "swift": 63_000},
        spacing=0.0,
        clock=lambda: clock.now,
        sleep=clock.sleep,
    )
    # Fill both Pro and Swift buckets at t=0 so both require ~60s wait
    await budget.reserve(49_000, deadline=300.0, tier="pro")
    await budget.reserve(62_000, deadline=300.0, tier="swift")

    cfg = _make_config()
    gw = OpenAIGatewayProvider(base_url=cfg.base_url, api_key=cfg.api_key, client=object(), minute_budget=budget)
    router = ThreeTierRouter(cfg, gw)

    called = 0

    async def should_not_be_called(**_kwargs):
        nonlocal called
        called += 1
        return LLMResponse(text="x", tool_calls=[], finish_reason="stop", usage=TokenUsage(10, 5), model="m", tier=ModelTier.PRO)

    gw.complete = should_not_be_called  # type: ignore[method-assign]
    with pytest.raises(LocalQuotaDeadlineError) as ei:
        await router.complete_orchestrator(
            messages=[ConversationMessage(role="user", content="x" * 6000)],
            system_prompt="sys",
            tools=[],
            ctx=RoutingContext(turn=5, deadline_monotonic=time.monotonic() + 20.0, task_deadline_monotonic=time.monotonic() + 20.0),
        )
    assert ei.value.reason == "both_tiers_exceed_deadline"
    assert called == 0


async def test_t19_private_per_model_caps_concurrency_and_task_isolation(monkeypatch):
    # Test each Private per-model cap independently + total 290K cap
    clock = FakeClock(0.0)
    priv = MinuteBudget.for_private(spacing=0.0, clock=lambda: clock.now, sleep=clock.sleep)
    assert priv.requests == 30
    assert priv.tokens == 290_000
    assert priv.tier_cap("flash") == 114_000
    assert priv.tier_cap("swift") == 95_000
    assert priv.tier_cap("pro") == 76_000

    # Pro hits 76K cap while Swift & Flash remain open
    await priv.reserve(70_000, deadline=300.0, tier="pro")
    assert priv.wait_seconds_for(10_000, "pro") == pytest.approx(60.05, abs=1e-6)
    assert priv.wait_seconds_for(90_000, "swift") == 0.0
    await priv.reserve(90_000, deadline=300.0, tier="swift")
    assert priv.wait_seconds_for(10_000, "swift") == pytest.approx(60.05, abs=1e-6)
    assert priv.wait_seconds_for(110_000, "flash") == 0.0
    await priv.reserve(110_000, deadline=300.0, tier="flash")
    # Now total used = 70K + 90K + 110K = 270K -> 25K exceeds total 290K even on a new tier
    assert priv.wait_seconds_for(25_000, "other") == pytest.approx(60.05, abs=1e-6)

    # Two independent Private tasks have completely isolated budgets
    priv_task_2 = MinuteBudget.for_private(spacing=0.0, clock=lambda: clock.now, sleep=clock.sleep)
    assert priv_task_2.wait_seconds_for(75_000, "pro") == 0.0

    # 6 concurrent requests are capped at 5 in-flight via semaphore
    live = MinuteBudget.for_private(spacing=0.0)
    gw = OpenAIGatewayProvider(base_url="http://mock", api_key="k", client=object(), minute_budget=live)
    in_flight = 0
    peak = 0

    async def slow_call(**_kwargs):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        try:
            await asyncio.sleep(0.03)
            return SimpleNamespace(usage=TokenUsage(100, 10), latency_ms=0.0)
        finally:
            in_flight -= 1

    monkeypatch.setattr(gw, "_call_non_streaming", slow_call)
    await asyncio.gather(
        *(
            gw.complete(
                model="vnptai-hackathon-2026/v-pro",
                tier=ModelTier.PRO,
                messages=[ConversationMessage(role="user", content=f"q{i}")],
                system_prompt="sys",
                max_tokens=100,
            )
            for i in range(6)
        )
    )
    assert peak == 5
