"""Unit tests for vnpt-builder-harness v0.15.2: Unified Per-Decision Budget & Flow Fixes."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from vnpt_harness import __version__
from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.context import ContextAndImagePruner
from vnpt_harness.core.loop import BuilderAgentLoop
from vnpt_harness.core.probe import EnvironmentInfo
from vnpt_harness.core.progress_guard import ProgressGuard
from vnpt_harness.llm.gateway import OpenAIGatewayProvider, estimate_request_tokens
from vnpt_harness.llm.quota import MinuteBudget
from vnpt_harness.llm.router import RoutingContext, ThreeTierRouter
from vnpt_harness.llm.telemetry import GatewayTelemetry
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.types import (
    ConversationMessage,
    ImageAttachment,
    LLMResponse,
    ModelTier,
    TokenUsage,
    ToolCall,
    ToolResult,
    ToolSpec,
)


def _make_vnpt_cfg(**overrides: Any) -> HarnessConfig:
    defaults: dict[str, Any] = {
        "base_url": "https://api.genai.vnpt.vn/llm/v1",
        "api_key": "test-key",
        "model_flash": "vnptai-hackathon-2026/v-flash",
        "model_swift": "vnptai-hackathon-2026/v-swift",
        "model_pro": "vnptai-hackathon-2026/v-pro",
        "default_orchestrator_tier": "pro",
    }
    defaults.update(overrides)
    return HarnessConfig(**defaults)


def test_version_is_0_15_x() -> None:
    assert __version__.startswith(("0.15.", "0.16."))


@pytest.mark.asyncio
async def test_estimate_request_tokens_includes_tools_and_images_and_matches_router_and_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    img = ImageAttachment(data_b64="AAAA", label="page1", width=1024, height=1024)
    tools = [
        ToolSpec(
            name="doc_ocr",
            description="Run local CPU OCR on scanned pages with full schema details.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to PDF or image"},
                    "pages": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["path"],
            },
        )
    ]
    msgs = [
        ConversationMessage(role="user", content="Trích xuất hóa đơn có ảnh đính kèm", images=[img]),
        ConversationMessage(
            role="assistant",
            content="Gọi công cụ",
            tool_calls=[ToolCall(id="c1", name="doc_ocr", arguments={"path": "/app/files/a.pdf", "pages": [1, 2]})],
        ),
    ]
    sys_prompt = "Hệ thống điều phối chuẩn xác."

    est_no_tools_no_imgs = estimate_request_tokens(
        messages=msgs, system_prompt=sys_prompt, tools=None, max_tokens=8192, allow_images=False
    )
    est_with_tools = estimate_request_tokens(
        messages=msgs, system_prompt=sys_prompt, tools=tools, max_tokens=8192, allow_images=False
    )
    est_full = estimate_request_tokens(
        messages=msgs, system_prompt=sys_prompt, tools=tools, max_tokens=8192, allow_images=True
    )
    assert est_with_tools > est_no_tools_no_imgs
    assert est_full - est_with_tools >= 1024

    # Verify Router's select_orchestrator_tier and Gateway's MinuteBudget.reserve receive the EXACT same estimate
    reserved_estimates: list[int] = []
    router_estimates: list[int] = []

    class _SpyBudget(MinuteBudget):
        async def reserve(self, estimate: int, deadline: float | None, tier: str | None = None):
            reserved_estimates.append(estimate)
            return await super().reserve(estimate, deadline, tier=tier)

    budget = _SpyBudget.for_public(spacing=0.0)
    gw = OpenAIGatewayProvider(base_url="http://mock/v1", api_key="k", client=object(), minute_budget=budget)  # type: ignore[arg-type]

    async def _fake_non_stream(**_kw: Any) -> LLMResponse:
        return LLMResponse(
            text="ok",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(100, 20),
            tier=ModelTier.PRO,
            model="vnptai-hackathon-2026/v-pro",
        )

    monkeypatch.setattr(gw, "_call_non_streaming", _fake_non_stream)
    cfg = _make_vnpt_cfg(max_response_tokens=8192)
    router = ThreeTierRouter(cfg, gw)

    orig_select = router.select_orchestrator_tier

    def _spy_select(ctx: RoutingContext, *, estimated_tokens: int = 12_000) -> ModelTier:
        router_estimates.append(estimated_tokens)
        return orig_select(ctx, estimated_tokens=estimated_tokens)

    monkeypatch.setattr(router, "select_orchestrator_tier", _spy_select)

    await router.complete_orchestrator(
        messages=msgs,
        system_prompt=sys_prompt,
        tools=tools,
        ctx=RoutingContext(turn=2),
    )

    assert router_estimates == [est_full]
    assert reserved_estimates == [est_full]


@pytest.mark.asyncio
async def test_unified_decision_deadline_never_exceeded_by_quota_plus_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = 1000.0
    clock_now = [base]

    async def fake_sleep(sec: float) -> None:
        clock_now[0] += sec

    budget = MinuteBudget.for_public(spacing=0.0, clock=lambda: clock_now[0], sleep=fake_sleep)
    # Book 45K at t=965 -> expires at t=1025.05, so a 10K call at t=1000 waits 25.05s
    clock_now[0] = base - 35.0
    await budget.reserve(45_000, deadline=base + 200.0, tier="pro")
    clock_now[0] = base

    gw = OpenAIGatewayProvider(base_url="http://mock/v1", api_key="k", client=object(), minute_budget=budget)  # type: ignore[arg-type]
    monkeypatch.setattr("vnpt_harness.llm.gateway.time.monotonic", lambda: clock_now[0])
    captured_timeouts: list[float] = []

    async def fake_wait_for(coro, timeout):
        captured_timeouts.append(timeout)
        return await coro

    async def fake_non_stream(**_kw: Any) -> LLMResponse:
        return LLMResponse(
            text="ok",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(10_000, 100),
            tier=ModelTier.PRO,
            model="vnptai-hackathon-2026/v-pro",
        )

    monkeypatch.setattr("vnpt_harness.llm.gateway.asyncio.wait_for", fake_wait_for)
    monkeypatch.setattr(gw, "_call_non_streaming", fake_non_stream)

    decision_deadline = base + 60.0  # 60s unified decision window
    await gw.complete(
        model="vnptai-hackathon-2026/v-pro",
        tier=ModelTier.PRO,
        messages=[ConversationMessage(role="user", content="x" * 24_000)],
        system_prompt="sys",
        max_tokens=4096,
        reasoning_effort="medium",  # adaptive cold default is 75s, MUST clamp to remaining decision budget!
        deadline_monotonic=decision_deadline,
        quota_deadline_monotonic=None,
    )

    quota_elapsed = clock_now[0] - base
    assert quota_elapsed == pytest.approx(25.05, abs=0.1)
    assert captured_timeouts
    # Quota wait (25.05s) + HTTP timeout (~32.95s) MUST stay strictly within decision_deadline (60s)!
    assert quota_elapsed + captured_timeouts[0] <= 60.0
    assert captured_timeouts[0] == pytest.approx((decision_deadline - clock_now[0]) - 2.0, abs=0.1)

    # Also verify _compute_adaptive_timeout strictly enforces per_turn_http_cap
    assert gw._compute_adaptive_timeout(ModelTier.PRO, "medium", False, 45.0, 200.0) == 45.0


@pytest.mark.asyncio
async def test_router_proactive_swift_shift_inside_unified_decision_window_and_fallback_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VNPT_DISABLE_PRO_SWIFT_SHIFT", raising=False)
    base = 5000.0
    clock_now = [base]

    async def fake_sleep(sec: float) -> None:
        clock_now[0] += sec

    budget = MinuteBudget.for_public(spacing=0.0, clock=lambda: clock_now[0], sleep=fake_sleep)
    # Fill Pro bucket so Pro wait is ~60s while Swift wait is 0s
    await budget.reserve(48_000, deadline=base + 300.0, tier="pro")

    gw = OpenAIGatewayProvider(base_url="http://mock/v1", api_key="k", client=object(), minute_budget=budget)  # type: ignore[arg-type]
    monkeypatch.setattr("vnpt_harness.llm.router.time.monotonic", lambda: clock_now[0])
    monkeypatch.setattr("vnpt_harness.llm.gateway.time.monotonic", lambda: clock_now[0])

    seen_calls: list[dict[str, Any]] = []

    async def _spy_complete(**kwargs: Any) -> LLMResponse:
        seen_calls.append(kwargs)
        return LLMResponse(
            text="swift-fast",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(200, 20),
            tier=kwargs["tier"],
            model=kwargs["model"],
        )

    monkeypatch.setattr(gw, "complete", _spy_complete)
    cfg = _make_vnpt_cfg()
    router = ThreeTierRouter(cfg, gw)

    # Even on high-stakes turn=1: decision_rem=70s, pro_wait=60s -> decision_rem - pro_wait = 10s < 25s
    # while decision_rem - swift_wait = 70s >= 25s -> proactively shifts to V Swift before sleeping!
    resp = await router.complete_orchestrator(
        messages=[ConversationMessage(role="user", content="a" * 9_000)],
        system_prompt="sys",
        tools=[],
        ctx=RoutingContext(
            turn=1,
            deadline_monotonic=base + 70.0,
            task_deadline_monotonic=base + 400.0,
        ),
    )
    assert resp.tier == ModelTier.SWIFT
    assert seen_calls[-1]["tier"] == ModelTier.SWIFT
    assert seen_calls[-1]["quota_deadline_monotonic"] is None
    assert seen_calls[-1]["deadline_monotonic"] == base + 70.0

    # Verify fallback deadline bounding when V Pro fails right near end of decision window
    fallback_deadlines: list[float | None] = []

    async def _fail_pro_then_swift(**kwargs: Any) -> LLMResponse:
        if kwargs["tier"] == ModelTier.PRO:
            clock_now[0] += 55.0  # Pro consumed almost entire 60s decision window
            raise TimeoutError("pro timed out")
        fallback_deadlines.append(kwargs["deadline_monotonic"])
        assert kwargs["quota_deadline_monotonic"] is None
        return LLMResponse(
            text="fallback-ok",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(100, 10),
            tier=ModelTier.SWIFT,
            model=kwargs["model"],
        )

    # Disable proactive shift so Pro is attempted and times out
    monkeypatch.setenv("VNPT_DISABLE_PRO_SWIFT_SHIFT", "1")
    monkeypatch.setattr(gw, "complete", _fail_pro_then_swift)
    task_dl = base + 90.0  # Only 35s left in task after Pro's 55s burn!
    resp2 = await router.complete_orchestrator(
        messages=[ConversationMessage(role="user", content="step")],
        system_prompt="sys",
        tools=[],
        ctx=RoutingContext(turn=2, deadline_monotonic=base + 60.0, task_deadline_monotonic=task_dl),
    )
    assert resp2.tier == ModelTier.SWIFT
    # Bounded by min(task_deadline, max(ctx.deadline_monotonic, now + 45)) = task_dl
    assert fallback_deadlines == [task_dl]


@pytest.mark.asyncio
async def test_v_pro_routine_nonstream_timeout_breaks_after_single_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gw = OpenAIGatewayProvider(
        base_url="http://mock/v1",
        api_key="test",
        max_retries=6,
        min_call_interval_sec=0.0,
        client=object(),  # type: ignore[arg-type]
    )
    pro_attempts = 0
    swift_attempts = 0

    async def _fake_non_stream(*, tier: ModelTier, model: str, **_kwargs: Any) -> LLMResponse:
        nonlocal pro_attempts, swift_attempts
        if tier == ModelTier.PRO:
            pro_attempts += 1
            raise TimeoutError("routine 50s timeout")
        swift_attempts += 1
        return LLMResponse(
            text="swift-recovered",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(50, 10),
            tier=tier,
            model=model,
        )

    monkeypatch.setattr(gw, "_call_non_streaming", _fake_non_stream)
    router = ThreeTierRouter(_make_vnpt_cfg(), gw)

    # Routine turn=2 has reasoning_effort=None -> cold eff_timeout=50s (>= 30s).
    # MUST break after 1 V Pro attempt (no 2x50s=100s burn!) and immediately fall back to V Swift.
    resp = await router.complete_orchestrator(
        messages=[ConversationMessage(role="user", content="next step")],
        system_prompt="sys",
        tools=[],
        ctx=RoutingContext(turn=2),
    )
    assert resp.tier == ModelTier.SWIFT
    assert pro_attempts == 1
    assert swift_attempts == 1


@pytest.mark.asyncio
async def test_pro_circuit_open_uses_and_closes_after_two_swift_turns() -> None:
    calls: list[ModelTier] = []
    pro_fails = True

    class _Gateway:
        def __init__(self) -> None:
            self.telemetry = GatewayTelemetry()

        async def complete(self, *, model: str, tier: ModelTier, **_kwargs: Any) -> LLMResponse:
            calls.append(tier)
            if tier == ModelTier.PRO and pro_fails:
                raise TimeoutError("pro stall")
            return LLMResponse(
                text="ok",
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(20, 5),
                tier=tier,
                model=model,
            )

    router = ThreeTierRouter(_make_vnpt_cfg(), _Gateway())  # type: ignore[arg-type]
    msgs = [ConversationMessage(role="user", content="work")]

    # 2 consecutive V Pro timeouts open the circuit (90s AND 2 turns)
    await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=2))
    await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=3))
    assert router.pro_circuit_open is True

    # Next 2 routine turns go to V Swift
    calls.clear()
    await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=4))
    assert router.pro_circuit_open is True  # 1 turn left
    await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=5))
    assert calls == [ModelTier.SWIFT, ModelTier.SWIFT]

    # Immediately after 2 fast Swift turns (well before 90s elapse!), circuit is CLOSED
    assert router.pro_circuit_open is False
    pro_fails = False
    assert router.select_orchestrator_tier(RoutingContext(turn=6)) == ModelTier.PRO


@pytest.mark.asyncio
async def test_disable_pro_swift_shift_env_preserves_pure_v_pro_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]

    async def fake_sleep(sec: float) -> None:
        clock[0] += sec

    budget = MinuteBudget.for_public(spacing=0.0, clock=lambda: clock[0], sleep=fake_sleep)
    await budget.reserve(46_000, deadline=200.0, tier="pro")

    gw = OpenAIGatewayProvider(base_url="http://mock", api_key="k", client=object(), minute_budget=budget)  # type: ignore[arg-type]
    router = ThreeTierRouter(_make_vnpt_cfg(), gw)

    # Without env switch: routine turn shifts to V Swift
    monkeypatch.delenv("VNPT_DISABLE_PRO_SWIFT_SHIFT", raising=False)
    assert router.select_orchestrator_tier(RoutingContext(turn=4)) == ModelTier.SWIFT

    # With VNPT_DISABLE_PRO_SWIFT_SHIFT=1: stays on pure V Pro
    monkeypatch.setenv("VNPT_DISABLE_PRO_SWIFT_SHIFT", "1")
    assert router.select_orchestrator_tier(RoutingContext(turn=4)) == ModelTier.PRO


@pytest.mark.asyncio
async def test_run_critic_keeps_low_reasoning_at_55s_and_disables_below_45s() -> None:
    recorded_efforts: list[tuple[str | None, int]] = []

    class _CriticGateway:
        def __init__(self) -> None:
            self.telemetry = GatewayTelemetry()

        async def complete(
            self,
            *,
            model: str,
            tier: ModelTier,
            max_tokens: int,
            reasoning_effort: str | None = None,
            **_kwargs: Any,
        ) -> LLMResponse:
            recorded_efforts.append((reasoning_effort, max_tokens))
            return LLMResponse(
                text='{"verdict": "PASS", "defects": [], "fix_instructions": ""}',
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(50, 10),
                tier=tier,
                model=model,
            )

    router = ThreeTierRouter(_make_vnpt_cfg(critic_reasoning_effort="low"), _CriticGateway())  # type: ignore[arg-type]

    # 55s remaining (>= 45s) with explicit "low" -> keeps "low" reasoning and 8192 max_tokens
    await router.run_critic(
        task_prompt="t",
        contract_block="c",
        artifacts_evidence="e",
        action_summary="a",
        deadline_monotonic=time.monotonic() + 55.0,
    )
    # 35s remaining (< 45s) -> turns reasoning OFF (None) and 4096 max_tokens
    await router.run_critic(
        task_prompt="t",
        contract_block="c",
        artifacts_evidence="e",
        action_summary="a",
        deadline_monotonic=time.monotonic() + 35.0,
    )

    assert recorded_efforts == [("low", 8192), (None, 4096)]


@pytest.mark.asyncio
async def test_v0153_critic_default_reasoning_off_uses_4096_max_tokens() -> None:
    recorded_efforts: list[tuple[str | None, int]] = []

    class _CriticGateway:
        def __init__(self) -> None:
            self.telemetry = GatewayTelemetry()

        async def complete(
            self,
            *,
            model: str,
            tier: ModelTier,
            max_tokens: int,
            reasoning_effort: str | None = None,
            **_kwargs: Any,
        ) -> LLMResponse:
            recorded_efforts.append((reasoning_effort, max_tokens))
            return LLMResponse(
                text='{"verdict": "PASS", "defects": [], "fix_instructions": ""}',
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(50, 10),
                tier=tier,
                model=model,
            )

    cfg = _make_vnpt_cfg()
    assert cfg.critic_reasoning_effort == "off"
    router = ThreeTierRouter(cfg, _CriticGateway())  # type: ignore[arg-type]

    verdict = await router.run_critic(
        task_prompt="t",
        contract_block="c",
        artifacts_evidence="e",
        action_summary="a",
        deadline_monotonic=time.monotonic() + 180.0,
    )
    assert verdict.passed is True
    assert recorded_efforts == [(None, 4096)]


@pytest.mark.asyncio
async def test_v0153_gateway_skips_doomed_short_timeout_after_quota_pacing_and_zeros_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = 2000.0
    clock_now = [base]

    async def fake_sleep(sec: float) -> None:
        clock_now[0] += sec

    budget = MinuteBudget.for_public(spacing=0.0, clock=lambda: clock_now[0], sleep=fake_sleep)
    # Book 45K at t=1974 -> expires at t=2034.05, so a 10K Pro call at t=2000 waits 34.05s
    clock_now[0] = base - 26.0
    await budget.reserve(45_000, deadline=base + 200.0, tier="pro")
    clock_now[0] = base

    gw = OpenAIGatewayProvider(base_url="http://mock/v1", api_key="k", client=object(), minute_budget=budget)  # type: ignore[arg-type]
    monkeypatch.setattr("vnpt_harness.llm.gateway.time.monotonic", lambda: clock_now[0])
    http_calls = 0

    async def fake_non_stream(**_kw: Any) -> LLMResponse:
        nonlocal http_calls
        http_calls += 1
        return LLMResponse(
            text="should-not-run",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(10_000, 100),
            tier=ModelTier.PRO,
            model="vnptai-hackathon-2026/v-pro",
        )

    monkeypatch.setattr(gw, "_call_non_streaming", fake_non_stream)

    # Decision deadline = base + 40.0 -> after 34.05s quota wait, only 5.95s remain (< 15s for V Pro)
    with pytest.raises(TimeoutError, match="Insufficient decision time remaining after quota pacing"):
        await gw.complete(
            model="vnptai-hackathon-2026/v-pro",
            tier=ModelTier.PRO,
            messages=[ConversationMessage(role="user", content="x" * 24_000)],
            system_prompt="sys",
            max_tokens=4096,
            deadline_monotonic=base + 40.0,
            quota_deadline_monotonic=None,
        )

    assert http_calls == 0
    assert gw.telemetry.attempts["pro"] == 0
    # Reservation created by reserve() MUST have tokens zeroed so the rolling TPM window is not poisoned
    assert len(budget._window) == 1
    assert budget._window[-1].tokens == 0


@pytest.mark.asyncio
async def test_v0153_rolling_180s_pro_circuit_breaker_opens_across_interleaved_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    monkeypatch.setattr("vnpt_harness.llm.router.time.monotonic", lambda: now[0])

    # Script: T5 timeout -> T6 success -> T7 timeout (60s later, < 180s) -> circuit MUST open!
    pro_outcomes = iter(["timeout", "ok", "timeout", "timeout", "timeout"])
    calls: list[ModelTier] = []

    class _FlappingGateway:
        def __init__(self) -> None:
            self.telemetry = GatewayTelemetry()

        async def complete(self, *, model: str, tier: ModelTier, **_kwargs: Any) -> LLMResponse:
            calls.append(tier)
            if tier == ModelTier.PRO:
                outcome = next(pro_outcomes)
                if outcome == "timeout":
                    raise TimeoutError("pro flap timeout")
            return LLMResponse(
                text=f"ok-{tier.value}",
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(20, 5),
                tier=tier,
                model=model,
            )

    gw = _FlappingGateway()
    router = ThreeTierRouter(_make_vnpt_cfg(), gw)  # type: ignore[arg-type]
    msgs = [ConversationMessage(role="user", content="work")]

    # T5: Pro timeout #1 at t=1000 -> falls back to Swift, circuit still closed
    r5 = await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=5))
    assert r5.tier == ModelTier.SWIFT
    assert router.pro_circuit_open is False
    assert gw.telemetry.pro_circuit_opens == 0

    # T6: Pro single success at t=1030 -> must NOT erase T5 timeout from rolling 180s window
    now[0] = 1030.0
    r6 = await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=6))
    assert r6.tier == ModelTier.PRO
    assert router.pro_circuit_open is False

    # T7: Pro timeout #2 at t=1060 (< 180s from t=1000) -> circuit MUST open!
    now[0] = 1060.0
    r7 = await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=7))
    assert r7.tier == ModelTier.SWIFT
    assert router.pro_circuit_open is True
    assert gw.telemetry.pro_circuit_opens == 1

    # Next 2 routine turns route directly to Swift, then circuit closes
    calls.clear()
    await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=8))
    await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=9))
    assert calls == [ModelTier.SWIFT, ModelTier.SWIFT]
    assert router.pro_circuit_open is False

    # After recovery, timestamps were cleared, so 1 timeout at t=1100 does NOT re-open,
    # and another timeout >180s later (t=1300) prunes t=1100 and also does NOT open!
    now[0] = 1100.0
    await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=10))
    assert router.pro_circuit_open is False
    now[0] = 1300.0
    await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=11))
    assert router.pro_circuit_open is False
    assert gw.telemetry.pro_circuit_opens == 1


@pytest.mark.asyncio
async def test_output_first_wrapup_soft_vs_hard_blocking_and_first_output_saved_s(tmp_path: Path) -> None:
    executed: list[tuple[str, dict[str, Any]]] = []

    class _DummyTool:
        def __init__(self, name: str) -> None:
            self.spec = ToolSpec(name=name, description=name, parameters={"type": "object", "properties": {}})

        async def execute(self, arguments: dict[str, Any], timeout_seconds: float | None = None) -> ToolResult:
            executed.append((self.spec.name, dict(arguments)))
            if self.spec.name == "write_file":
                out_dir = tmp_path / "output"
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "answer.json").write_text(str(arguments.get("content", "{}")), encoding="utf-8")
            return ToolResult(content=f"ok:{self.spec.name}")

    registry = ToolRegistry()
    for tname in ("doc_ocr", "read_file", "batch_vision_read", "write_file", "verify_artifact"):
        registry.register(_DummyTool(tname))  # type: ignore[arg-type]

    env = EnvironmentInfo(
        os_name="Linux",
        cwd=str(tmp_path),
        has_display=False,
        display_value="",
        has_computer_use_linux=False,
        has_chromium=False,
        output_dir_exists=True,
        output_dir_path=str(tmp_path / "output"),
    )

    # Phase 1: soft wrap-up (elapsed=535s, remaining=65s > 30s)
    # - batch_vision_read MUST be blocked
    # - doc_ocr and read_file MUST be allowed
    # - write_file to /app/output/answer.json records first_output_saved_s in run_end trace
    soft_turns = iter(
        [
            LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(id="c1", name="batch_vision_read", arguments={"paths": ["/app/files"]}),
                    ToolCall(id="c2", name="doc_ocr", arguments={"path": "/app/files/a.pdf", "pages": [2]}),
                    ToolCall(id="c3", name="read_file", arguments={"path": "/app/files/notes.txt"}),
                    ToolCall(id="c4", name="write_file", arguments={"path": "/app/output/answer.json", "content": "{}"}),
                ],
                finish_reason="tool_use",
                usage=TokenUsage(50, 20),
                tier=ModelTier.PRO,
                model="vnptai-hackathon-2026/v-pro",
            ),
            LLMResponse(
                text="Xong.",
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(50, 10),
                tier=ModelTier.PRO,
                model="vnptai-hackathon-2026/v-pro",
            ),
        ]
    )

    class _ScriptedRouter(ThreeTierRouter):
        def __init__(self, cfg: HarnessConfig, responses: Any) -> None:
            super().__init__(cfg, SimpleNamespace(telemetry=GatewayTelemetry()))  # type: ignore[arg-type]
            self._responses = responses

        async def complete_orchestrator(self, **_kwargs: Any) -> LLMResponse:
            return next(self._responses)

    trace_soft = tmp_path / "trace_soft.jsonl"
    cfg_soft = _make_vnpt_cfg(
        cwd=tmp_path,
        enable_critic=False,
        max_turns=10,
        task_timeout_seconds=600.0,
        wrapup_at_seconds=520.0,
    )
    loop_soft = BuilderAgentLoop(
        config=cfg_soft,
        router=_ScriptedRouter(cfg_soft, soft_turns),
        tools=registry,
        system_prompt="sys",
        trace_file=trace_soft,
    )
    await loop_soft.run("Ghi /app/output/answer.json", env_info=env, started=time.monotonic() - 535.0)

    executed_names_soft = [name for name, _ in executed]
    assert "batch_vision_read" not in executed_names_soft
    assert "doc_ocr" in executed_names_soft
    assert "read_file" in executed_names_soft
    assert "write_file" in executed_names_soft

    events = [json.loads(ln) for ln in trace_soft.read_text(encoding="utf-8").splitlines() if ln.strip()]
    run_end = [e for e in events if e.get("event") == "run_end"][-1]
    assert run_end["report"]["first_output_saved_s"] is not None
    assert run_end["report"]["first_output_saved_s"] >= 530.0

    # Phase 2: hard wrap-up (elapsed=580s, remaining=20s <= 25s)
    # - doc_ocr and read_file(/app/files/...) MUST be blocked
    # - read_file(/app/output/answer.json) MUST still be allowed
    executed.clear()
    hard_turns = iter(
        [
            LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(id="h1", name="doc_ocr", arguments={"path": "/app/files/a.pdf", "pages": [2]}),
                    ToolCall(id="h2", name="read_file", arguments={"path": "/app/files/notes.txt"}),
                    ToolCall(id="h3", name="read_file", arguments={"path": "/app/output/answer.json"}),
                ],
                finish_reason="tool_use",
                usage=TokenUsage(50, 20),
                tier=ModelTier.PRO,
                model="vnptai-hackathon-2026/v-pro",
            ),
            LLMResponse(
                text="Xong.",
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(50, 10),
                tier=ModelTier.PRO,
                model="vnptai-hackathon-2026/v-pro",
            ),
        ]
    )
    loop_hard = BuilderAgentLoop(
        config=cfg_soft,
        router=_ScriptedRouter(cfg_soft, hard_turns),
        tools=registry,
        system_prompt="sys",
    )
    await loop_hard.run("Ghi /app/output/answer.json", env_info=env, started=time.monotonic() - 580.0)
    assert executed == [("read_file", {"path": "/app/output/answer.json"})]


@pytest.mark.asyncio
async def test_smart_compaction_cpu_digest_vs_v_flash_threshold() -> None:
    flash_calls: list[str] = []

    class _SpyFlashRouter:
        async def offload_flash(self, *, instruction: str, content: str, **_kwargs: Any) -> str:
            flash_calls.append(content)
            return "FLASH SUMMARY"

    def _build_chain(num_pairs: int, payload_chars: int) -> list[ConversationMessage]:
        chain = [ConversationMessage(role="user", content="Task root", pinned=True)]
        for i in range(num_pairs):
            chain.append(
                ConversationMessage(
                    role="assistant",
                    content=f"Step {i}",
                    tool_calls=[
                        ToolCall(
                            id=f"c{i}",
                            name="write_file" if i == 1 else "python_exec",
                            arguments={"path": "/app/output/report.json"} if i == 1 else {"code": "print(1)"},
                        )
                    ],
                )
            )
            body = (
                f'{{"tong_tien": {125000 + i}, "status": "ok"}}\n'
                f"ERROR: thiếu mã đơn DH-00{i}\n"
                + ("x" * payload_chars)
            )
            chain.append(
                ConversationMessage(
                    role="tool",
                    content=body,
                    tool_call_id=f"c{i}",
                    tool_name="write_file" if i == 1 else "python_exec",
                )
            )
        return chain

    # Case 1: delta (tokens_before - target_tokens) < 12,000 -> uses CPU _deterministic_digest (0 Flash calls!)
    pruner_small = ContextAndImagePruner(context_window=10_000, trigger_ratio=0.50, target_ratio=0.35)
    chain_small = _build_chain(num_pairs=10, payload_chars=2400)
    compacted_small, res_small = await pruner_small.prepare(chain_small, "SYS", router=_SpyFlashRouter())  # type: ignore[arg-type]
    assert res_small.compacted is True
    assert flash_calls == []
    digest = compacted_small[1].content
    assert "/app/output/report.json" in digest
    assert "tong_tien" in digest and "125006" in digest
    assert "ERROR" in digest
    assert len(digest) <= 2550

    # Case 2: router=None (loop passes None when remaining <= 120s) -> deterministic digest even with huge delta
    pruner_big = ContextAndImagePruner(context_window=64_000, trigger_ratio=0.75, target_ratio=0.44)
    chain_big_no_router = _build_chain(num_pairs=36, payload_chars=4200)
    compacted_no_router, res_no_router = await pruner_big.prepare(chain_big_no_router, "SYS", router=None)
    assert res_no_router.compacted is True
    assert flash_calls == []
    assert "/app/output/report.json" in compacted_no_router[1].content

    # Case 3: router present (remaining > 120s), allow_flash_summary=True, delta >= 12K -> calls V Flash!
    chain_big_flash = _build_chain(num_pairs=36, payload_chars=4200)
    compacted_flash, res_flash = await pruner_big.prepare(
        chain_big_flash, "SYS", router=_SpyFlashRouter(), allow_flash_summary=True  # type: ignore[arg-type]
    )
    assert res_flash.compacted is True
    assert len(flash_calls) == 1
    assert "FLASH SUMMARY" in compacted_flash[1].content

    # Case 4: allow_flash_summary=False skips V Flash even with delta >= 12K
    flash_calls.clear()
    chain_big_disabled = _build_chain(num_pairs=36, payload_chars=4200)
    compacted_disabled, res_disabled = await pruner_big.prepare(
        chain_big_disabled, "SYS", router=_SpyFlashRouter(), allow_flash_summary=False  # type: ignore[arg-type]
    )
    assert res_disabled.compacted is True
    assert flash_calls == []
    assert "/app/output/report.json" in compacted_disabled[1].content


def test_progress_guard_v0152_unified_decision_budget() -> None:
    guard = ProgressGuard()
    guard.record(30.0)  # reserve = 120

    assert guard.request_budget(12) == 0
    assert guard.request_budget(250) == 115
    assert guard.request_budget(220) == 100
    assert guard.request_budget(180) == 80
    assert guard.request_budget(146.9) == 80
    assert guard.request_budget(145) == 80
    assert guard.request_budget(140) == 80
    assert guard.request_budget(60) == 48
    assert guard.request_budget(20) == 8
