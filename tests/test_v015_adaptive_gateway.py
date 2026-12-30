"""Unit tests for vnpt-builder-harness v0.15.0: adaptive gateway, API v1.2 reasoning policy, Pro circuit breaker."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openai import APIConnectionError

from vnpt_harness import __version__
from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.loop import BuilderAgentLoop
from vnpt_harness.core.probe import EnvironmentInfo
from vnpt_harness.llm.gateway import OpenAIGatewayProvider
from vnpt_harness.llm.router import RoutingContext, ThreeTierRouter, _normalize_effort
from vnpt_harness.llm.telemetry import GatewayTelemetry
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.types import (
    ConversationMessage,
    LLMResponse,
    ModelTier,
    TokenUsage,
)


class _AsyncChunkStream:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks
        self._idx = 0

    def __aiter__(self) -> _AsyncChunkStream:
        return self

    async def __anext__(self) -> Any:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        item = self._chunks[self._idx]
        self._idx += 1
        return item


class _MockCompletions:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if kwargs.get("stream"):
            chunk = SimpleNamespace(
                id="chatcmpl-stream-1",
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="streamed ok", tool_calls=None, reasoning_content=None),
                        finish_reason="stop",
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=15, completion_tokens=5),
            )
            return _AsyncChunkStream([chunk])
        return SimpleNamespace(
            id="chatcmpl-nonstream-1",
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="non-stream ok", tool_calls=None, reasoning_content=None),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=6),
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


def test_version_and_config_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert __version__.startswith(("0.15.", "0.16."))

    for env_key in ("VNPT_GATEWAY_STREAM", "VNPT_PRO_ROUTINE_EFFORT", "PRO_ROUTINE_EFFORT", "VNPT_CRITIC_REASONING_EFFORT"):
        monkeypatch.delenv(env_key, raising=False)
    cfg = HarnessConfig.from_env(cwd=tmp_path)
    assert cfg.gateway_stream is False
    assert cfg.pro_routine_effort == "off"
    assert cfg.critic_reasoning_effort == "off"

    # Fallback PRO_ROUTINE_EFFORT is honored when VNPT_PRO_ROUTINE_EFFORT is unset
    monkeypatch.setenv("PRO_ROUTINE_EFFORT", "low")
    cfg2 = HarnessConfig.from_env(cwd=tmp_path)
    assert cfg2.pro_routine_effort == "low"

    # VNPT_PRO_ROUTINE_EFFORT takes precedence over PRO_ROUTINE_EFFORT
    monkeypatch.setenv("VNPT_PRO_ROUTINE_EFFORT", "none")
    monkeypatch.setenv("VNPT_GATEWAY_STREAM", "true")
    monkeypatch.setenv("VNPT_CRITIC_REASONING_EFFORT", "medium")
    cfg3 = HarnessConfig.from_env(cwd=tmp_path)
    assert cfg3.gateway_stream is True
    assert cfg3.pro_routine_effort == "none"
    assert cfg3.critic_reasoning_effort == "medium"

    assert _normalize_effort(None) is None
    assert _normalize_effort("") is None
    assert _normalize_effort("off") is None
    assert _normalize_effort("NONE") is None
    assert _normalize_effort("Low") == "low"


@pytest.mark.asyncio
async def test_gateway_default_non_streaming_and_explicit_stream_override() -> None:
    completions = _MockCompletions()
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    gw = OpenAIGatewayProvider(
        base_url="http://mock/v1",
        api_key="test",
        client=fake_client,  # type: ignore[arg-type]
    )

    # Default call -> non-streaming (stream=False)
    resp1 = await gw.complete(
        model="vnptai-hackathon-2026/v-pro",
        tier=ModelTier.PRO,
        messages=[ConversationMessage(role="user", content="hello")],
        system_prompt="sys",
    )
    assert resp1.text == "non-stream ok"
    assert completions.calls[-1]["stream"] is False
    assert gw.telemetry.sample_count("pro") == 1
    assert gw.telemetry.ttft_ms_last is None

    # Explicit stream=True override -> streaming + TTFT recorded
    resp2 = await gw.complete(
        model="vnptai-hackathon-2026/v-pro",
        tier=ModelTier.PRO,
        messages=[ConversationMessage(role="user", content="hello")],
        system_prompt="sys",
        stream=True,
    )
    assert resp2.text == "streamed ok"
    assert completions.calls[-1]["stream"] is True
    assert gw.telemetry.sample_count("pro") == 2
    assert gw.telemetry.ttft_ms_last is not None and gw.telemetry.ttft_ms_last >= 0.0


@pytest.mark.asyncio
async def test_v_pro_routine_vs_deep_vs_complex_image_reasoning_policy() -> None:
    recorded: list[tuple[str, str | None, int]] = []

    class _SpyGateway:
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
            recorded.append((model, reasoning_effort, max_tokens))
            return LLMResponse(
                text="ok",
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(100, 20),
                tier=tier,
                model=model,
            )

    cfg = _make_vnpt_cfg()  # pro_routine_effort="off", pro_deep_effort="medium"
    router = ThreeTierRouter(cfg, _SpyGateway())  # type: ignore[arg-type]
    msgs = [ConversationMessage(role="user", content="run step")]

    # Turn 1 -> deep ("medium", 12288)
    await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=1))
    # Turn 2 routine -> OFF (None, 8192)
    await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=2))
    # Turn 3 complex image -> "low" (8192)
    await router.complete_orchestrator(
        messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=3, has_complex_image=True)
    )
    # Turn 4 consecutive error -> deep ("medium", 12288)
    await router.complete_orchestrator(
        messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=4, consecutive_errors=1)
    )
    # Turn 5 semantic stall -> deep ("medium", 12288)
    await router.complete_orchestrator(
        messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=5, semantic_stall=True)
    )
    # Turn 6 wrap-up routine -> OFF (None, 8192)
    await router.complete_orchestrator(
        messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=6, is_wrapup=True)
    )

    assert recorded == [
        ("vnptai-hackathon-2026/v-pro", "medium", 12288),
        ("vnptai-hackathon-2026/v-pro", None, 8192),
        ("vnptai-hackathon-2026/v-pro", "low", 8192),
        ("vnptai-hackathon-2026/v-pro", "medium", 12288),
        ("vnptai-hackathon-2026/v-pro", "medium", 12288),
        ("vnptai-hackathon-2026/v-pro", None, 8192),
    ]


def test_telemetry_rolling_p95_and_adaptive_timeout_scaling() -> None:
    gw = OpenAIGatewayProvider(base_url="http://mock/v1", api_key="test", client=object())  # type: ignore[arg-type]

    # Empty telemetry
    assert gw.telemetry.p95("pro") is None
    assert gw.telemetry.sample_count("pro") == 0

    # Cold start (< 5 samples): reasoning ON -> 75s, reasoning OFF -> 50s, stream -> 60s
    assert gw._compute_adaptive_timeout(ModelTier.PRO, "medium", False, None, 300.0) == 75.0
    assert gw._compute_adaptive_timeout(ModelTier.PRO, None, False, None, 300.0) == 50.0
    assert gw._compute_adaptive_timeout(ModelTier.PRO, None, True, None, 300.0) == 60.0

    # Record 35 samples: oldest 5 high values (80s) must roll out of the 30-sample window
    for _ in range(5):
        gw.telemetry.record_latency("pro", 80.0)
    for _ in range(30):
        gw.telemetry.record_latency("pro", 10.0)
    assert gw.telemetry.sample_count("pro") == 30
    assert gw.telemetry.p95("pro") == 10.0

    # Fast p95 (10s -> 10*1.65+10 = 26.5s) clamps to floors: 35s (OFF), 65s (ON), 55s (stream)
    assert gw._compute_adaptive_timeout(ModelTier.PRO, None, False, None, 300.0) == 35.0
    assert gw._compute_adaptive_timeout(ModelTier.PRO, "medium", False, None, 300.0) == 65.0
    assert gw._compute_adaptive_timeout(ModelTier.PRO, None, True, None, 300.0) == 55.0

    # Elevated p95 (42s -> 42*1.65+10 = 79.3s) scales up cleanly inside ceilings
    gw_slow = OpenAIGatewayProvider(base_url="http://mock/v1", api_key="test", client=object())  # type: ignore[arg-type]
    for sample in (15.0, 20.0, 25.0, 30.0, 42.0):
        gw_slow.telemetry.record_latency("pro", sample)
    assert gw_slow.telemetry.p95("pro") == 42.0
    assert gw_slow._compute_adaptive_timeout(ModelTier.PRO, "medium", False, None, 300.0) == pytest.approx(79.3)
    assert gw_slow._compute_adaptive_timeout(ModelTier.PRO, None, False, None, 300.0) == 65.0  # OFF ceiling
    assert gw_slow._compute_adaptive_timeout(ModelTier.PRO, None, True, None, 300.0) == pytest.approx(79.3)

    # Very high p95 (60s -> 109s) clamps at ceilings: 95s (ON), 90s (stream)
    gw_slow.telemetry.record_latency("pro", 60.0)
    assert gw_slow._compute_adaptive_timeout(ModelTier.PRO, "medium", False, None, 300.0) == 95.0
    assert gw_slow._compute_adaptive_timeout(ModelTier.PRO, None, True, None, 300.0) == 90.0

    # per_turn_http_cap is strictly enforced so quota + HTTP never overflow a decision budget
    assert gw_slow._compute_adaptive_timeout(ModelTier.PRO, "medium", False, 45.0, 200.0) == 45.0
    assert gw_slow._compute_adaptive_timeout(ModelTier.PRO, "medium", False, 25.0, 35.0) == 25.0
    assert gw_slow._compute_adaptive_timeout(ModelTier.PRO, "medium", False, 25.0, 12.0) == 10.0

    summary = gw_slow.telemetry.summary()
    assert summary["p95_by_tier_s"]["pro"] == 60.0
    assert "stream_timeouts" in summary
    assert "nonstream_timeouts" in summary
    assert "pro_circuit_opens" in summary


@pytest.mark.asyncio
async def test_single_attempt_v_pro_long_timeout_failover_and_transient_retry(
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

    async def _fake_non_streaming(*, tier: ModelTier, model: str, **_kwargs: Any) -> LLMResponse:
        nonlocal pro_attempts, swift_attempts
        if tier == ModelTier.PRO:
            pro_attempts += 1
            raise TimeoutError("v-pro hung past 75s")
        swift_attempts += 1
        return LLMResponse(
            text="swift saved the turn",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(50, 15),
            tier=tier,
            model=model,
        )

    monkeypatch.setattr(gw, "_call_non_streaming", _fake_non_streaming)
    cfg = _make_vnpt_cfg()
    router = ThreeTierRouter(cfg, gw)

    # Turn 1 uses reasoning_effort="medium" -> eff_timeout=75s >= 60s -> MUST try V Pro ONLY ONCE then fallback to Swift
    resp = await router.complete_orchestrator(
        messages=[ConversationMessage(role="user", content="plan")],
        system_prompt="sys",
        tools=[],
        ctx=RoutingContext(turn=1),
    )
    assert resp.tier == ModelTier.SWIFT
    assert resp.text == "swift saved the turn"
    assert pro_attempts == 1
    assert swift_attempts == 1
    assert gw.telemetry.nonstream_timeouts == 1
    assert gw.telemetry.stream_timeouts == 0

    # Transient APIConnectionError on V Pro still retries normally (up to 2 attempts for Pro)
    conn_attempts = 0

    async def _flaky_conn(*, tier: ModelTier, model: str, **_kwargs: Any) -> LLMResponse:
        nonlocal conn_attempts
        conn_attempts += 1
        if conn_attempts == 1:
            raise APIConnectionError(request=httpx.Request("POST", "http://mock/v1/chat/completions"))
        return LLMResponse(
            text="recovered on retry",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(30, 10),
            tier=tier,
            model=model,
        )

    monkeypatch.setattr(gw, "_call_non_streaming", _flaky_conn)
    resp2 = await gw.complete(
        model="vnptai-hackathon-2026/v-pro",
        tier=ModelTier.PRO,
        messages=[ConversationMessage(role="user", content="ping")],
        system_prompt="sys",
        reasoning_effort="medium",
    )
    assert resp2.text == "recovered on retry"
    assert conn_attempts == 2


@pytest.mark.asyncio
async def test_pro_stall_circuit_breaker_opens_routes_to_swift_and_resets_on_success() -> None:
    calls: list[ModelTier] = []
    pro_should_timeout = True

    class _SwitchGateway:
        def __init__(self) -> None:
            self.telemetry = GatewayTelemetry()

        async def complete(self, *, model: str, tier: ModelTier, **_kwargs: Any) -> LLMResponse:
            calls.append(tier)
            if tier == ModelTier.PRO and pro_should_timeout:
                raise TimeoutError("pro stalled")
            return LLMResponse(
                text=f"ok-{tier.value}",
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(40, 10),
                tier=tier,
                model=model,
            )

    gw = _SwitchGateway()
    cfg = _make_vnpt_cfg()
    router = ThreeTierRouter(cfg, gw)  # type: ignore[arg-type]
    msgs = [ConversationMessage(role="user", content="step")]

    # Timeout #1 -> falls back to Swift, circuit still closed
    r1 = await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=2))
    assert r1.tier == ModelTier.SWIFT
    assert router.pro_circuit_open is False
    assert gw.telemetry.pro_circuit_opens == 0

    # Timeout #2 -> falls back to Swift AND opens circuit
    r2 = await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=3))
    assert r2.tier == ModelTier.SWIFT
    assert router.pro_circuit_open is True
    assert gw.telemetry.pro_circuit_opens == 1

    # Routine turn 4 & 5 go straight to Swift without attempting V Pro
    calls.clear()
    r4 = await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=4))
    r5 = await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=5))
    assert r4.tier == ModelTier.SWIFT
    assert r5.tier == ModelTier.SWIFT
    assert calls == [ModelTier.SWIFT, ModelTier.SWIFT]

    # High-stakes turn (critic_failed=True) probes V Pro; once V Pro succeeds, circuit resets!
    pro_should_timeout = False
    calls.clear()
    r6 = await router.complete_orchestrator(
        messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=6, critic_failed=True)
    )
    assert r6.tier == ModelTier.PRO
    assert calls == [ModelTier.PRO]
    assert router.pro_circuit_open is False
    assert router.select_orchestrator_tier(RoutingContext(turn=7)) == ModelTier.PRO


@pytest.mark.asyncio
async def test_run_critic_uses_low_effort_nonstream_and_falls_back_to_swift() -> None:
    calls: list[dict[str, Any]] = []
    fail_pro = False

    class _CriticGateway:
        def __init__(self) -> None:
            self.telemetry = GatewayTelemetry()

        async def complete(
            self,
            *,
            model: str,
            tier: ModelTier,
            max_tokens: int,
            stream: bool | None = None,
            reasoning_effort: str | None = None,
            **_kwargs: Any,
        ) -> LLMResponse:
            calls.append(
                {
                    "tier": tier,
                    "model": model,
                    "max_tokens": max_tokens,
                    "stream": stream,
                    "reasoning_effort": reasoning_effort,
                }
            )
            if fail_pro and tier == ModelTier.PRO:
                raise TimeoutError("pro critic timeout")
            return LLMResponse(
                text='{"verdict": "PASS", "defects": [], "fix_instructions": ""}',
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(100, 30),
                tier=tier,
                model=model,
            )

    cfg = _make_vnpt_cfg()
    gw = _CriticGateway()
    router = ThreeTierRouter(cfg, gw)  # type: ignore[arg-type]

    # 1. Normal V Pro Critic (> 90s remaining): default effort="off" -> None, max_tokens=4096, stream=None
    v1 = await router.run_critic(
        task_prompt="task",
        contract_block="contract",
        artifacts_evidence="evidence",
        action_summary="summary",
        deadline_monotonic=time.monotonic() + 180.0,
    )
    assert v1.passed is True
    assert calls[-1]["tier"] == ModelTier.PRO
    assert calls[-1]["reasoning_effort"] is None
    assert calls[-1]["max_tokens"] == 4096
    assert calls[-1]["stream"] is None

    # 2. V Pro Critic times out with >= 25s (< 45s short_review) remaining -> falls back once to V Swift
    fail_pro = True
    calls.clear()
    v2 = await router.run_critic(
        task_prompt="task",
        contract_block="contract",
        artifacts_evidence="evidence",
        action_summary="summary",
        deadline_monotonic=time.monotonic() + 35.0,
    )
    assert v2.passed is True
    assert len(calls) == 2
    assert calls[0]["tier"] == ModelTier.PRO
    assert calls[0]["reasoning_effort"] is None  # < 45s short_review disables reasoning
    assert calls[0]["max_tokens"] == 4096
    assert calls[1]["tier"] == ModelTier.SWIFT
    assert calls[1]["max_tokens"] == 4096
    assert calls[1]["reasoning_effort"] is None
    assert calls[1]["stream"] is None

    # 3. V Pro Critic times out with < 25s remaining -> skips Swift fallback and returns fail-closed UNCERTAIN
    calls.clear()
    v3 = await router.run_critic(
        task_prompt="task",
        contract_block="contract",
        artifacts_evidence="evidence",
        action_summary="summary",
        deadline_monotonic=time.monotonic() + 15.0,
    )
    assert v3.passed is False
    assert v3.verdict == "UNCERTAIN"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_loop_trace_includes_pro_circuit_open_and_gateway_telemetry(tmp_path: Path) -> None:
    trace_file = tmp_path / "trace.jsonl"
    cfg = _make_vnpt_cfg(cwd=tmp_path, enable_critic=False, max_turns=3)
    gw = OpenAIGatewayProvider(
        base_url=cfg.base_url,
        api_key=cfg.api_key,
        client=SimpleNamespace(chat=SimpleNamespace(completions=_MockCompletions())),  # type: ignore[arg-type]
    )
    router = ThreeTierRouter(cfg, gw)
    loop = BuilderAgentLoop(
        config=cfg,
        router=router,
        tools=ToolRegistry(),
        system_prompt="sys",
        trace_file=trace_file,
    )
    env = EnvironmentInfo(
        os_name="Linux",
        cwd=str(tmp_path),
        has_display=False,
        display_value="",
        has_computer_use_linux=False,
        has_chromium=False,
        output_dir_exists=False,
        output_dir_path=str(tmp_path / "output"),
    )
    await loop.run("Trả lời ngắn gọn không cần file.", env_info=env)

    events = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    llm_turns = [e for e in events if e.get("event") == "llm_turn"]
    run_ends = [e for e in events if e.get("event") == "run_end"]
    assert llm_turns and llm_turns[0]["pro_circuit_open"] is False
    assert run_ends and "gateway_telemetry" in run_ends[0]["report"]
    assert run_ends[0]["report"]["gateway_telemetry"]["requests"] == 1
