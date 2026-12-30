import asyncio
import time
from types import SimpleNamespace

import pytest

from vnpt_harness.llm.gateway import OpenAIGatewayProvider
from vnpt_harness.llm.quota import MinuteBudget
from vnpt_harness.types import ConversationMessage, ModelTier, TokenUsage


class Clock:
    now = 0.0

    async def sleep(self, seconds):
        self.now += seconds


async def test_rpm_and_tpm_are_shared_across_tiers():
    clock = Clock()
    window = MinuteBudget(clock=lambda: clock.now, sleep=clock.sleep)
    slots = await asyncio.gather(*(window.reserve(1, None) for _ in range(21)))
    assert slots[19].sent == 0
    assert 60 < slots[20].sent < 61
    slots[20].tokens = 189_999
    with pytest.raises(TimeoutError):
        await window.reserve(2, 90)
    assert (await window.reserve(2, 140)).sent >= 120


async def test_reserve_actual_usage_and_switch_model(monkeypatch):
    clock = Clock()
    window = MinuteBudget(clock=lambda: clock.now, sleep=clock.sleep, tokens=1000)
    seen = []

    async def reply(**kwargs):
        seen.append((kwargs["model"], clock.now))
        return SimpleNamespace(usage=TokenUsage(820, 80))

    for tier in (ModelTier.PRO, ModelTier.SWIFT):
        provider = OpenAIGatewayProvider(base_url="http://mock", api_key="test", client=object(), minute_budget=window)
        monkeypatch.setattr(provider, "_call_non_streaming", reply)
        await provider.complete(model=tier.value, tier=tier, max_tokens=100, system_prompt="",
                                messages=[ConversationMessage(role="user", content="Hello")])
    assert seen[0][1] == 0 and seen[1][1] >= 60


async def test_private_task_quota_isolation():
    clock = Clock()
    first = MinuteBudget(clock=lambda: clock.now, sleep=clock.sleep, spacing=3.05)
    second = MinuteBudget(clock=lambda: clock.now, sleep=clock.sleep, spacing=3.05)
    await first.reserve(120_000, 90)
    first.defer(40)
    assert (await second.reserve(120_000, 20)).sent == 0
    with pytest.raises(TimeoutError):
        await first.reserve(200, 15)
    assert (await second.reserve(200, 15)).sent == 0
    assert (await first.reserve(200, 90)).sent == 40
    assert (await first.reserve(200, 90)).sent == pytest.approx(43.05)


async def test_invalid_second_review_preserves_prior_defect(tmp_path):
    from vnpt_harness.core.plan_state import TaskContract
    from vnpt_harness.core.verifier import TwoStageVerifier
    from vnpt_harness.llm.router import CriticVerdict

    verdicts = iter([
        CriticVerdict(False, "FAIL", ["amount mismatch"]),
        CriticVerdict(False, "UNCERTAIN", ["Phản hồi Critic không hợp lệ: JSON"]),
    ])

    class Router:
        async def run_critic(self, **kwargs):
            return next(verdicts)

    checker = TwoStageVerifier(cwd=tmp_path, task_text="review", contract=TaskContract(), router=Router())
    checker.note_tool_execution("biz_http", {"method": "GET"}, "initial", False)
    assert (await checker.verify_before_finish()).should_retry
    checker.note_tool_execution("biz_http", {"method": "GET"}, "rechecked", False)
    result = await checker.verify_before_finish()
    assert "amount mismatch" in result.defects
    assert not result.passed and not result.should_retry


async def test_short_review_requires_explicit_critic_pass():
    from vnpt_harness.config import HarnessConfig
    from vnpt_harness.llm.router import ThreeTierRouter

    class Gateway:
        async def complete(self, **kwargs):
            assert not kwargs["stream"] and kwargs["reasoning_effort"] is None
            return SimpleNamespace(usage=TokenUsage(800, 90), text='{"verdict":"FAIL","defects":["missing data"]}')

    cfg = HarnessConfig(base_url="http://mock", api_key="test", model_flash="flash",
                        model_pro="vnptai-hackathon-2026/v-pro", model_swift="swift")
    verdict = await ThreeTierRouter(cfg, Gateway()).run_critic(
        task_prompt="review", contract_block="", artifacts_evidence="x", action_summary="y",
        deadline_monotonic=time.monotonic() + 60,
    )
    assert not verdict.passed and verdict.defects == ["missing data"]


async def test_multi_expiry_per_tier_exact_wait_and_reserve():
    """Exact regression from v0154-ab-private-audit.md: two Pro reservations must expire."""
    clock = Clock()
    sleeps: list[float] = []

    async def recording_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.now += seconds

    budget = MinuteBudget.for_public(spacing=0.0, clock=lambda: clock.now, sleep=recording_sleep)
    assert budget.tier_cap("pro") == 50_000

    # Reservation 1: 10,000 at t=0.0
    clock.now = 0.0
    await budget.reserve(10_000, deadline=200.0, tier="pro")
    # Reservation 2: 39,000 at t=44.0
    clock.now = 44.0
    await budget.reserve(39_000, deadline=200.0, tier="pro")

    # At t=59.5, requesting 20,000 requires BOTH reservations to expire (44.0 + 60.05 - 59.5 = 44.55s)
    clock.now = 59.5
    predicted = budget.wait_seconds_for(20_000, "pro")
    assert predicted == pytest.approx(44.55, abs=0.01)

    t_before = clock.now
    slot = await budget.reserve(20_000, deadline=200.0, tier="pro")
    actual_slept = clock.now - t_before
    assert actual_slept == pytest.approx(44.55, abs=0.01)
    assert actual_slept == pytest.approx(predicted, abs=1e-9)
    assert len(sleeps) == 1
    assert slot.sent == pytest.approx(104.05, abs=0.01)


async def test_multi_expiry_shared_tpm_and_combined_rpm_tpm():
    """Multi-expiry on shared total TPM and combined RPM + shared TPM + per-tier TPM."""
    # 1. Shared total TPM multi-expiry
    clock = Clock()
    sleeps: list[float] = []

    async def recording_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.now += seconds

    budget = MinuteBudget(requests=20, tokens=50_000, spacing=0.0, clock=lambda: clock.now, sleep=recording_sleep)
    clock.now = 0.0
    await budget.reserve(10_000, deadline=200.0, tier="flash")
    clock.now = 10.0
    await budget.reserve(15_000, deadline=200.0, tier="swift")
    clock.now = 35.0
    await budget.reserve(20_000, deadline=200.0, tier="pro")

    # At t=50.0, used=45k; requesting 30k needs t=0 (10k) AND t=10 (15k) to expire -> 10.0 + 60.05 - 50.0 = 20.05s
    clock.now = 50.0
    predicted = budget.wait_seconds_for(30_000, "pro")
    assert predicted == pytest.approx(20.05, abs=0.01)

    t_before = clock.now
    slot = await budget.reserve(30_000, deadline=200.0, tier="pro")
    assert (clock.now - t_before) == pytest.approx(predicted, abs=1e-9)
    assert len(sleeps) == 1
    assert slot.sent == pytest.approx(70.05, abs=0.01)

    # 2. Combined RPM + shared TPM + per-tier TPM
    clock2 = Clock()
    sleeps2: list[float] = []

    async def recording_sleep2(seconds: float) -> None:
        sleeps2.append(seconds)
        clock2.now += seconds

    combo = MinuteBudget(
        requests=3,
        tokens=60_000,
        tier_tokens={"pro": 40_000, "swift": 40_000},
        spacing=0.0,
        clock=lambda: clock2.now,
        sleep=recording_sleep2,
    )
    # Slot 0: t=0.0, swift 10k
    clock2.now = 0.0
    await combo.reserve(10_000, deadline=200.0, tier="swift")
    # Slot 1: t=12.0, pro 20k
    clock2.now = 12.0
    await combo.reserve(20_000, deadline=200.0, tier="pro")
    # Slot 2: t=25.0, pro 18k
    clock2.now = 25.0
    await combo.reserve(18_000, deadline=200.0, tier="pro")

    # At t=30.0, requesting pro 25k:
    # - RPM (3/3): needs slot 0 -> t=60.05 (leaving slot 1+2 = 38k shared)
    # - Shared TPM (38k + 25k = 63k > 60k): needs slot 1 -> t=72.05 (leaving slot 2 = 18k shared, 18k pro)
    # - Per-tier Pro (18k + 25k = 43k > 40k): needs slot 2 -> t=85.05
    # Total exact delay = 85.05 - 30.0 = 55.05s
    clock2.now = 30.0
    pred_combo = combo.wait_seconds_for(25_000, "pro")
    assert pred_combo == pytest.approx(55.05, abs=0.01)

    t_before2 = clock2.now
    slot_combo = await combo.reserve(25_000, deadline=200.0, tier="pro")
    assert (clock2.now - t_before2) == pytest.approx(pred_combo, abs=1e-9)
    assert len(sleeps2) == 1
    assert slot_combo.sent == pytest.approx(85.05, abs=0.01)


async def test_private_budget_matches_btc_round2_and_enforces_max_concurrent(monkeypatch):
    """BTC Round 2 §6.3 + FAQ Câu 14: Private = 30 RPM, 290K TPM total, 114K/95K/76K per-tier, max 5 concurrent."""
    clock = Clock()
    priv = MinuteBudget.for_private(spacing=0.0, clock=lambda: clock.now, sleep=clock.sleep)
    assert priv.requests == 30
    assert priv.tokens == 290_000
    assert priv.tier_tokens == {"flash": 114_000, "swift": 95_000, "pro": 76_000}
    assert priv.max_concurrent == 5
    assert priv.tier_cap("pro") == 76_000
    assert priv.tier_cap("swift") == 95_000
    assert priv.tier_cap("flash") == 114_000

    # Explicit shared-only opt-out (tier_tokens={}) still supported
    shared_priv = MinuteBudget.for_private(spacing=0.0, tier_tokens={}, clock=lambda: clock.now, sleep=clock.sleep)
    assert shared_priv.tier_tokens == {}
    assert shared_priv.tier_cap("pro") is None
    for _ in range(10):
        assert shared_priv.wait_seconds_for(25_000, "pro") == 0.0
        slot = await shared_priv.reserve(25_000, deadline=200.0, tier="pro")
        assert slot.sent == 0.0

    # Explicit custom tier_tokens override kwarg is still supported
    custom_priv = MinuteBudget.for_private(tier_tokens={"pro": 72_000})
    assert custom_priv.tier_cap("pro") == 72_000
    assert custom_priv.max_concurrent == 5

    # OpenAIGatewayProvider must enforce <= 5 concurrent in-flight HTTP calls on Private
    live_budget = MinuteBudget.for_private(spacing=0.0)
    provider = OpenAIGatewayProvider(
        base_url="http://mock",
        api_key="test",
        client=object(),
        minute_budget=live_budget,
    )
    in_flight = 0
    peak_in_flight = 0

    async def slow_reply(**_kwargs):
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            await asyncio.sleep(0.03)
            return SimpleNamespace(usage=TokenUsage(100, 20), latency_ms=0.0)
        finally:
            in_flight -= 1

    monkeypatch.setattr(provider, "_call_non_streaming", slow_reply)
    results = await asyncio.gather(
        *(
            provider.complete(
                model="vnptai-hackathon-2026/v-pro",
                tier=ModelTier.PRO,
                max_tokens=100,
                system_prompt="",
                messages=[ConversationMessage(role="user", content=f"req {i}")],
            )
            for i in range(12)
        )
    )
    assert len(results) == 12
    assert peak_in_flight == 5
    assert in_flight == 0
