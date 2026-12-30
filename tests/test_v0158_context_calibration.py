"""Unit tests for v0.15.8 Priority 2: EMA calibration, unified input-token counting,
quota-aware compaction knobs, Stage-0 hover prevention, and snapshot restore hook.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.context import ContextAndImagePruner
from vnpt_harness.core.loop import BuilderAgentLoop
from vnpt_harness.core.probe import EnvironmentInfo
from vnpt_harness.core.verifier import TwoStageVerifier
from vnpt_harness.llm.gateway import estimate_input_tokens, estimate_request_tokens
from vnpt_harness.llm.router import ThreeTierRouter
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.types import (
    ConversationMessage,
    ImageAttachment,
    LLMResponse,
    ModelTier,
    TokenUsage,
    ToolCall,
    ToolSpec,
)


def _sample_tools(count: int = 1, desc_pad: int = 0) -> list[ToolSpec]:
    tools: list[ToolSpec] = []
    pad = "x" * desc_pad
    for i in range(count):
        tools.append(
            ToolSpec(
                name=f"tool_{i}",
                description=f"Structured business API tool #{i} {pad}",
                parameters={
                    "type": "object",
                    "properties": {
                        "endpoint": {"type": "string", "description": f"Target route {pad}"},
                        "payload": {"type": "object", "description": "JSON request body"},
                    },
                    "required": ["endpoint"],
                },
            )
        )
    return tools


def _minimal_env(tmp_path: Path) -> EnvironmentInfo:
    return EnvironmentInfo(
        os_name="Linux",
        cwd=str(tmp_path),
        has_display=False,
        display_value="",
        has_computer_use_linux=False,
        has_chromium=False,
        output_dir_exists=True,
        output_dir_path=str(tmp_path / "output"),
    )


def test_ema_calibration_on_raw_tokens_converges_to_true_ratio() -> None:
    """Fixture R=1.52 (raw=25_000, actual=38_000): raw EMA converges to 1.52, scaled stalls at sqrt(1.52)."""
    raw_tokens = 25_000
    actual_tokens = 38_000
    true_ratio = actual_tokens / raw_tokens  # 1.52

    pruner_raw = ContextAndImagePruner(context_window=64_000)
    pruner_buggy_scaled = ContextAndImagePruner(context_window=64_000)

    for _ in range(40):
        pruner_raw.calibrate(raw_tokens, actual_tokens)
        scaled_est = int(raw_tokens * pruner_buggy_scaled.token_scale)
        pruner_buggy_scaled.calibrate(scaled_est, actual_tokens)

    assert abs(pruner_raw.token_scale - true_ratio) < 1e-3
    assert pruner_raw.token_scale == pytest.approx(1.52, abs=1e-3)
    # Demonstrate the exact v0.15.7 fixed-point bug: sqrt(1.52) ~= 1.23288
    assert pruner_buggy_scaled.token_scale == pytest.approx(math.sqrt(true_ratio), abs=1e-3)
    assert pruner_buggy_scaled.token_scale == pytest.approx(1.23288, abs=1e-3)


def test_estimate_input_tokens_canonical_and_matches_request_tokens() -> None:
    """estimate_input_tokens covers system, messages, tools JSON, images; request adds only output reserve."""
    img = ImageAttachment(data_b64="AAAA", label="invoice_p1", width=1024, height=1024)
    tools = _sample_tools(count=3, desc_pad=120)
    msgs = [
        ConversationMessage(role="user", content="Đối chiếu bảng giá sản phẩm từ hóa đơn", images=[img]),
        ConversationMessage(
            role="assistant",
            content="Gọi API lấy danh sách sản phẩm",
            tool_calls=[
                ToolCall(
                    id="call_1",
                    name="tool_0",
                    arguments={"endpoint": "/api/v1/products", "payload": {"limit": 100}},
                )
            ],
        ),
        ConversationMessage(role="tool", tool_call_id="call_1", tool_name="tool_0", content='{"items":[1,2,3]}'),
    ]
    sys_prompt = "Bạn là trợ lý tự động hóa tác vụ doanh nghiệp."

    est_base = estimate_input_tokens(messages=msgs, system_prompt="", tools=None, allow_images=False)
    est_with_sys = estimate_input_tokens(messages=msgs, system_prompt=sys_prompt, tools=None, allow_images=False)
    est_with_tools = estimate_input_tokens(messages=msgs, system_prompt=sys_prompt, tools=tools, allow_images=False)
    est_with_images = estimate_input_tokens(messages=msgs, system_prompt=sys_prompt, tools=tools, allow_images=True)

    assert est_with_sys > est_base
    assert est_with_tools > est_with_sys
    assert est_with_images - est_with_tools >= 1024

    for max_tokens in (512, 2048, 8192):
        expected_reserve = min(max_tokens, 2048)
        req_tokens = estimate_request_tokens(
            messages=msgs,
            system_prompt=sys_prompt,
            tools=tools,
            max_tokens=max_tokens,
            allow_images=True,
        )
        assert req_tokens == expected_reserve + est_with_images


@pytest.mark.asyncio
async def test_pruner_prepare_with_tool_schemas_triggers_compaction_and_reports_raw_tokens() -> None:
    """Tool JSON schemas are included in raw/scaled estimates and trigger compaction accurately."""
    pruner = ContextAndImagePruner(context_window=10_000, trigger_ratio=0.50, target_ratio=0.30)
    # Build ~3,500 tokens of conversation history (below 5,000 trigger without tools)
    msgs: list[ConversationMessage] = [
        ConversationMessage(role="user", content="Nhiệm vụ cập nhật giá hàng loạt", pinned=True)
    ]
    for i in range(6):
        msgs.append(
            ConversationMessage(
                role="assistant",
                content=f"Step {i}",
                tool_calls=[ToolCall(id=f"c{i}", name="tool_0", arguments={"endpoint": f"/p/{i}"})],
            )
        )
        msgs.append(
            ConversationMessage(
                role="tool",
                tool_call_id=f"c{i}",
                tool_name="tool_0",
                content=f"record_{i}: " + ("A" * 1650),
            )
        )

    heavy_tools = _sample_tools(count=8, desc_pad=450)
    raw_without_tools = estimate_input_tokens(messages=msgs, system_prompt="SYS", tools=None)
    raw_with_tools = estimate_input_tokens(messages=msgs, system_prompt="SYS", tools=heavy_tools)
    assert raw_without_tools < pruner.trigger_tokens < raw_with_tools

    # Without tools: below trigger, no compaction
    _, res_no_tools = await pruner.prepare(list(msgs), "SYS", router=None, tools=None)
    assert res_no_tools.compacted is False
    assert res_no_tools.raw_tokens_before == raw_without_tools
    assert res_no_tools.raw_tokens_after == raw_without_tools

    # With tool schemas: crosses trigger and compacts, reporting exact raw_tokens_before/after
    compacted_msgs, res_with_tools = await pruner.prepare(list(msgs), "SYS", router=None, tools=heavy_tools)
    assert res_with_tools.compacted is True
    assert res_with_tools.raw_tokens_before == raw_with_tools
    expected_raw_after = estimate_input_tokens(
        messages=compacted_msgs, system_prompt="SYS", tools=heavy_tools
    )
    assert res_with_tools.raw_tokens_after == expected_raw_after
    assert res_with_tools.raw_tokens_after < res_with_tools.raw_tokens_before


@pytest.mark.asyncio
async def test_stage0_hover_trap_prevented_and_4800_threshold_preserved() -> None:
    """Stage-0 must drop meaningfully (<= 88% trigger) to skip compaction, and never trim 2000-char outputs."""
    # Case A: 102% -> ~97% of trigger should NOT short-circuit to compacted=False
    pruner_hover = ContextAndImagePruner(context_window=20_000, trigger_ratio=0.50, target_ratio=0.30)
    # trigger = 10_000, stage0_ceiling = max(6_000, 8_800) = 8_800
    hover_msgs: list[ConversationMessage] = [
        ConversationMessage(role="user", content="Task header", pinned=True),
        ConversationMessage(role="assistant", content="call 0", tool_calls=[ToolCall(id="c0", name="bash", arguments={})]),
        # One slightly oversized tool output (~5,100 chars -> trims by ~1,820 chars ~= 606 tokens)
        ConversationMessage(role="tool", tool_call_id="c0", tool_name="bash", content="H0\n" + ("X" * 5100) + "\nT0"),
    ]
    # Fill remaining history with 2,000-char tool outputs (must NOT be trimmed by Stage-0!)
    # Total raw tokens targeted around ~10,200 (102% of 10,000), so after trimming ~606 tokens it's ~9,600 (96% > 88%)
    for i in range(1, 13):
        hover_msgs.append(
            ConversationMessage(role="assistant", content=f"call {i}", tool_calls=[ToolCall(id=f"c{i}", name="bash", arguments={})])
        )
        hover_msgs.append(
            ConversationMessage(role="tool", tool_call_id=f"c{i}", tool_name="bash", content=f"M{i}:" + ("B" * 2000))
        )

    raw_start = estimate_input_tokens(messages=hover_msgs, system_prompt="SYS")
    assert 10_000 < raw_start < 10_600

    # Verify Stage-0 does NOT trim 2,000-char outputs (only the 5,100-char one)
    snapshot_for_stage0 = [
        ConversationMessage(
            role=m.role,
            content=m.content,
            tool_call_id=m.tool_call_id,
            tool_name=m.tool_name,
            tool_calls=list(m.tool_calls),
            pinned=m.pinned,
        )
        for m in hover_msgs
    ]
    pruned_count = ContextAndImagePruner._prune_oversized_tool_outputs(snapshot_for_stage0)
    assert pruned_count == 1
    assert all(
        "đã cắt" not in m.content
        for m in snapshot_for_stage0[3:]
        if m.role == "tool"
    )
    after_stage0_only = estimate_input_tokens(messages=snapshot_for_stage0, system_prompt="SYS")
    assert 9_200 <= after_stage0_only <= 9_900  # 92%-99% of trigger (hover zone)

    # Full prepare() must refuse to short-circuit in hover zone and perform real compaction!
    _, res_hover = await pruner_hover.prepare(hover_msgs, "SYS", router=None)
    assert res_hover.pruned_tool_outputs == 1
    assert res_hover.compacted is True
    assert res_hover.tokens_after < 8_800

    # Case B: Meaningful Stage-0 drop below 88% of trigger DOES short-circuit cleanly with compacted=False
    pruner_drop = ContextAndImagePruner(context_window=10_000, trigger_ratio=0.50, target_ratio=0.30)
    # trigger = 5_000, stage0_ceiling = 4_400
    drop_msgs = [
        ConversationMessage(role="user", content="Task", pinned=True),
        ConversationMessage(role="assistant", content="read huge log"),
        ConversationMessage(role="tool", tool_name="bash", content="HEAD\n" + ("Z" * 18_000) + "\nTAIL"),
        ConversationMessage(role="assistant", content="ok"),
        ConversationMessage(role="user", content="next"),
        ConversationMessage(role="assistant", content="check"),
        ConversationMessage(role="user", content="finish"),
    ]
    out_drop, res_drop = await pruner_drop.prepare(drop_msgs, "SYS", router=None)
    assert res_drop.pruned_tool_outputs == 1
    assert res_drop.compacted is False
    assert res_drop.tokens_after <= 4_400
    assert res_drop.raw_tokens_after == estimate_input_tokens(messages=out_drop, system_prompt="SYS")


def test_explicit_compaction_token_knobs_and_env_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """VNPT_COMPACTION_TRIGGER_TOKENS / TARGET_TOKENS enable A/B testing without changing defaults."""
    monkeypatch.delenv("VNPT_COMPACTION_TRIGGER_TOKENS", raising=False)
    monkeypatch.delenv("VNPT_COMPACTION_TARGET_TOKENS", raising=False)

    cfg_default = HarnessConfig.from_env(cwd=tmp_path)
    assert cfg_default.compaction_trigger_tokens is None
    assert cfg_default.compaction_target_tokens is None
    pruner_default = ContextAndImagePruner(
        context_window=cfg_default.orchestrator_context_window,
        trigger_ratio=cfg_default.compaction_trigger_ratio,
        target_ratio=cfg_default.compaction_target_ratio,
        trigger_tokens=cfg_default.compaction_trigger_tokens,
        target_tokens=cfg_default.compaction_target_tokens,
    )
    assert pruner_default.trigger_tokens == 48_000
    assert pruner_default.target_tokens == 28_160

    # A/B test Public 24K via env
    monkeypatch.setenv("VNPT_COMPACTION_TRIGGER_TOKENS", "24000")
    monkeypatch.setenv("VNPT_COMPACTION_TARGET_TOKENS", "15000")
    cfg_ab = HarnessConfig.from_env(cwd=tmp_path)
    assert cfg_ab.compaction_trigger_tokens == 24_000
    assert cfg_ab.compaction_target_tokens == 15_000

    pruner_ab = ContextAndImagePruner(
        context_window=cfg_ab.orchestrator_context_window,
        trigger_tokens=cfg_ab.compaction_trigger_tokens,
        target_tokens=cfg_ab.compaction_target_tokens,
    )
    assert pruner_ab.trigger_tokens == 24_000
    assert pruner_ab.target_tokens == 15_000

    # Safety clamp: trigger_tokens > 85% window is clamped, target_tokens >= trigger_tokens is clamped
    pruner_clamped = ContextAndImagePruner(
        context_window=64_000,
        trigger_tokens=99_000,
        target_tokens=99_000,
    )
    assert pruner_clamped.trigger_tokens == int(64_000 * 0.85)
    assert pruner_clamped.target_tokens < pruner_clamped.trigger_tokens

    # BuilderAgentLoop picks up env fallback even if config fields are None
    monkeypatch.setenv("VNPT_COMPACTION_TRIGGER_TOKENS", "32000")
    monkeypatch.delenv("VNPT_COMPACTION_TARGET_TOKENS", raising=False)
    cfg_none = HarnessConfig(
        base_url="http://mock/v1",
        api_key="k",
        model_flash="v-flash",
        model_swift="v-swift",
        model_pro="v-pro",
        cwd=tmp_path,
    )
    router = ThreeTierRouter(cfg_none, object())  # type: ignore[arg-type]
    loop = BuilderAgentLoop(config=cfg_none, router=router, tools=ToolRegistry(), system_prompt="SYS")
    assert loop._pruner.trigger_tokens == 32_000
    assert loop._pruner.target_tokens < 32_000


@pytest.mark.asyncio
async def test_builder_loop_calibrates_with_raw_tokens_and_snapshot_hook_on_non_completed_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Loop passes raw_tokens_after to calibrate(), logs telemetry, and invokes snapshot hook only on non-completed exit."""
    (tmp_path / "output").mkdir()
    calibrate_calls: list[tuple[int, int]] = []
    restore_calls: list[str] = []

    async def _fake_restore(self: TwoStageVerifier) -> dict[str, Any]:
        restore_calls.append("restored")
        return {"restored": True, "path": "output/answer.json", "reason": "stale_overwrite"}

    monkeypatch.setattr(TwoStageVerifier, "maybe_restore_verified_snapshot", _fake_restore, raising=False)

    # 1) Non-completed exit (max_turns) -> MUST call calibrate with unscaled raw_tokens_after AND call snapshot restore hook
    class _LoopingGateway:
        def __init__(self) -> None:
            self.allow_image_attachments = True
            self.calls = 0

        async def complete(self, *, model: str, tier: ModelTier, messages, system_prompt: str = "", tools=None, **kwargs) -> LLMResponse:
            self.calls += 1
            raw = estimate_input_tokens(
                messages=messages,
                system_prompt=system_prompt,
                tools=tools,
                allow_images=True,
            )
            # Simulate exact R = 1.52 inflation by gateway tokenizer
            actual_in = max(2000, int(raw * 1.52))
            return LLMResponse(
                text=f"Working step {self.calls}",
                tool_calls=[ToolCall(id=f"c{self.calls}", name="echo_tool", arguments={"msg": f"step {self.calls}"})],
                finish_reason="tool_use",
                usage=TokenUsage(input_tokens=actual_in, output_tokens=30),
                tier=tier,
                model=model,
            )

    class _EchoTool:
        spec = ToolSpec(
            name="echo_tool",
            description="Echo payload for deterministic test." + (" " + "z" * 600),
            parameters={"type": "object", "properties": {"msg": {"type": "string"}}, "required": ["msg"]},
        )

        async def execute(self, arguments: dict[str, Any], *, timeout_seconds: float | None = None):
            from vnpt_harness.types import ToolResult

            return ToolResult(content=f"echo:{arguments.get('msg', '')}")

    cfg_max = HarnessConfig(
        base_url="http://mock/v1",
        api_key="k",
        model_flash="v-flash",
        model_swift="v-swift",
        model_pro="v-pro",
        cwd=tmp_path,
        enable_critic=False,
        max_turns=6,
    )
    reg = ToolRegistry()
    reg.register(_EchoTool())  # type: ignore[arg-type]
    trace_max = tmp_path / "trace_max.jsonl"
    loop_max = BuilderAgentLoop(
        config=cfg_max,
        router=ThreeTierRouter(cfg_max, _LoopingGateway()),  # type: ignore[arg-type]
        tools=reg,
        system_prompt="Hệ thống kiểm thử hiệu chỉnh EMA " * 80,
        trace_file=trace_max,
    )

    orig_calibrate = loop_max._pruner.calibrate

    def _spy_calibrate(raw_est: int, actual_in: int) -> None:
        calibrate_calls.append((raw_est, actual_in))
        orig_calibrate(raw_est, actual_in)

    loop_max._pruner.calibrate = _spy_calibrate  # type: ignore[method-assign]

    report_max = await loop_max.run("Phân tích chuỗi dài " * 80, env_info=_minimal_env(tmp_path))
    assert report_max.stop_reason == "max_turns"
    assert len(calibrate_calls) == 6
    # Because calibrate receives unscaled raw_tokens_after (not scaled tokens_after),
    # each ratio actual / raw ~= 1.52 (with tiny T-2/T-1 nudge variance), pushing scale well above 1.23288!
    assert loop_max._pruner.token_scale > 1.35
    assert len(restore_calls) == 1

    trace_events = [json.loads(ln) for ln in trace_max.read_text(encoding="utf-8").splitlines() if ln.strip()]
    llm_turns = [ev for ev in trace_events if ev.get("event") == "llm_turn"]
    assert len(llm_turns) == 6
    for ev in llm_turns:
        assert "est_input_tokens" in ev
        assert "raw_est_input_tokens" in ev
        assert "token_scale" in ev
        assert ev["raw_est_input_tokens"] > 0
    snapshot_events = [ev for ev in trace_events if ev.get("event") == "snapshot_guard"]
    assert len(snapshot_events) == 1
    assert snapshot_events[0]["restored"] is True

    # 2) Completed exit -> MUST NOT call snapshot restore hook!
    restore_calls.clear()
    from vnpt_harness.tools.shell_and_files import WriteFileTool

    class _WriteThenCompleteGateway:
        allow_image_attachments = True

        def __init__(self) -> None:
            self.step = 0

        async def complete(
            self, *, model: str, tier: ModelTier, system_prompt: str = "", tools=None, **_kwargs: Any
        ) -> LLMResponse:
            if tools is None and "Independent Grader Critic" in system_prompt:
                return LLMResponse(
                    text='{"verdict": "PASS", "defects": [], "fix_instructions": ""}',
                    tool_calls=[],
                    finish_reason="stop",
                    usage=TokenUsage(input_tokens=200, output_tokens=20),
                    tier=tier,
                    model=model,
                )
            self.step += 1
            if self.step == 1:
                return LLMResponse(
                    text="Ghi tệp đầu ra.",
                    tool_calls=[
                        ToolCall(
                            id="w1",
                            name="write_file",
                            arguments={"path": "output/done.json", "content": '{"ok": true}'},
                        )
                    ],
                    finish_reason="tool_use",
                    usage=TokenUsage(input_tokens=1500, output_tokens=30),
                    tier=tier,
                    model=model,
                )
            return LLMResponse(
                text="Hoàn tất kiểm tra.",
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(input_tokens=1600, output_tokens=15),
                tier=tier,
                model=model,
            )

    cfg_done = HarnessConfig(
        base_url="http://mock/v1",
        api_key="k",
        model_flash="v-flash",
        model_swift="v-swift",
        model_pro="v-pro",
        cwd=tmp_path,
        enable_critic=True,
        max_turns=3,
    )
    reg_done = ToolRegistry()
    reg_done.register(WriteFileTool(tmp_path))
    loop_done = BuilderAgentLoop(
        config=cfg_done,
        router=ThreeTierRouter(cfg_done, _WriteThenCompleteGateway()),  # type: ignore[arg-type]
        tools=reg_done,
        system_prompt="SYS",
    )
    report_done = await loop_done.run("Ghi kết quả ra output/done.json", env_info=_minimal_env(tmp_path))
    assert report_done.stop_reason == "completed"
    assert restore_calls == []

    # 3) Snapshot hook exception must never crash loop exit
    async def _failing_restore(self: TwoStageVerifier) -> dict[str, Any]:
        raise RuntimeError("disk unavailable")

    monkeypatch.setattr(TwoStageVerifier, "maybe_restore_verified_snapshot", _failing_restore, raising=False)
    loop_err = BuilderAgentLoop(
        config=HarnessConfig(
            base_url="http://mock/v1",
            api_key="k",
            model_flash="v-flash",
            model_swift="v-swift",
            model_pro="v-pro",
            cwd=tmp_path,
            enable_critic=False,
            max_turns=1,
        ),
        router=ThreeTierRouter(cfg_max, _LoopingGateway()),  # type: ignore[arg-type]
        tools=reg,
        system_prompt="SYS",
    )
    report_err = await loop_err.run("Tác vụ chạy hết lượt", env_info=_minimal_env(tmp_path))
    assert report_err.stop_reason == "max_turns"
