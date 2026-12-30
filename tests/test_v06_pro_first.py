"""Unit tests for VNPT Builder Harness v0.6 (Flagship Pro-First & Turn-0 probe compile safety)."""

from __future__ import annotations

import pytest

from vnpt_harness.config import HarnessConfig
from vnpt_harness.llm.router import RoutingContext, ThreeTierRouter
from vnpt_harness.types import ConversationMessage, LLMResponse, ModelTier, TokenUsage


def test_turn0_probe_script_compiles_cleanly_without_syntax_errors() -> None:
    """Guarantees embedded container Turn-0 probe script has zero SyntaxError/escape bugs."""
    import re
    from pathlib import Path

    src = Path("src/vnpt_harness/harbor_agent.py").read_text(encoding="utf-8")
    m = re.search(r'_TURN0_PROBE_SCRIPT = r"""(.*?)"""', src, flags=re.DOTALL)
    assert m is not None, "_TURN0_PROBE_SCRIPT raw literal not found"
    probe_code = m.group(1)
    compiled = compile(probe_code, "<turn0_probe>", "exec")
    assert compiled is not None


@pytest.mark.asyncio
async def test_pro_first_routing_uses_adaptive_reasoning_effort_and_falls_back_to_swift() -> None:
    seen_calls: list[tuple[str, str | None, int]] = []

    class _FakeGateway:
        def __init__(self, fail_pro: bool = False) -> None:
            self.fail_pro = fail_pro

        async def complete(self, *, model: str, tier: ModelTier, max_tokens: int, reasoning_effort=None, **kwargs) -> LLMResponse:
            seen_calls.append((model, reasoning_effort, max_tokens))
            if self.fail_pro and tier == ModelTier.PRO:
                raise RuntimeError("V Pro temporary 503")
            return LLMResponse(
                text="ok",
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(100, 30),
                tier=tier,
                model=model,
            )

    cfg = HarnessConfig(
        base_url="https://api.genai.vnpt.vn/llm/v1",
        api_key="k",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
        default_orchestrator_tier="pro",
        pro_routine_effort="low",
        pro_deep_effort="medium",
    )
    router = ThreeTierRouter(cfg, _FakeGateway())  # type: ignore[arg-type]
    msgs = [ConversationMessage(role="user", content="test")]

    # Turn 1 -> V Pro with deep effort ("medium") & 12288 max_tokens
    await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=1))
    # Turn 2 routine -> V Pro with routine effort ("low") & 8192 max_tokens
    await router.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=2))
    # Turn 3 stuck/error -> V Pro with deep effort ("medium") & 12288 max_tokens
    await router.complete_orchestrator(
        messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=3, consecutive_errors=1)
    )

    assert seen_calls == [
        ("vnptai-hackathon-2026/v-pro", "medium", 12288),
        ("vnptai-hackathon-2026/v-pro", "low", 8192),
        ("vnptai-hackathon-2026/v-pro", "medium", 12288),
    ]

    # Automatic fallback to V Swift when V Pro fails
    seen_calls.clear()
    router_fb = ThreeTierRouter(cfg, _FakeGateway(fail_pro=True))  # type: ignore[arg-type]
    resp = await router_fb.complete_orchestrator(messages=msgs, system_prompt="s", tools=[], ctx=RoutingContext(turn=2))
    assert resp.tier == ModelTier.SWIFT
    assert seen_calls[-1][0] == "vnptai-hackathon-2026/v-swift"
