"""Unit tests for vnpt-builder-harness v0.15.1 Adaptive Controls."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from vnpt_harness import __version__
from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.context import ContextAndImagePruner, estimate_history_tokens
from vnpt_harness.core.guards import StuckLoopDetector
from vnpt_harness.core.loop import BuilderAgentLoop
from vnpt_harness.core.probe import EnvironmentInfo
from vnpt_harness.core.progress_guard import ProgressGuard
from vnpt_harness.llm.quota import MinuteBudget
from vnpt_harness.llm.router import ThreeTierRouter
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.types import ConversationMessage, LLMResponse, ModelTier, TokenUsage


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


def test_version_is_0_15_1() -> None:
    assert __version__.startswith(("0.15.", "0.16."))


@pytest.mark.asyncio
async def test_adaptive_rpm_spacing_tiers_public_and_private() -> None:
    # Public: 20 RPM, spacing=2.8s
    clock = _FakeClock()
    pub = MinuteBudget.for_public(clock=lambda: clock.now, sleep=clock.sleep)

    # First 9 requests (< 50% RPM: ratios 0.05..0.45) -> zero dead wait
    sent_times: list[float] = []
    for _ in range(10):
        slot = await pub.reserve(500, None, tier="pro")
        sent_times.append(slot.sent)
    assert sent_times == [0.0] * 10

    # 10th request put window at 10/20 = 0.50 -> next spacing is 2.8 * 0.5 = 1.4s
    slot11 = await pub.reserve(500, None, tier="pro")
    assert slot11.sent == pytest.approx(1.4)

    # Requests 12..16 (ratios 0.55..0.80): each waits 1.4s until 16th hits 0.80
    prev = slot11.sent
    for _ in range(5):
        slot = await pub.reserve(500, None, tier="pro")
        assert slot.sent - prev == pytest.approx(1.4)
        prev = slot.sent

    # 16th request reached 16/20 = 0.80 -> full spacing 2.8s applies to 17th request
    slot17 = await pub.reserve(500, None, tier="pro")
    assert slot17.sent - prev == pytest.approx(2.8)

    # Private: 30 RPM, spacing=1.8s
    pclock = _FakeClock()
    priv = MinuteBudget.for_private(clock=lambda: pclock.now, sleep=pclock.sleep)
    for _ in range(15):
        slot = await priv.reserve(500, None, tier="swift")
        assert slot.sent == 0.0
    # 15th reached 15/30 = 0.50 -> 16th waits 0.9s
    slot16 = await priv.reserve(500, None, tier="swift")
    assert slot16.sent == pytest.approx(0.9)
    # Advance to 24th request (24/30 = 0.80) -> 25th waits full 1.8s
    prev_p = slot16.sent
    for _ in range(8):
        slot = await priv.reserve(500, None, tier="swift")
        assert slot.sent - prev_p == pytest.approx(0.9)
        prev_p = slot.sent
    slot25 = await priv.reserve(500, None, tier="swift")
    assert slot25.sent - prev_p == pytest.approx(1.8)


@pytest.mark.asyncio
async def test_adaptive_rpm_spacing_uses_full_spacing_after_429() -> None:
    clock = _FakeClock()
    budget = MinuteBudget.for_public(clock=lambda: clock.now, sleep=clock.sleep)

    s1 = await budget.reserve(500, None, tier="pro")
    assert s1.sent == 0.0

    # Experience a 429 deferral even though RPM utilization is only 1/20 (5%)
    budget.defer(5.0)
    assert budget.rate_limits == 1

    s2 = await budget.reserve(500, None, tier="pro")
    assert s2.sent == pytest.approx(5.0)

    # Because rate_limits > 0, full spacing (2.8s) is enforced even at 2/20 RPM
    s3 = await budget.reserve(500, None, tier="pro")
    assert s3.sent == pytest.approx(7.8)


def test_progress_guard_request_budget_harmonized_ceilings() -> None:
    guard = ProgressGuard()
    guard.record(30.0)  # reserve = 120

    assert guard.request_budget(12) == 0
    assert guard.request_budget(5) == 0

    # Exploration window (remaining > reserve + 25 = 145): monotonic floor 80s, capped at 115s
    assert guard.request_budget(300) == 115
    assert guard.request_budget(220) == 100
    assert guard.request_budget(180) == 80
    assert guard.request_budget(146.9) == 80

    # Closing window (remaining <= reserve + 25): capped at 80s, reserving 12s
    assert guard.request_budget(145) == 80
    assert guard.request_budget(140) == 80
    assert guard.request_budget(60) == 48
    assert guard.request_budget(20) == 8


def test_progress_guard_retry_decision_prevents_premature_midtask_kill() -> None:
    # Mid-task (> 60s remaining) with rapid rejections (< 1s): should NOT kill on 2nd rejection
    guard = ProgressGuard()
    assert guard.retry_decision(166.0, 0.2) is True
    assert guard.retry_decision(165.0, 0.2) is True
    assert guard.retry_decision(164.0, 0.2) is True
    assert guard.retry_decision(163.0, 0.2) is False  # 4th consecutive timeout stops

    # Closing window (<= 60s remaining) with rapid rejections (< 1s): fast-abort at 3rd
    closing = ProgressGuard()
    assert closing.retry_decision(55.0, 0.2) is True
    assert closing.retry_decision(54.0, 0.2) is True
    assert closing.retry_decision(53.0, 0.2) is False

    # Hard floor (<= 25s remaining): never retry even on 1st slow timeout
    final_guard = ProgressGuard()
    assert final_guard.retry_decision(25.0, 12.0) is False


@pytest.mark.asyncio
async def test_context_pruner_live_token_scale_calibration_and_clamping() -> None:
    pruner = ContextAndImagePruner(context_window=10_000, trigger_ratio=0.75)
    assert pruner.token_scale == pytest.approx(1.0)

    # Ignore small requests (< 1000 tokens)
    pruner.calibrate(500, 2000)
    pruner.calibrate(2000, 500)
    assert pruner.token_scale == pytest.approx(1.0)

    # EMA update: 0.7 * 1.0 + 0.3 * (3000 / 2000) = 1.15
    pruner.calibrate(2000, 3000)
    assert pruner.token_scale == pytest.approx(1.15)

    # Verify prepare() applies _token_scale to tokens_before / tokens_after
    msgs = [ConversationMessage(role="user", content="Tiếng Việt có dấu " * 120, pinned=True)]
    raw_est = estimate_history_tokens(msgs, "SYS")
    _, res = await pruner.prepare(msgs, "SYS")
    assert res.tokens_before == int(raw_est * pruner.token_scale)
    assert res.tokens_after == int(raw_est * pruner.token_scale)

    # Upper clamp at 1.85
    for _ in range(15):
        pruner.calibrate(1000, 5000)
    assert pruner.token_scale == pytest.approx(1.85)

    # Lower clamp at 0.65
    for _ in range(30):
        pruner.calibrate(5000, 1000)
    assert pruner.token_scale == pytest.approx(0.65)


@pytest.mark.asyncio
async def test_builder_loop_calibrates_pruner_after_orchestrator_turn(tmp_path: Path) -> None:
    class _FixedUsageGateway:
        async def complete(self, *, model: str, tier: ModelTier, **_kwargs: Any) -> LLMResponse:
            return LLMResponse(
                text="Hoàn tất.",
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(input_tokens=9000, output_tokens=12),
                tier=tier,
                model=model,
            )

    cfg = HarnessConfig(
        base_url="http://mock/v1",
        api_key="k",
        model_flash="v-flash",
        model_swift="v-swift",
        model_pro="v-pro",
        cwd=tmp_path,
        enable_critic=False,
        max_turns=3,
    )
    router = ThreeTierRouter(cfg, _FixedUsageGateway())  # type: ignore[arg-type]
    loop = BuilderAgentLoop(
        config=cfg,
        router=router,
        tools=ToolRegistry(),
        system_prompt="Hệ thống " * 400,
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
    await loop.run("Phân tích nội dung dài " * 400, env_info=env)
    assert loop._pruner.token_scale > 1.0


def test_stuck_detector_semantic_oscillation_triggers_for_gui_and_biz_http() -> None:
    # 1. desktop_gui repeated same action with slightly different coordinates -> triggers on 4th
    det_gui = StuckLoopDetector()
    for x in (100, 110, 120):
        sig = det_gui.record("desktop_gui", {"action": "click", "x": x, "y": 200}, is_error=False, output_text="OK")
        assert not sig.is_stuck
    sig4 = det_gui.record("desktop_gui", {"action": "click", "x": 130, "y": 200}, is_error=False, output_text="OK")
    assert sig4.is_stuck and sig4.is_semantic_stall
    assert det_gui.semantic_stalls == 1

    # 2. biz_http hitting the same URL path with varying query strings -> triggers on 4th
    det_http = StuckLoopDetector()
    for page in (1, 2, 3):
        sig = det_http.record(
            "biz_http",
            {"url": f"http://shop.local:8080/orders?page={page}", "method": "GET"},
            is_error=False,
            output_text=f"page {page}",
        )
        assert not sig.is_stuck
    sig_http4 = det_http.record(
        "biz_http",
        {"url": "http://shop.local:8080/orders?page=4", "method": "GET"},
        is_error=False,
        output_text="page 4",
    )
    assert sig_http4.is_stuck and sig_http4.is_semantic_stall
    assert det_http.semantic_stalls == 1


def test_stuck_detector_oscillation_resets_on_mutations_and_ignores_benign_tools() -> None:
    # Intervening write_file / verify_artifact / b2b_orders clears the oscillation window
    for reset_tool, reset_args in (
        ("write_file", {"path": "/app/output/a.json", "content": "{}"}),
        ("verify_artifact", {"path": "/app/output/a.json"}),
        ("b2b_orders", {"action": "commit"}),
    ):
        det = StuckLoopDetector()
        for x in (10, 20, 30):
            assert not det.record("desktop_gui", {"action": "click", "x": x, "y": 50}, is_error=False).is_stuck
        assert not det.record(reset_tool, reset_args, is_error=False).is_stuck
        for x in (40, 50, 60):
            assert not det.record("desktop_gui", {"action": "click", "x": x, "y": 50}, is_error=False).is_stuck
        assert det.semantic_stalls == 0

    # Distinct biz_http endpoints or distinct hosts do NOT trigger
    det_paths = StuckLoopDetector()
    for url in (
        "http://shop.local:8080/orders",
        "http://shop.local:8080/products",
        "http://shop.local:8080/customers",
        "http://shop.local:8080/invoices",
        "http://mail.local:8080/",
        "http://shop.local:8080/",
        "http://mail.local:8080/?tab=sent",
        "http://shop.local:8080/?tab=home",
    ):
        assert not det_paths.record("biz_http", {"url": url, "method": "GET"}, is_error=False).is_stuck

    # Distinct python_exec calls NEVER false-trigger oscillation
    det_py = StuckLoopDetector()
    for i in range(10):
        assert not det_py.record("python_exec", {"code": f"print({i})"}, is_error=False, output_text=str(i)).is_stuck

    # Distinct doc_ocr calls (below readonly streak) NEVER false-trigger oscillation
    det_ocr = StuckLoopDetector(max_readonly_streak=6)
    for page in range(1, 6):
        assert not det_ocr.record(
            "doc_ocr", {"path": "/app/files/doc.pdf", "page": page}, is_error=False, output_text=f"text {page}"
        ).is_stuck
