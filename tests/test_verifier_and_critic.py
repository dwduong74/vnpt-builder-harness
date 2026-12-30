"""Tests for TaskContract, VerifyArtifactTool, Stage-A deterministic audit, and Stage-B Critic escalation loop."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.loop import BuilderAgentLoop
from vnpt_harness.core.plan_state import TaskContract, UpdateTaskPlanTool
from vnpt_harness.llm.router import ThreeTierRouter
from vnpt_harness.prompts import load_builder_system_prompt
from vnpt_harness.tools.artifact_validator import VerifyArtifactTool, audit_artifact_file
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.tools.shell_and_files import WriteFileTool
from vnpt_harness.types import LLMResponse, ModelTier, TokenUsage, ToolCall


@pytest.mark.asyncio
async def test_task_contract_pinned_rendering() -> None:
    contract = TaskContract()
    tool = UpdateTaskPlanTool(contract)
    res = await tool.execute(
        {
            "goal_summary": "Đối soát doanh thu quý 4",
            "deliverables": ["output/doi_soat.json"],
            "format_constraints": ["UTF-8 JSON", "làm tròn 2 chữ số"],
            "edge_cases": ["Loại bỏ đơn hủy"],
            "steps": [
                {"title": "Đọc dữ liệu", "status": "done"},
                {"title": "Tính toán & ghi JSON", "status": "in_progress"},
            ],
            "verification_checks": ["Tổng tỷ lệ == 100%"],
        }
    )
    assert not res.is_error
    block = contract.to_pinned_block()
    assert "output/doi_soat.json" in block
    assert "[x] 1. Đọc dữ liệu" in block
    assert "[>] 2. Tính toán & ghi JSON" in block


@pytest.mark.asyncio
async def test_artifact_validator_catches_schema_nan_csv_and_mojibake(tmp_path: Path) -> None:
    # 1. Missing file
    assert not audit_artifact_file(tmp_path / "missing.json").valid

    # 2. Empty file
    empty_f = tmp_path / "empty.json"
    empty_f.write_text("", encoding="utf-8")
    assert not audit_artifact_file(empty_f).valid

    # 3. JSON missing required key + NaN
    bad_json = tmp_path / "bad.json"
    bad_json.write_text('{"a": NaN}', encoding="utf-8")
    aud_j = audit_artifact_file(bad_json, expected_keys=["a", "b"])
    assert not aud_j.valid
    assert any("NaN" in i for i in aud_j.issues)
    assert any("Thiếu khóa JSON" in i for i in aud_j.issues)

    # 4. CSV inconsistent columns
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("col1,col2\n1,2\n3,4,5\n", encoding="utf-8")
    aud_c = audit_artifact_file(bad_csv, expected_columns=["col1", "col3"])
    assert not aud_c.valid
    assert any("không đồng nhất" in i for i in aud_c.issues)
    assert any("Thiếu cột CSV" in i for i in aud_c.issues)

    # 5. Vietnamese UTF-8 mojibake detection
    moj_txt = tmp_path / "moj.txt"
    moj_txt.write_text("ThÃ nh phá»‘ HÃ  Ná»™i", encoding="utf-8")
    aud_m = audit_artifact_file(moj_txt)
    assert not aud_m.valid
    assert any("mojibake" in i for i in aud_m.issues)

    # 6. Valid UTF-8 Vietnamese JSON via VerifyArtifactTool
    good_json = tmp_path / "good.json"
    good_json.write_text(json.dumps({"thanh_pho": "Hà Nội", "tong": 100}, ensure_ascii=False), encoding="utf-8")
    vtool = VerifyArtifactTool(tmp_path)
    tr = await vtool.execute({"path": "good.json", "expected_keys": ["thanh_pho", "tong"]})
    assert not tr.is_error
    assert "VALID" in tr.content


class _CriticEscalationGateway:
    """Simulates Critic catching a wrong JSON key, escalating to V Pro, fixing it, and passing."""

    def __init__(self) -> None:
        self.orchestrator_turn = 0
        self.critic_turn = 0
        self.orchestrator_tiers: list[ModelTier] = []

    async def complete(self, *, model: str, tier: ModelTier, messages, system_prompt: str, tools=None, **kwargs) -> LLMResponse:
        # Distinguish Critic calls (tools is None and critic persona in system_prompt)
        if tools is None and "Independent Grader Critic" in system_prompt:
            self.critic_turn += 1
            if self.critic_turn == 1:
                return LLMResponse(
                    text='```json\n{"verdict": "FAIL", "defects": ["Sai tên khóa: đang là sai_khoa, đề yêu cầu dung_khoa"], "fix_instructions": "Ghi lại với khóa dung_khoa"}\n```',
                    tool_calls=[],
                    finish_reason="stop",
                    usage=TokenUsage(input_tokens=150, output_tokens=40),
                    tier=tier,
                    model=model,
                )
            return LLMResponse(
                text='{"verdict": "PASS", "defects": [], "fix_instructions": ""}',
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(input_tokens=150, output_tokens=20),
                tier=tier,
                model=model,
            )

        self.orchestrator_turn += 1
        self.orchestrator_tiers.append(tier)

        if self.orchestrator_turn == 1:
            return LLMResponse(
                text="Ghi lần 1 (bị sai khóa).",
                tool_calls=[
                    ToolCall(
                        id="w1",
                        name="write_file",
                        arguments={"path": "output/ans.json", "content": '{"sai_khoa": 42}'},
                    )
                ],
                finish_reason="tool_use",
                usage=TokenUsage(input_tokens=200, output_tokens=30),
                tier=tier,
                model=model,
            )
        if self.orchestrator_turn == 2:
            # Tries to finish with wrong key -> Critic #1 will reject!
            return LLMResponse(
                text="Xong.",
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(input_tokens=220, output_tokens=10),
                tier=tier,
                model=model,
            )
        if self.orchestrator_turn == 3:
            # After Critic FAIL, router MUST have escalated this turn to V Pro!
            assert tier == ModelTier.PRO
            return LLMResponse(
                text="Sửa lại đúng khóa dung_khoa.",
                tool_calls=[
                    ToolCall(
                        id="w2",
                        name="write_file",
                        arguments={"path": "output/ans.json", "content": '{"dung_khoa": 42}'},
                    )
                ],
                finish_reason="tool_use",
                usage=TokenUsage(input_tokens=280, output_tokens=35),
                tier=tier,
                model=model,
            )
        return LLMResponse(
            text="Đã sửa xong.",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(input_tokens=300, output_tokens=15),
            tier=tier,
            model=model,
        )


@pytest.mark.asyncio
async def test_two_stage_verifier_critic_rejects_escalates_pro_and_recovers(tmp_path: Path) -> None:
    (tmp_path / "output").mkdir()
    cfg = HarnessConfig(
        base_url="http://mock/v1",
        api_key="test",
        model_flash="v-flash",
        model_swift="v-swift",
        model_pro="v-pro",
        cwd=tmp_path,
        enable_critic=True,
        max_critic_cycles=2,
    )
    gw = _CriticEscalationGateway()
    router = ThreeTierRouter(cfg, gw)  # type: ignore[arg-type]
    reg = ToolRegistry()
    reg.register(WriteFileTool(tmp_path))

    loop = BuilderAgentLoop(
        config=cfg,
        router=router,
        tools=reg,
        system_prompt=load_builder_system_prompt(has_browser=False, has_desktop_mcp=False),
    )
    report = await loop.run("Ghi JSON có khóa dung_khoa=42 vào output/ans.json")
    assert report.success_exit is True
    assert report.critic_rejections == 1
    assert report.pro_escalations >= 1
    saved = json.loads((tmp_path / "output" / "ans.json").read_text(encoding="utf-8"))
    assert saved == {"dung_khoa": 42}
