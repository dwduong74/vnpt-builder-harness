"""End-to-end deterministic test of BuilderAgentLoop v0.2 with TwoStageVerifier."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.loop import BuilderAgentLoop
from vnpt_harness.llm.router import ThreeTierRouter
from vnpt_harness.prompts import load_builder_system_prompt
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.tools.shell_and_files import ReadFileTool, WriteFileTool
from vnpt_harness.types import LLMResponse, ModelTier, TokenUsage, ToolCall


class _ScriptedGateway:
    """Simulates a Trajectory where Stage A catches missing file first, then writes & passes Stage B Critic."""

    def __init__(self) -> None:
        self.step = 0

    async def complete(self, *, model: str, tier: ModelTier, messages, system_prompt: str = "", tools=None, **kwargs) -> LLMResponse:
        if tools is None and "Independent Grader Critic" in system_prompt:
            return LLMResponse(
                text='{"verdict": "PASS", "defects": [], "fix_instructions": ""}',
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(input_tokens=180, output_tokens=20),
                tier=tier,
                model=model,
            )

        self.step += 1
        if self.step == 1:
            # Tries to stop BEFORE creating output/ket_qua.json -> Stage A (0-token) intercepts!
            return LLMResponse(
                text="Tôi nghĩ đã xong.",
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(input_tokens=200, output_tokens=20),
                tier=tier,
                model=model,
            )

        if self.step == 2:
            assert any("STAGE A" in m.content for m in messages if m.role == "user")
            return LLMResponse(
                text="Ghi tệp đầu ra.",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="write_file",
                        arguments={
                            "path": "output/ket_qua.json",
                            "content": json.dumps({"thanh_pho": "Hà Nội", "tong": 42}, ensure_ascii=False),
                        },
                    )
                ],
                finish_reason="tool_use",
                usage=TokenUsage(input_tokens=260, output_tokens=50),
                tier=tier,
                model=model,
            )

        return LLMResponse(
            text="Đã tạo output/ket_qua.json.",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(input_tokens=320, output_tokens=20),
            tier=tier,
            model=model,
        )


@pytest.mark.asyncio
async def test_builder_agent_loop_end_to_end_with_verifier_and_trace(tmp_path: Path) -> None:
    (tmp_path / "output").mkdir()
    cfg = HarnessConfig(
        base_url="http://mock/v1",
        api_key="test",
        model_flash="v-flash",
        model_swift="v-swift",
        model_pro="v-pro",
        cwd=tmp_path,
        log_dir=tmp_path / "logs",
    )
    gw = _ScriptedGateway()
    router = ThreeTierRouter(cfg, gw)  # type: ignore[arg-type]

    reg = ToolRegistry()
    reg.register(WriteFileTool(tmp_path))
    reg.register(ReadFileTool(tmp_path))

    trace_path = tmp_path / "logs" / "trace.jsonl"
    loop = BuilderAgentLoop(
        config=cfg,
        router=router,
        tools=reg,
        system_prompt=load_builder_system_prompt(has_browser=False, has_desktop_mcp=False),
        trace_file=trace_path,
    )

    report = await loop.run("Ghi kết quả JSON ra output/ket_qua.json")
    assert report.success_exit is True
    assert report.stop_reason == "completed"
    assert report.turns == 3
    assert report.tool_calls == 1
    assert report.token_summary["total_tokens"] == (220 + 310 + 340 + 200)

    out_data = json.loads((tmp_path / "output" / "ket_qua.json").read_text(encoding="utf-8"))
    assert out_data == {"thanh_pho": "Hà Nội", "tong": 42}
    assert trace_path.exists()
