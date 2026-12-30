"""Unit tests for v0.15.9 GUI zoom_region loop guard and routine GUI V Swift quota-shift fixes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.guards import StuckLoopDetector, _extract_ui_nav_key
from vnpt_harness.core.loop import BuilderAgentLoop
from vnpt_harness.core.probe import EnvironmentInfo
from vnpt_harness.llm.router import RoutingContext, ThreeTierRouter
from vnpt_harness.tools.registry import BaseTool, ToolRegistry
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


class _StubBudget:
    """Deterministic MinuteBudget stub for testing Pro->Swift quota-shift thresholds."""

    def __init__(self, pro_wait: float, swift_wait: float) -> None:
        self.tier_tokens = {"pro": 50_000, "swift": 63_000, "flash": 75_000}
        self._waits = {"pro": pro_wait, "swift": swift_wait, "flash": 0.0}

    def tier_cap(self, tier: str) -> int:
        return self.tier_tokens[tier]

    def wait_seconds_for(self, _tokens: int, tier: str) -> float:
        return self._waits[tier]


class _StubGateway:
    def __init__(self, budget: _StubBudget | None = None) -> None:
        self._minute_budget = budget


def _make_cfg(tmp_path: Path, *, default_tier: str = "pro") -> HarnessConfig:
    return HarnessConfig(
        base_url="http://mock/v1",
        api_key="k",
        model_flash="v-flash",
        model_swift="v-swift",
        model_pro="v-pro",
        default_orchestrator_tier=default_tier,
        cwd=tmp_path,
        enable_critic=False,
        max_turns=25,
    )


def _gui_env(tmp_path: Path) -> EnvironmentInfo:
    return EnvironmentInfo(
        os_name="Linux",
        cwd=str(tmp_path),
        has_display=True,
        display_value=":99",
        has_computer_use_linux=False,
        has_chromium=False,
        output_dir_exists=True,
        output_dir_path=str(tmp_path / "output"),
    )


class _FakeDesktopGuiTool(BaseTool):
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="desktop_gui",
            description="Fake GUI tool returning an image on zoom_region.",
            parameters={
                "type": "object",
                "properties": {"action": {"type": "string"}},
                "required": ["action"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        self.calls.append(dict(args))
        img = ImageAttachment(data_b64="AAAA", label="gui_crop", width=640, height=320)
        return ToolResult(content="Màn hình ĐÃ THAY ĐỔI sau thao tác.", images=[img])


class _FakePythonExecTool(BaseTool):
    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="python_exec",
            description="Fake python exec tool.",
            parameters={
                "type": "object",
                "properties": {"code": {"type": "string"}},
                "required": ["code"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        return ToolResult(content="ok")


class _RecordingRouter(ThreeTierRouter):
    """Records every RoutingContext passed into complete_orchestrator and serves scripted responses."""

    def __init__(self, cfg: HarnessConfig, scripted_responses: list[LLMResponse]) -> None:
        super().__init__(cfg, _StubGateway())  # type: ignore[arg-type]
        self._responses = list(scripted_responses)
        self.recorded_contexts: list[RoutingContext] = []
        self.recorded_messages: list[list[ConversationMessage]] = []
        self.advisor_calls = 0

    async def complete_orchestrator(
        self,
        *,
        messages: list[ConversationMessage],
        system_prompt: str,
        tools: list[Any],
        ctx: RoutingContext,
        force_tier: ModelTier | None = None,
    ) -> LLMResponse:
        self.recorded_contexts.append(ctx)
        self.recorded_messages.append(list(messages))
        resp = self._responses.pop(0)
        self.ledger.record(resp.tier, resp.usage)
        return resp

    async def advise_pro(self, **kwargs: Any):  # type: ignore[override]
        self.advisor_calls += 1
        return None


def test_extract_ui_nav_key_classifies_desktop_gui_batches() -> None:
    assert (
        _extract_ui_nav_key(
            "desktop_gui",
            {
                "action": "batch",
                "actions": [
                    {"action": "scroll", "dy": -5},
                    {"action": "zoom_region", "x1": 330, "y1": 140, "x2": 1250, "y2": 430},
                ],
            },
        )
        == "batch_zoom_scroll"
    )
    assert (
        _extract_ui_nav_key(
            "desktop_gui",
            {
                "action": "batch",
                "actions": [
                    {"action": "scroll", "dy": -5},
                    {"action": "wait", "ms": 200},
                    {"action": "screenshot"},
                ],
            },
        )
        == "batch_nav_only"
    )
    # Interactive click inside batch is NOT classified as zoom/nav-only
    assert (
        _extract_ui_nav_key(
            "desktop_gui",
            {
                "action": "batch",
                "actions": [
                    {"action": "click", "x": 100, "y": 200},
                    {"action": "zoom_region", "x1": 10, "y1": 10, "x2": 100, "y2": 100},
                ],
            },
        )
        == "batch"
    )


def test_stuck_detector_catches_nested_batch_zoom_loop_across_python_notes_and_resets_on_click() -> None:
    det = StuckLoopDetector()

    def _batch_zoom(step: int) -> dict[str, Any]:
        return {
            "action": "batch",
            "actions": [
                {"action": "scroll", "x": 640, "y": 360, "dy": -step},
                {"action": "zoom_region", "x1": 330, "y1": 140, "x2": 1250, "y2": 430},
            ],
        }

    # Zooms 1..3 interleaved with python_exec note-taking must NOT reset streak and must NOT fire early
    assert not det.record("desktop_gui", _batch_zoom(1), is_error=False, output_text="ĐÃ THAY ĐỔI").is_stuck
    assert not det.record("python_exec", {"code": "save('/tmp/gui_notes.json', 1)"}, is_error=False).is_stuck
    assert not det.record("desktop_gui", _batch_zoom(2), is_error=False, output_text="ĐÃ THAY ĐỔI").is_stuck
    assert not det.record("python_exec", {"code": "save('/tmp/gui_notes.json', 2)"}, is_error=False).is_stuck
    assert not det.record("desktop_gui", _batch_zoom(3), is_error=False, output_text="ĐÃ THAY ĐỔI").is_stuck
    assert not det.record("python_exec", {"code": "save('/tmp/gui_notes.json', 3)"}, is_error=False).is_stuck
    assert det.gui_zoom_total == 3
    assert det.semantic_stalls == 0

    # Zoom 4 triggers the GUI zoom_region loop warning
    sig4 = det.record("desktop_gui", _batch_zoom(4), is_error=False, output_text="ĐÃ THAY ĐỔI")
    assert sig4.is_stuck and sig4.is_semantic_stall
    assert "4 consecutive zooms" in sig4.reason
    assert "[CẢNH BÁO PHÓNG TO LẶP]" in sig4.reflection_prompt
    assert det.gui_zoom_total == 4
    assert det.semantic_stalls == 1

    # Subsequent python_exec while streak==4 must NOT re-fire the zoom warning
    assert not det.record("python_exec", {"code": "save('/tmp/gui_notes.json', 4)"}, is_error=False).is_stuck

    # Zooms 5 & 6 stay quiet; zoom 7 re-triggers (every 3 subsequent zooms: 4, 7, 10, ...)
    assert not det.record("desktop_gui", _batch_zoom(5), is_error=False, output_text="ĐÃ THAY ĐỔI").is_stuck
    assert not det.record("desktop_gui", _batch_zoom(6), is_error=False, output_text="ĐÃ THAY ĐỔI").is_stuck
    sig7 = det.record("desktop_gui", _batch_zoom(7), is_error=False, output_text="ĐÃ THAY ĐỔI")
    assert sig7.is_stuck and sig7.is_semantic_stall
    assert "7 consecutive zooms" in sig7.reason
    assert det.gui_zoom_total == 7
    assert det.semantic_stalls == 2

    # Interactive desktop_gui click resets the zoom streak cleanly (gui_zoom_total stays cumulative)
    assert not det.record("desktop_gui", {"action": "click", "x": 500, "y": 240}, is_error=False, output_text="OK").is_stuck
    for step in (8, 9, 10):
        assert not det.record("desktop_gui", _batch_zoom(step), is_error=False, output_text="ĐÃ THAY ĐỔI").is_stuck
    sig_after_reset = det.record("desktop_gui", _batch_zoom(11), is_error=False, output_text="ĐÃ THAY ĐỔI")
    assert sig_after_reset.is_stuck and "4 consecutive zooms" in sig_after_reset.reason
    assert det.gui_zoom_total == 11

    # write_file and verify_artifact also reset the zoom streak
    assert not det.record("write_file", {"path": "/app/output/answer.json", "content": "{}"}, is_error=False).is_stuck
    assert not det.record("desktop_gui", {"action": "zoom_region", "x1": 1, "y1": 1, "x2": 50, "y2": 50}, is_error=False).is_stuck
    assert det._gui_zoom_streak == 1
    assert not det.record("verify_artifact", {"path": "/app/output/answer.json"}, is_error=False).is_stuck
    assert det._gui_zoom_streak == 0


def test_router_gui_quota_shift_thresholds_and_high_stakes_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VNPT_DISABLE_PRO_SWIFT_SHIFT", raising=False)
    monkeypatch.delenv("VNPT_GUI_PRO_WAIT_SHIFT_S", raising=False)
    monkeypatch.delenv("VNPT_HTTP_GUI_ALLOW_SWIFT_SHIFT", raising=False)
    cfg = _make_cfg(tmp_path, default_tier="pro")
    router = ThreeTierRouter(cfg, _StubGateway(_StubBudget(pro_wait=12.0, swift_wait=0.0)))  # type: ignore[arg-type]

    # Routine X11/generic GUI turn shifts to V Swift when pro_wait=12s (>8s) and swift_wait=0s
    assert (
        router.select_orchestrator_tier(RoutingContext(turn=4, is_gui_task=True, gui_mode="x11_99"))
        == ModelTier.SWIFT
    )

    # Routine http_8000 GUI turn stays on V Pro (prevents Swift coordinate misses on Chromium tabs)
    assert (
        router.select_orchestrator_tier(RoutingContext(turn=4, is_gui_task=True, gui_mode="http_8000"))
        == ModelTier.PRO
    )

    # Non-GUI routine turn stays on V Pro at pro_wait=12s (threshold remains > 20s)
    assert (
        router.select_orchestrator_tier(RoutingContext(turn=4, is_gui_task=False))
        == ModelTier.PRO
    )

    # High-stakes GUI turns stay on V Pro even with pro_wait=12s, swift_wait=0s
    assert router.select_orchestrator_tier(RoutingContext(turn=1, is_gui_task=True)) == ModelTier.PRO
    assert router.select_orchestrator_tier(RoutingContext(turn=4, is_gui_task=True, critic_failed=True)) == ModelTier.PRO
    assert router.select_orchestrator_tier(RoutingContext(turn=4, is_gui_task=True, escalate_to_pro=True)) == ModelTier.PRO
    assert router.select_orchestrator_tier(RoutingContext(turn=4, is_gui_task=True, semantic_stall=True)) == ModelTier.PRO
    assert router.select_orchestrator_tier(RoutingContext(turn=4, is_gui_task=True, consecutive_errors=1)) == ModelTier.PRO
    assert router.select_orchestrator_tier(RoutingContext(turn=4, is_gui_task=True, has_complex_image=True)) == ModelTier.PRO

    # GUI shift with non-zero swift_wait: pro_wait=15s, swift_wait=5s -> shifts when not wrapup (5+6 < 15), stays PRO on wrapup
    router_mid = ThreeTierRouter(cfg, _StubGateway(_StubBudget(pro_wait=15.0, swift_wait=5.0)))  # type: ignore[arg-type]
    assert router_mid.select_orchestrator_tier(RoutingContext(turn=5, is_gui_task=True, gui_mode="x11_99", is_wrapup=False)) == ModelTier.SWIFT
    assert router_mid.select_orchestrator_tier(RoutingContext(turn=5, is_gui_task=True, gui_mode="x11_99", is_wrapup=True)) == ModelTier.PRO

    # Non-GUI turn still shifts at pro_wait=25s, swift_wait=0s
    router_heavy = ThreeTierRouter(cfg, _StubGateway(_StubBudget(pro_wait=25.0, swift_wait=0.0)))  # type: ignore[arg-type]
    assert router_heavy.select_orchestrator_tier(RoutingContext(turn=5, is_gui_task=False)) == ModelTier.SWIFT


@pytest.mark.asyncio
async def test_builder_loop_caps_gui_zoom_complex_image_at_3_calls(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, default_tier="swift")

    def _zoom_resp(idx: int) -> LLMResponse:
        return LLMResponse(
            text=f"zoom {idx}",
            tool_calls=[
                ToolCall(
                    id=f"z{idx}",
                    name="desktop_gui",
                    arguments={"action": "zoom_region", "x1": idx * 10, "y1": 100, "x2": 800, "y2": 400},
                )
            ],
            finish_reason="tool_use",
            usage=TokenUsage(input_tokens=300, output_tokens=30),
            tier=ModelTier.SWIFT,
            model="v-swift",
        )

    scripted = [
        _zoom_resp(1),
        _zoom_resp(2),
        _zoom_resp(3),
        # Intervene with a click before zoom 4 so StuckLoopDetector does not conflate with zoom stall
        LLMResponse(
            text="click",
            tool_calls=[ToolCall(id="ck", name="desktop_gui", arguments={"action": "click", "x": 200, "y": 200})],
            finish_reason="tool_use",
            usage=TokenUsage(input_tokens=300, output_tokens=30),
            tier=ModelTier.SWIFT,
            model="v-swift",
        ),
        _zoom_resp(4),
        _zoom_resp(5),
        LLMResponse(
            text="Hoàn tất kiểm tra giao diện.",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(input_tokens=300, output_tokens=20),
            tier=ModelTier.SWIFT,
            model="v-swift",
        ),
    ]
    router = _RecordingRouter(cfg, scripted)
    reg = ToolRegistry()
    reg.register(_FakeDesktopGuiTool())

    loop = BuilderAgentLoop(config=cfg, router=router, tools=reg, system_prompt="SYS")
    await loop.run("Kiểm tra giao diện desktop", env_info=_gui_env(tmp_path))

    # Every RoutingContext carries is_gui_task=True
    assert all(ctx.is_gui_task is True for ctx in router.recorded_contexts)
    # Turn 1: initial (False)
    # Turn 2: after zoom #1 -> True
    # Turn 3: after zoom #2 -> True
    # Turn 4: after zoom #3 -> True
    # Turn 5: after click -> False
    # Turn 6: after zoom #4 (> 3 cap) -> False
    # Turn 7: after zoom #5 (> 3 cap) -> False
    complex_flags = [ctx.has_complex_image for ctx in router.recorded_contexts]
    assert complex_flags == [False, True, True, True, False, False, False]


@pytest.mark.asyncio
async def test_builder_loop_caps_gui_stall_pro_escalation_at_2_while_keeping_reflections(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, default_tier="swift")

    def _batch_zoom_resp(idx: int) -> LLMResponse:
        return LLMResponse(
            text=f"batch zoom {idx}",
            tool_calls=[
                ToolCall(
                    id=f"bz{idx}",
                    name="desktop_gui",
                    arguments={
                        "action": "batch",
                        "actions": [
                            {"action": "scroll", "x": 640, "y": 360, "dy": -idx},
                            {"action": "zoom_region", "x1": 330, "y1": 140, "x2": 1250, "y2": 430},
                        ],
                    },
                )
            ],
            finish_reason="tool_use",
            usage=TokenUsage(input_tokens=300, output_tokens=30),
            tier=ModelTier.SWIFT,
            model="v-swift",
        )

    # 10 consecutive batch([scroll, zoom_region]) calls trigger GUI zoom stalls at calls 4, 7, and 10
    scripted = [_batch_zoom_resp(i) for i in range(1, 11)] + [
        LLMResponse(
            text="Đã dừng phóng to lặp.",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(input_tokens=300, output_tokens=20),
            tier=ModelTier.SWIFT,
            model="v-swift",
        )
    ]
    router = _RecordingRouter(cfg, scripted)
    reg = ToolRegistry()
    reg.register(_FakeDesktopGuiTool())
    reg.register(_FakePythonExecTool())

    loop = BuilderAgentLoop(config=cfg, router=router, tools=reg, system_prompt="SYS")
    report = await loop.run("Đọc chính sách trên GUI", env_info=_gui_env(tmp_path))

    assert report.semantic_stalls == 3
    # Turn 5 (after stall #1 at turn 4): escalated
    assert router.recorded_contexts[4].escalate_to_pro is True
    assert router.recorded_contexts[4].semantic_stall is True
    # Turn 8 (after stall #2 at turn 7): escalated
    assert router.recorded_contexts[7].escalate_to_pro is True
    assert router.recorded_contexts[7].semantic_stall is True
    # Turn 11 (after stall #3 at turn 10): NOT escalated to Pro, but reflection prompt IS injected!
    assert router.recorded_contexts[10].escalate_to_pro is False
    assert router.recorded_contexts[10].semantic_stall is False
    assert router.recorded_contexts[10].has_complex_image is False

    # Reflection prompt was injected after all 3 stalls (turns 4, 7, 10 -> visible in turns 5, 8, 11)
    for turn_idx in (4, 7, 10):
        last_user_msg = router.recorded_messages[turn_idx][-1]
        assert last_user_msg.role == "user"
        assert "[CẢNH BÁO PHÓNG TO LẶP]" in last_user_msg.content
