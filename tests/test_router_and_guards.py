"""Tests for ThreeTierRouter, TimeBudgetGuard, StuckLoopDetector, ContextAndImagePruner, OutputVerifierGate."""

from __future__ import annotations

from pathlib import Path

import pytest

from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.context import (
    ContextAndImagePruner,
    find_safe_split_index,
    prune_old_images,
)
from vnpt_harness.core.guards import OutputVerifierGate, StuckLoopDetector, TimeBudgetGuard
from vnpt_harness.llm.router import RoutingContext, ThreeTierRouter
from vnpt_harness.types import (
    ConversationMessage,
    ImageAttachment,
    LLMResponse,
    ModelTier,
    TokenUsage,
    ToolCall,
)


class _DummyGateway:
    def __init__(self) -> None:
        self.calls: list[tuple[ModelTier, str]] = []

    async def complete(self, *, model: str, tier: ModelTier, **kwargs):
        self.calls.append((tier, model))
        return LLMResponse(
            text="Tóm tắt ngắn gọn",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(input_tokens=100, output_tokens=20),
            tier=tier,
            model=model,
        )


def _make_cfg(tmp_path: Path) -> HarnessConfig:
    return HarnessConfig(
        base_url="http://mock/v1",
        api_key="k",
        model_flash="v-flash",
        model_swift="v-swift",
        model_pro="v-pro",
        cwd=tmp_path,
    )


@pytest.mark.asyncio
async def test_three_tier_routing_and_escalation(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    gw = _DummyGateway()
    router = ThreeTierRouter(cfg, gw)  # type: ignore[arg-type]

    # Simple Turn 1 -> SWIFT
    assert router.select_orchestrator_tier(RoutingContext(turn=1, is_complex_planning=False)) == ModelTier.SWIFT
    # Complex Turn 1 -> PRO
    assert router.select_orchestrator_tier(RoutingContext(turn=1, is_complex_planning=True)) == ModelTier.PRO
    # Stuck / 2 errors -> PRO, followed by 1 cooldown turn on PRO, then back to SWIFT
    assert router.select_orchestrator_tier(RoutingContext(turn=3, consecutive_errors=2)) == ModelTier.PRO
    assert router.select_orchestrator_tier(RoutingContext(turn=4, consecutive_errors=0)) == ModelTier.PRO
    assert router.select_orchestrator_tier(RoutingContext(turn=5, consecutive_errors=0)) == ModelTier.SWIFT

    # Flash offload uses V Flash and records into ledger
    summary = await router.offload_flash(instruction="Tóm tắt", content="Nội dung dài")
    assert summary == "Tóm tắt ngắn gọn"
    assert gw.calls[-1] == (ModelTier.FLASH, "v-flash")
    assert router.ledger.by_tier[ModelTier.FLASH].total_tokens == 120


def test_time_budget_guard_thresholds() -> None:
    now = [0.0]
    guard = TimeBudgetGuard(
        total_seconds=600.0,
        warn_at_seconds=450.0,
        wrapup_at_seconds=525.0,
        clock=lambda: now[0],
    )
    assert guard.check_nudge() is None
    assert guard.clamp_tool_timeout(45.0) == 45.0

    now[0] = 460.0
    warn = guard.check_nudge()
    assert warn is not None and "NHẮC THỜI GIAN" in warn
    assert guard.check_nudge() is None  # emitted once

    now[0] = 530.0
    wrap = guard.check_nudge()
    assert wrap is not None and "Wrap-up" in wrap
    assert guard.in_wrapup is True
    assert guard.clamp_tool_timeout(90.0) == 50.0  # remaining 70 - 20 margin

    now[0] = 596.0
    assert guard.is_expired is True


def test_stuck_loop_detector() -> None:
    det = StuckLoopDetector()
    s1 = det.record("bash", {"command": "cat missing.txt"}, is_error=True)
    assert not s1.is_stuck
    # Exact repeat triggers stuck immediately
    s2 = det.record("bash", {"command": "cat missing.txt"}, is_error=True)
    assert s2.is_stuck and "Repeated identical call" in s2.reason

    det2 = StuckLoopDetector()
    assert not det2.record("bash", {"command": "cmd1"}, is_error=True).is_stuck
    assert not det2.record("bash", {"command": "cmd2"}, is_error=True).is_stuck
    s3 = det2.record("bash", {"command": "cmd3"}, is_error=True)
    assert s3.is_stuck and "3 consecutive" in s3.reason


@pytest.mark.asyncio
async def test_image_pruning_and_safe_compaction(tmp_path: Path) -> None:
    imgs = [ImageAttachment(data_b64="X" * 10, label=f"img_{i}", width=640, height=480) for i in range(4)]
    messages = [
        ConversationMessage(role="user", content="Task", pinned=True),
        ConversationMessage(role="user", content="m0", images=[imgs[0]]),
        ConversationMessage(role="user", content="m1", images=[imgs[1]]),
        ConversationMessage(role="user", content="m2", images=[imgs[2]]),
        ConversationMessage(role="user", content="m3", images=[imgs[3]]),
    ]
    pruned = prune_old_images(messages, max_images=2)
    assert pruned == 2
    assert messages[1].images == []
    assert messages[2].images == []
    assert len(messages[3].images) == 1 and messages[3].images[0].label == "img_2"
    assert len(messages[4].images) == 1 and messages[4].images[0].label == "img_3"

    # Safe split never breaks assistant(tool_calls) -> tool pair
    chain = [ConversationMessage(role="user", content="Task", pinned=True)]
    for i in range(10):
        chain.append(
            ConversationMessage(
                role="assistant",
                content=f"Step {i} " + ("a" * 800),
                tool_calls=[ToolCall(id=f"c{i}", name="bash", arguments={"command": "echo hi"})],
            )
        )
        chain.append(
            ConversationMessage(
                role="tool",
                content="result " + ("b" * 800),
                tool_call_id=f"c{i}",
                tool_name="bash",
            )
        )

    split_idx = find_safe_split_index(chain, min_keep_tail=6)
    assert chain[split_idx].role != "tool"

    cfg = _make_cfg(tmp_path)
    router = ThreeTierRouter(cfg, _DummyGateway())  # type: ignore[arg-type]
    pruner = ContextAndImagePruner(context_window=2000, trigger_ratio=0.5, max_images=2)
    compacted, res = await pruner.prepare(chain, "SYS", router=router)
    assert res.compacted is True
    assert res.tokens_after < res.tokens_before
    assert compacted[0].pinned is True
    assert "TÓM TẮT NGỮ CẢNH" in compacted[1].content


def test_output_verifier_gate(tmp_path: Path) -> None:
    out = tmp_path / "output"
    out.mkdir()
    gate = OutputVerifierGate(tmp_path, "Ghi kết quả ra output/report.json")
    # Empty output directory -> fails verification once
    msg = gate.check_before_finish()
    assert msg is not None and "TRỐNG" in msg
    # Second check does not loop infinitely
    assert gate.check_before_finish() is None
