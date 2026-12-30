"""Tests for v0.7.0 upgrades (PDF multi-page, GUI guard, Critic memory/vision, 0-token prune, agency persona)."""

from __future__ import annotations

import ast
import base64
import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.context import ContextAndImagePruner
from vnpt_harness.core.guards import StuckLoopDetector
from vnpt_harness.core.loop import BuilderAgentLoop
from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.probe import EnvironmentInfo
from vnpt_harness.core.verifier import TwoStageVerifier, instruction_requires_output
from vnpt_harness.llm.gateway import OpenAIGatewayProvider
from vnpt_harness.llm.router import CriticVerdict, ThreeTierRouter
from vnpt_harness.prompts import load_builder_system_prompt, select_domain_persona
from vnpt_harness.tools.registry import BaseTool, ToolRegistry
from vnpt_harness.tools.remote_tools import (
    RemoteBatchVisionTool,
    RemoteInspectDocumentTool,
    RemoteViewImageTool,
)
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


def _make_png_b64(w: int = 200, h: int = 120) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color=(240, 240, 240)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


@dataclass
class _FakeExecResult:
    return_code: int = 0
    stdout: str = ""
    stderr: str = ""


class _FakeEnv:
    def __init__(self, stdout: str, return_code: int = 0) -> None:
        self._stdout = stdout
        self._rc = return_code
        self.commands: list[str] = []

    async def exec(self, command: str, timeout_sec: int = 30) -> _FakeExecResult:  # noqa: ARG002
        self.commands.append(command)
        return _FakeExecResult(return_code=self._rc, stdout=self._stdout, stderr="")


class _FakeRouter:
    def __init__(self) -> None:
        self.flash_calls: list[dict[str, Any]] = []
        self.critic_calls: list[dict[str, Any]] = []

    async def offload_flash(
        self,
        *,
        instruction: str,
        content: str,
        images: list[ImageAttachment] | None = None,
        max_tokens: int = 2048,
        use_pro_for_hard_vision: bool = False,
    ) -> str:
        self.flash_calls.append(
            {
                "instruction": instruction,
                "content": content,
                "images_count": len(images or []),
                "max_tokens": max_tokens,
                "use_pro": use_pro_for_hard_vision,
            }
        )
        return "Trang 3-4: Muc phat 2% moi ngay giao tre."

    async def run_critic(
        self,
        *,
        task_prompt: str,
        contract_block: str,
        artifacts_evidence: str,
        action_summary: str,
        images: list[ImageAttachment] | None = None,
        use_pro: bool = True,
    ) -> CriticVerdict:
        self.critic_calls.append(
            {
                "task_prompt": task_prompt,
                "contract_block": contract_block,
                "artifacts_evidence": artifacts_evidence,
                "action_summary": action_summary,
                "images_count": len(images or []),
                "use_pro": use_pro,
            }
        )
        return CriticVerdict(passed=True, raw_text='{"verdict": "PASS"}')


def test_stuck_detector_allows_gui_when_screen_changed_and_skips_plan_updates() -> None:
    det = StuckLoopDetector()
    args = {"action": "click", "x": 400, "y": 300}
    s1 = det.record("desktop_gui", args, False, "Trang thai man hinh: ĐÃ THAY ĐỔI sau thao tac.")
    assert not s1.is_stuck
    # update_task_plan is transparent
    assert not det.record("update_task_plan", {"goal": "x"}, False, "ok").is_stuck
    # Repeating desktop_gui when screen CHANGED must NOT trigger stuck
    s2 = det.record("desktop_gui", args, False, "Trang thai man hinh: ĐÃ THAY ĐỔI sau scroll.")
    assert not s2.is_stuck

    # Same desktop_gui call WITHOUT screen change MUST trigger stuck
    s3 = det.record("desktop_gui", args, False, "Trang thai man hinh: KHONG DOI.")
    assert s3.is_stuck
    assert "Repeated identical call" in s3.reason


@pytest.mark.asyncio
async def test_inspect_document_offloads_pages_beyond_two() -> None:
    png_b64 = _make_png_b64()
    payload = {
        "text": "## Trang 1/4\n(Trang dạng ảnh scan)\n\n## Trang 2/4\n(Trang dạng ảnh scan)\n\n## Trang 3/4\n(Trang dạng ảnh scan)\n\n## Trang 4/4\n(Trang dạng ảnh scan)",
        "images": [{"page": p, "b64": png_b64} for p in (1, 2, 3, 4)],
        "total_pages": 4,
        "scan_pages": [1, 2, 3, 4],
    }
    env = _FakeEnv(json.dumps(payload, ensure_ascii=False))
    router = _FakeRouter()
    tool = RemoteInspectDocumentTool(env, router=router)  # type: ignore[arg-type]

    res = await tool.execute({"path": "/app/files/quy_che.pdf"})
    assert not res.is_error
    assert len(res.images) == 2  # orchestrator keeps <= 2 images
    assert len(router.flash_calls) == 1
    assert router.flash_calls[0]["images_count"] == 2  # pages 3 & 4 offloaded to V Flash
    assert "Muc phat 2%" in res.content
    assert "đã render 4 trang scan" in res.content


@pytest.mark.asyncio
async def test_batch_vision_renders_more_than_two_pdf_pages() -> None:
    png_b64 = _make_png_b64()
    payload = {
        "items": [{"label": f"/app/files/ho_so.pdf#page{i}", "b64": png_b64} for i in range(1, 6)],
        "missing": [],
        "truncated": 0,
        "total_found": 1,
        "pdf_pages_info": [{"path": "/app/files/ho_so.pdf", "rendered": 5, "total": 5}],
    }
    env = _FakeEnv(json.dumps(payload, ensure_ascii=False))
    router = _FakeRouter()
    tool = RemoteBatchVisionTool(env, router=router)  # type: ignore[arg-type]

    res = await tool.execute({"paths": ["/app/files/ho_so.pdf"], "question": "Doc toan bo"})
    assert not res.is_error
    assert "Coverage: 5/5" in res.content
    assert "rendered" in res.content

    # Also ensure embedded Python in remote script compiles and allows up to 15 pages/PDF
    b64_cmd = env.commands[0].split("b64decode('", 1)[1].split("')", 1)[0]
    embedded_py = base64.b64decode(b64_cmd).decode("utf-8")
    ast.parse(embedded_py)
    assert "min(15, remaining_slots)" in embedded_py


@pytest.mark.asyncio
async def test_view_image_region_zoom() -> None:
    env = _FakeEnv(_make_png_b64(400, 300))
    tool = RemoteViewImageTool(env)
    res = await tool.execute({"path": "/app/files/bien_ban.png", "region": [20, 30, 140, 110], "note": "doc chu ky"})
    assert not res.is_error
    assert "[zoom [20, 30, 140, 110]]" in res.content
    assert len(res.images) == 1
    assert res.images[0].width == 180  # 120 * 1.5
    assert res.images[0].height == 120  # 80 * 1.5


@pytest.mark.asyncio
async def test_verifier_pins_early_reads_and_passes_ui_image_to_critic(tmp_path: Path) -> None:
    router = _FakeRouter()
    contract = TaskContract()
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Kiem tra giao dien GUI.",
        contract=contract,
        router=router,  # type: ignore[arg-type]
        enable_critic=True,
        max_critic_cycles=1,
    )

    # Turn 1 early read that would have dropped out of [-18:] before v0.7.0
    verifier.note_tool_execution(
        "inspect_document",
        {"path": "/app/files/quy_che.pdf"},
        "Document: /app/files/quy_che.pdf (4 trang)",
        False,
    )
    # 30 unrelated actions afterwards
    for i in range(30):
        verifier.note_tool_execution("python_exec", {"step": i}, f"ok {i}", False)

    ui_img = ImageAttachment(data_b64=_make_png_b64(), mime_type="image/jpeg", label="gui_final", width=200, height=120)
    verifier.note_tool_execution("desktop_gui", {"action": "click", "x": 10, "y": 20}, "Da luu thanh cong", False, images=[ui_img])
    verifier.note_tool_execution("desktop_gui", {"action": "screenshot"}, "Da luu thanh cong", False, images=[ui_img])

    outcome = await verifier.verify_before_finish(in_wrapup=False, current_turn=32)
    assert outcome.passed
    assert len(router.critic_calls) == 1
    call = router.critic_calls[0]
    assert "/app/files/quy_che.pdf" in call["action_summary"]
    assert call["images_count"] == 1


def test_instruction_requires_output_ignores_negation() -> None:
    neg = "Hoàn thành duyệt trên phần mềm. Không cần ghi file nào vào /app/output/."
    paths, req = instruction_requires_output(neg)
    assert paths == []
    assert not req

    pos = "Xuất báo cáo tại /app/output/answer.json sau khi kiểm tra."
    paths2, req2 = instruction_requires_output(pos)
    assert paths2 == ["/app/output/answer.json"]
    assert req2


@pytest.mark.asyncio
async def test_context_zero_token_pruner_skips_flash_compaction() -> None:
    # With 1000-token trigger and huge older tool output, pruning head+tail drops below trigger with 0 Flash calls
    pruner = ContextAndImagePruner(context_window=2000, trigger_ratio=0.70, target_ratio=0.40)
    router = _FakeRouter()
    msgs = [
        ConversationMessage(role="user", content="Nhiem vu", pinned=True),
        ConversationMessage(role="assistant", content="Doc log"),
        ConversationMessage(role="tool", tool_name="bash", content="HEAD_MARKER\n" + ("X" * 16_000) + "\nTAIL_MARKER"),
        ConversationMessage(role="assistant", content="ok"),
        ConversationMessage(role="user", content="tiep"),
        ConversationMessage(role="assistant", content="done"),
        ConversationMessage(role="user", content="verify"),
    ]
    out_msgs, res = await pruner.prepare(msgs, system_prompt="sys", router=router)  # type: ignore[arg-type]
    assert res.pruned_tool_outputs == 1
    assert not res.compacted
    assert len(router.flash_calls) == 0
    assert "HEAD_MARKER" in out_msgs[2].content
    assert "TAIL_MARKER" in out_msgs[2].content
    assert len(out_msgs[2].content) < 3500


def test_agency_domain_persona_selection_and_prefix_slot() -> None:
    k_gui, p_gui = select_domain_persona("Duyet phieu tren app", has_gui=True)
    assert k_gui == "desktop_rpa"

    k_fin, _ = select_domain_persona("Đối chiếu hóa đơn nhập kho và bảng giá", has_web=True)
    assert k_fin == "finance_erp"

    k_law, _ = select_domain_persona("Thẩm định hồ sơ dự thầu PDF 8 trang")
    assert k_law == "legal_tender"

    k_sre, _ = select_domain_persona("Fix broken python logging pipeline")
    assert k_sre == "sre_debugger"

    full = load_builder_system_prompt(has_desktop_mcp=False, has_browser=True, domain_persona=p_gui)
    assert full.index("Vai trò Chuyên gia") < full.index("Hướng dẫn công cụ đang kích hoạt")


@pytest.mark.asyncio
async def test_inspect_document_coverage_ledger_reports_unread_and_decode_errors() -> None:
    png_b64 = _make_png_b64()
    payload = {
        "text": "\n".join(f"## Trang {i}/16\n(Trang dạng ảnh scan)" for i in range(1, 17)),
        "images": [{"page": p, "b64": png_b64} for p in range(1, 13)],
        "total_pages": 16,
        "scan_pages": list(range(1, 17)),
    }
    env = _FakeEnv(json.dumps(payload, ensure_ascii=False))
    router = _FakeRouter()
    tool = RemoteInspectDocumentTool(env, router=router)  # type: ignore[arg-type]

    res = await tool.execute({"path": "/app/files/hop_dong_16_trang.pdf"})
    assert not res.is_error
    assert "[COVERAGE REPORT]" in res.content
    assert '"pages_unread": [13, 14, 15, 16]' in res.content
    assert "CHƯA ĐỌC ĐỦ TÀI LIỆU" in res.content


@pytest.mark.asyncio
async def test_verifier_tracks_mutation_and_readback_evidence(tmp_path: Path) -> None:
    router = _FakeRouter()
    contract = TaskContract()
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Cập nhật đơn hàng trên web app.",
        contract=contract,
        router=router,  # type: ignore[arg-type]
        enable_critic=True,
        max_critic_cycles=2,
    )

    verifier.note_tool_execution(
        "biz_http",
        {"method": "POST", "url": "http://shop.local:8080/admin/orders", "json_data": {"id": "DH-1"}},
        "HTTP 201 | POST http://shop.local:8080/admin/orders",
        False,
    )
    assert verifier.mutation_count == 1
    assert verifier.readback_count == 0
    assert not verifier.post_mutation_readback_verified

    out1 = await verifier.verify_before_finish(in_wrapup=False, current_turn=3)
    assert not out1.passed
    assert out1.stage == "stage_a"
    assert len(router.critic_calls) == 0  # v0.8 deterministic Stage A catches missing readback at 0 Critic tokens

    verifier.note_tool_execution(
        "biz_http",
        {"method": "GET", "url": "http://shop.local:8080/admin/orders/DH-1"},
        "HTTP 200 | GET http://shop.local:8080/admin/orders/DH-1 | trạng thái DA_DUYET",
        False,
    )
    assert verifier.readback_count == 1
    assert verifier.post_mutation_readback_verified
    out2 = await verifier.verify_before_finish(in_wrapup=False, current_turn=4)
    assert out2.passed
    assert '"post_mutation_readback_verified": true' in router.critic_calls[-1]["artifacts_evidence"]


@pytest.mark.asyncio
async def test_gateway_complete_respects_deadline_monotonic(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import time

    gw = OpenAIGatewayProvider(
        base_url="https://example.invalid/v1",
        api_key="dummy",
        max_retries=5,
        min_call_interval_sec=0.0,
    )

    async def _slow_stream(**kwargs: Any) -> LLMResponse:  # noqa: ARG001
        await asyncio.sleep(10.0)
        return LLMResponse(text="never", tool_calls=[], finish_reason="stop")

    monkeypatch.setattr(gw, "_call_non_streaming", _slow_stream)
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        await gw.complete(
            model="vnptai-hackathon-2026/v-pro",
            tier=ModelTier.PRO,
            messages=[ConversationMessage(role="user", content="hi")],
            system_prompt="sys",
            deadline_monotonic=start + 0.5,
        )
    assert (time.monotonic() - start) < 2.0


@pytest.mark.asyncio
async def test_loop_enforces_two_level_wrapup_and_forces_output(tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    executed_tools: list[str] = []

    class _DummyTool(BaseTool):
        def __init__(self, nm: str, base_dir: Path) -> None:
            self._nm = nm
            self._base = base_dir

        @property
        def spec(self) -> ToolSpec:
            return ToolSpec(name=self._nm, description=self._nm, parameters={"type": "object", "properties": {}})

        async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:  # noqa: ARG002
            executed_tools.append(self._nm)
            if self._nm == "write_file":
                (self._base / "output" / "answer.json").write_text('{"ok": true}', encoding="utf-8")
            return ToolResult(content=f"ok:{self._nm}")

    reg = ToolRegistry()
    for tname in ("inspect_document", "batch_vision_read", "read_file", "write_file", "verify_artifact"):
        reg.register(_DummyTool(tname, tmp_path))

    class _LoopRouter(ThreeTierRouter):
        def __init__(self, cfg: HarnessConfig, gw: OpenAIGatewayProvider) -> None:
            super().__init__(cfg, gw)
            self._step_i = 0

        async def advise_pro(self, **kwargs: Any) -> None:  # noqa: ARG002
            return None

        async def complete_orchestrator(self, **kwargs: Any) -> LLMResponse:  # noqa: ARG002
            self._step_i += 1
            if self._step_i in (1, 2):
                return LLMResponse(
                    text="",
                    tool_calls=[ToolCall(id=f"c{self._step_i}", name="read_file", arguments={"path": "/app/files/a.txt"})],
                    finish_reason="tool_use",
                    model="vnptai-hackathon-2026/v-pro",
                    tier=ModelTier.PRO,
                    usage=TokenUsage(10, 5),
                )
            if self._step_i == 3:  # T-2 level (max_turns=5 -> turn 3): batch_vision_read must be blocked
                return LLMResponse(
                    text="",
                    tool_calls=[ToolCall(id="c3", name="batch_vision_read", arguments={"paths": ["/app/files"]})],
                    finish_reason="tool_use",
                    model="vnptai-hackathon-2026/v-pro",
                    tier=ModelTier.PRO,
                    usage=TokenUsage(10, 5),
                )
            if self._step_i == 4:  # T-1 level (turn 4): inspect_document & read_file(/app/files) blocked, write_file allowed
                return LLMResponse(
                    text="",
                    tool_calls=[
                        ToolCall(id="c4a", name="inspect_document", arguments={"path": "/app/files/x.pdf"}),
                        ToolCall(id="c4b", name="read_file", arguments={"path": "/app/files/x.txt"}),
                        ToolCall(id="c4c", name="write_file", arguments={"path": "output/answer.json", "content": '{"ok": true}'}),
                    ],
                    finish_reason="tool_use",
                    model="vnptai-hackathon-2026/v-pro",
                    tier=ModelTier.PRO,
                    usage=TokenUsage(10, 5),
                )
            return LLMResponse(
                text="Hoan tat",
                tool_calls=[],
                finish_reason="stop",
                model="vnptai-hackathon-2026/v-pro",
                tier=ModelTier.PRO,
                usage=TokenUsage(10, 5),
            )

    cfg = HarnessConfig(
        base_url="http://localhost",
        api_key="x",
        model_flash="f",
        model_swift="s",
        model_pro="p",
        max_turns=5,
        enable_critic=False,
        cwd=tmp_path,
    )
    gw = OpenAIGatewayProvider(base_url=cfg.base_url, api_key=cfg.api_key)
    loop = BuilderAgentLoop(config=cfg, router=_LoopRouter(cfg, gw), tools=reg, system_prompt="sys")
    env = EnvironmentInfo(
        os_name="Linux",
        cwd=str(tmp_path),
        has_display=False,
        display_value="",
        has_computer_use_linux=False,
        has_chromium=False,
        output_dir_exists=True,
        output_dir_path=str(out_dir),
    )
    rep = await loop.run("Ghi /app/output/answer.json", env_info=env)

    assert rep.stop_reason == "verification_incomplete"
    assert rep.verification_status == "stage_a_only_unverified"
    assert "batch_vision_read" not in executed_tools
    assert "inspect_document" not in executed_tools
    assert "write_file" in executed_tools
    assert (out_dir / "answer.json").is_file()


@pytest.mark.asyncio
async def test_verifier_runs_critic_during_wrapup_when_deadline_has_headroom(tmp_path: Path) -> None:
    import time

    router = _FakeRouter()
    contract = TaskContract()
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Kiem tra giao dien GUI.",
        contract=contract,
        router=router,  # type: ignore[arg-type]
        enable_critic=True,
        max_critic_cycles=2,
    )
    verifier.note_tool_execution("desktop_gui", {"action": "click", "x": 10, "y": 20}, "OK ĐÃ THAY ĐỔI", False)
    verifier.note_tool_execution("desktop_gui", {"action": "screenshot"}, "OK screenshot", False)

    # Even when in_wrapup=True, if >= 30s remains to deadline, Critic MUST still run
    out1 = await verifier.verify_before_finish(
        in_wrapup=True,
        current_turn=37,
        deadline_monotonic=time.monotonic() + 45.0,
    )
    assert out1.used_critic
    assert len(router.critic_calls) == 1

    # When < 30s remains, Critic bypasses cleanly so task doesn't breach 600s
    out2 = await verifier.verify_before_finish(
        in_wrapup=True,
        current_turn=38,
        deadline_monotonic=time.monotonic() + 15.0,
    )
    assert out2.stage == "bypassed"


@pytest.mark.asyncio
async def test_router_records_pro_fallback_only_when_exhausted() -> None:
    from vnpt_harness.llm.router import RoutingContext

    class _ExhaustGateway(OpenAIGatewayProvider):
        async def complete(self, **kwargs: Any) -> LLMResponse:
            tier = kwargs["tier"]
            if tier == ModelTier.PRO:
                raise TimeoutError("V Pro exhausted retries")
            return LLMResponse(
                text="ok swift",
                tool_calls=[],
                finish_reason="stop",
                model="vnptai-hackathon-2026/v-swift",
                tier=ModelTier.SWIFT,
                usage=TokenUsage(10, 5),
            )

    cfg = HarnessConfig(
        base_url="https://api.example/v1",
        api_key="x",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
        default_orchestrator_tier="pro",
    )
    router = ThreeTierRouter(cfg, _ExhaustGateway(base_url=cfg.base_url, api_key="x"))
    resp = await router.complete_orchestrator(
        messages=[ConversationMessage(role="user", content="hi")],
        system_prompt="sys",
        tools=[],
        ctx=RoutingContext(turn=4),
    )
    assert resp.tier == ModelTier.SWIFT
    assert len(router.pro_fallbacks) == 1
    assert router.pro_fallbacks[0]["reason"] == "pro_exhausted:TimeoutError"
