"""Tests for v0.8.0 deterministic code gates and fail-closed verification."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.loop import BuilderAgentLoop
from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.verifier import (
    TwoStageVerifier,
    extract_expected_json_schema,
    instruction_forbids_input_edits,
    instruction_requires_policy_read,
    parse_remote_stage_a_output,
    validate_json_schema_types,
)
from vnpt_harness.llm.gateway import OpenAIGatewayProvider
from vnpt_harness.llm.router import CriticVerdict, ThreeTierRouter, _parse_critic_json
from vnpt_harness.prompts import load_builder_system_prompt
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.tools.remote_tools import RemoteBashTool
from vnpt_harness.types import ImageAttachment, LLMResponse, ModelTier, TokenUsage


class _SpyRouter:
    def __init__(self) -> None:
        self.critic_calls = 0
        self.last_critic_kwargs: dict[str, Any] = {}

    async def run_critic(
        self,
        *,
        task_prompt: str,  # noqa: ARG002
        contract_block: str,  # noqa: ARG002
        artifacts_evidence: str,  # noqa: ARG002
        action_summary: str,  # noqa: ARG002
        images: list[ImageAttachment] | None = None,  # noqa: ARG002
        use_pro: bool = True,  # noqa: ARG002
        deadline_monotonic: float | None = None,  # noqa: ARG002
    ) -> CriticVerdict:
        self.critic_calls += 1
        self.last_critic_kwargs = {
            "task_prompt": task_prompt,
            "contract_block": contract_block,
            "artifacts_evidence": artifacts_evidence,
            "action_summary": action_summary,
            "images": images,
            "use_pro": use_pro,
            "deadline_monotonic": deadline_monotonic,
        }
        return CriticVerdict(passed=True, verdict="PASS")


async def test_late_policy_clause_reaches_critic_once(tmp_path: Path) -> None:
    router = _SpyRouter()
    verifier = TwoStageVerifier(cwd=tmp_path, task_text="Đọc quy trình.", contract=TaskContract(), router=router)
    clause = "Mục 5. Đối chiếu với số còn lại trước giao dịch."
    for _ in range(2):
        verifier.note_tool_execution(
            "inspect_document", {"path": "/app/files/quy_trinh.pdf"}, "a" * 2000 + clause + "z" * 900, False
        )
    assert (await verifier.verify_before_finish()).passed
    assert router.last_critic_kwargs["action_summary"].count(clause) == 1


def test_extract_expected_json_schema_and_validate_types() -> None:
    prompt = """
Ghi kết quả vào `/app/output/answer.json`:
```json
{"dieu_chinh": [{"ma_hang": "<mã hàng>", "so_luong": <số lượng>, "phan_loai": "<mã>"}],
 "loai_khoi_bien_ban": [{"dong": <số>, "ma_ly_do": "<mã>"}],
 "tong_gia_tri_chenh_lech": <số nguyên đồng, có dấu>}
```
Không sửa, xóa tệp trong `/app/files/`.
"""
    assert instruction_forbids_input_edits(prompt)
    schema = extract_expected_json_schema(prompt)
    assert schema == {
        "dieu_chinh": "list",
        "loai_khoi_bien_ban": "list",
        "tong_gia_tri_chenh_lech": "number",
    }

    bad = {"dieu_chinh": {}, "tong_gia_tri_chenh_lech": "-451100"}
    issues = validate_json_schema_types(bad, schema)
    assert any("dieu_chinh" in x for x in issues)
    assert any("loai_khoi_bien_ban" in x for x in issues)
    assert any("tong_gia_tri_chenh_lech" in x for x in issues)

    good = {"dieu_chinh": [], "loai_khoi_bien_ban": [], "tong_gia_tri_chenh_lech": -451100}
    assert validate_json_schema_types(good, schema) == []


def test_instruction_requires_policy_read_only_when_task_uses_policy_or_procedure() -> None:
    assert instruction_requires_policy_read("Đọc quy chế chi tiền mặt trong /app/files/quy_che.pdf.")
    assert instruction_requires_policy_read("Xử lý theo quy trình nhập kho tại /app/files/quy_trinh.pdf.")
    assert not instruction_requires_policy_read("Quy chế nghỉ phép được lưu trữ trong hệ thống.")


@pytest.mark.asyncio
async def test_stage_a_blocks_missing_readback_and_unread_pdf_without_calling_critic(tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "answer.json").write_text(json.dumps({"da_duyet": ["DH-1"], "tu_choi": {}}), encoding="utf-8")

    prompt = """
Duyệt đơn trên GUI và ghi `/app/output/answer.json`:
```json
{"da_duyet": ["DH-1"], "tu_choi": {"DH-2": "MA"}}
```
"""
    router = _SpyRouter()
    v = TwoStageVerifier(
        cwd=tmp_path,
        task_text=prompt,
        contract=TaskContract(),
        router=router,  # type: ignore[arg-type]
        enable_critic=True,
        max_critic_cycles=1,
    )

    # 1. Mutation happened without post-mutation screenshot/zoom readback AND PDF had unread pages
    v.note_tool_execution(
        "inspect_document",
        {"path": "/app/files/quy_che.pdf"},
        'Document: /app/files/quy_che.pdf (15 trang)\n[COVERAGE REPORT]\n{"total_pages": 15, "pages_read": [1,2], "pages_unread": [13,14,15], "decode_errors": []}',
        False,
    )
    v.note_tool_execution("desktop_gui", {"action": "click", "x": 100, "y": 200}, "OK ĐÃ THAY ĐỔI", False)

    out1 = await v.verify_before_finish(in_wrapup=False, current_turn=10, deadline_monotonic=time.monotonic() + 200.0)
    assert not out1.passed
    assert out1.stage == "stage_a"
    assert router.critic_calls == 0  # Deterministic code caught it with 0 Critic tokens!
    assert any("đọc lại" in d for d in out1.defects)
    assert any("chưa đọc" in d for d in out1.defects)

    # 2. Agent reads pages 13-15 AND takes final screenshot readback -> Stage A clears and proceeds to Critic PASS
    v.note_tool_execution(
        "inspect_document",
        {"path": "/app/files/quy_che.pdf", "page_range": "13-15"},
        'Document: /app/files/quy_che.pdf (15 trang)\n[COVERAGE REPORT]\n{"total_pages": 15, "pages_read": [13,14,15], "pages_unread": [], "decode_errors": []}',
        False,
    )
    v.note_tool_execution("desktop_gui", {"action": "screenshot"}, "OK screenshot", False)

    out2 = await v.verify_before_finish(in_wrapup=False, current_turn=12, deadline_monotonic=time.monotonic() + 180.0)
    assert out2.passed
    assert out2.verification_status == "verified_pass"
    assert router.critic_calls == 1


@pytest.mark.asyncio
async def test_stage_a_requires_reading_referenced_policy_before_critic(tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "answer.json").write_text(json.dumps({"approved": []}), encoding="utf-8")
    router = _SpyRouter()
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Đọc quy chế `/app/files/quy_che.pdf` rồi ghi `/app/output/answer.json`.",
        contract=TaskContract(),
        router=router,  # type: ignore[arg-type]
    )

    missing = await verifier.verify_before_finish(
        in_wrapup=False,
        current_turn=1,
        deadline_monotonic=time.monotonic() + 120,
    )
    assert not missing.passed
    assert missing.should_retry
    assert any("chưa ghi nhận lần đọc" in issue for issue in missing.defects)
    assert router.critic_calls == 0

    verifier.note_tool_execution(
        "inspect_document",
        {"path": "/app/files/quy_che.pdf"},
        'Document: /app/files/quy_che.pdf\n[COVERAGE REPORT]\n{"total_pages": 1, "pages_read": [1], "pages_unread": [], "decode_errors": []}',
        False,
    )
    passed = await verifier.verify_before_finish(
        in_wrapup=False,
        current_turn=2,
        deadline_monotonic=time.monotonic() + 120,
    )
    assert passed.passed
    assert router.critic_calls == 1


@pytest.mark.asyncio
async def test_gui_policy_zoom_is_sent_to_critic_without_treating_generic_screenshot_as_read(tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "answer.json").write_text('{"approved": []}', encoding="utf-8")
    router = _SpyRouter()
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Đọc quy chế trên ứng dụng rồi ghi /app/output/answer.json.",
        contract=TaskContract(),
        router=router,  # type: ignore[arg-type]
    )
    initial_image = ImageAttachment(data_b64="initial", width=1280, height=720)
    navigation_image = ImageAttachment(data_b64="navigation", width=1280, height=720)
    policy_image = ImageAttachment(data_b64="policy-page", width=1230, height=525)
    verifier.note_tool_execution("desktop_gui", {"action": "screenshot"}, "Initial screen", False, [initial_image])
    verifier.note_tool_execution(
        "desktop_gui",
        {"action": "click", "x": 110, "y": 100},
        "Opened policy link",
        False,
        [navigation_image],
    )

    missing = await verifier.verify_before_finish(
        in_wrapup=False,
        current_turn=2,
        deadline_monotonic=time.monotonic() + 120,
    )
    assert missing.should_retry
    assert router.critic_calls == 0

    verifier.note_tool_execution(
        "desktop_gui",
        {"action": "zoom_region", "x1": 10, "y1": 10, "x2": 100, "y2": 100},
        "Zoomed document image",
        False,
        [policy_image],
    )
    passed = await verifier.verify_before_finish(
        in_wrapup=False,
        current_turn=3,
        deadline_monotonic=time.monotonic() + 120,
    )

    assert passed.passed
    assert router.critic_calls == 1
    assert router.last_critic_kwargs["images"][0] is policy_image
    assert "Ứng viên bằng chứng đọc quy chế qua GUI" in router.last_critic_kwargs["artifacts_evidence"]


@pytest.mark.asyncio
async def test_critic_receives_initial_and_final_ui_state_and_remote_evidence(tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "answer.json").write_text('{"ok": true}', encoding="utf-8")

    async def checker() -> dict[str, Any]:
        return {"issues": [], "evidence_blocks": ["DB diff: DMH-6238 received fully"]}

    router = _SpyRouter()
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Complete the task and write /app/output/answer.json.",
        contract=TaskContract(),
        router=router,  # type: ignore[arg-type]
        remote_stage_a_checker=checker,
    )
    verifier.note_tool_execution("desktop_gui", {"action": "screenshot"}, "Initial form status", False)
    verifier.note_tool_execution("desktop_gui", {"action": "screenshot"}, "Final form status", False)

    outcome = await verifier.verify_before_finish(
        in_wrapup=False,
        current_turn=2,
        deadline_monotonic=time.monotonic() + 120,
    )
    assert outcome.passed
    evidence = router.last_critic_kwargs["artifacts_evidence"]
    assert "Initial form status" in evidence
    assert "Final form status" in evidence
    assert "DB diff: DMH-6238 received fully" in evidence


@pytest.mark.asyncio
async def test_prior_critic_rejection_stays_failed_if_followup_is_bypassed(tmp_path: Path) -> None:
    class _RejectingRouter(_SpyRouter):
        async def run_critic(self, **kwargs: Any) -> CriticVerdict:
            self.critic_calls += 1
            self.last_critic_kwargs = kwargs
            return CriticVerdict(
                passed=False,
                verdict="FAIL",
                defects=["previous major defect"],
                fix_instructions="fix it",
            )

    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "answer.json").write_text('{"ok": true}', encoding="utf-8")
    router = _RejectingRouter()
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Complete the task and write /app/output/answer.json.",
        contract=TaskContract(),
        router=router,  # type: ignore[arg-type]
    )

    rejected = await verifier.verify_before_finish(
        in_wrapup=False,
        current_turn=1,
        deadline_monotonic=time.monotonic() + 120,
    )
    assert rejected.should_retry

    bypassed = await verifier.verify_before_finish(
        in_wrapup=False,
        current_turn=2,
        deadline_monotonic=time.monotonic() + 5,
    )
    assert not bypassed.passed
    assert bypassed.verification_status == "failed"
    assert bypassed.defects == ["previous major defect"]


@pytest.mark.asyncio
async def test_critic_api_failure_is_fail_closed_uncertain() -> None:
    class _BrokenGateway(OpenAIGatewayProvider):
        async def complete(self, **kwargs: Any):  # noqa: ARG002
            raise TimeoutError("gateway down")

    cfg = HarnessConfig(
        base_url="https://api.example/v1",
        api_key="x",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
    )
    router = ThreeTierRouter(cfg, _BrokenGateway(base_url=cfg.base_url, api_key="x"))
    verdict = await router.run_critic(
        task_prompt="test",
        contract_block="none",
        artifacts_evidence="none",
        action_summary="none",
        use_pro=True,
    )
    assert not verdict.passed
    assert verdict.verdict == "UNCERTAIN"
    assert "critic_error:" in verdict.raw_text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retry_text", "expected_pass"),
    [
        ('{"verdict":"PASS","defects":[],"fix_instructions":""}', True),
        ("still not json", False),
    ],
)
async def test_critic_retries_malformed_json_once_and_remains_fail_closed(
    retry_text: str,
    expected_pass: bool,
) -> None:
    class _ScriptedGateway(OpenAIGatewayProvider):
        def __init__(self) -> None:
            super().__init__(base_url="https://api.example/v1", api_key="x")
            self.calls: list[dict[str, Any]] = []

        async def complete(self, **kwargs: Any) -> LLMResponse:
            self.calls.append(kwargs)
            response_text = "" if len(self.calls) == 1 else retry_text
            return LLMResponse(
                text=response_text,
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(input_tokens=2, output_tokens=1),
                tier=ModelTier.PRO,
                model="vnptai-hackathon-2026/v-pro",
            )

    cfg = HarnessConfig(
        base_url="https://api.example/v1",
        api_key="x",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
    )
    gateway = _ScriptedGateway()
    router = ThreeTierRouter(cfg, gateway)

    verdict = await router.run_critic(
        task_prompt="test task",
        contract_block="contract",
        artifacts_evidence="evidence",
        action_summary="actions",
        use_pro=True,
    )

    assert len(gateway.calls) == 2
    assert "Lần trả lời trước không phải JSON hợp lệ" in gateway.calls[1]["messages"][0].content
    assert gateway.calls[0]["extra_body"]["response_format"]["type"] == "json_schema"
    assert gateway.calls[1]["stream"] is False
    assert gateway.calls[1]["reasoning_effort"] is None
    assert verdict.passed is expected_pass
    if not expected_pass:
        assert verdict.verdict == "UNCERTAIN"


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        '{"defects": []}',
        '{"verdict": "PASS"}',
        '{"verdict": "MAYBE", "defects": []}',
        '{"verdict": "PASS", "defects": "none"}',
    ],
)
def test_critic_parser_rejects_malformed_or_ambiguous_responses(raw: str) -> None:
    verdict = _parse_critic_json(raw)
    assert not verdict.passed
    assert verdict.verdict == "UNCERTAIN"


def test_critic_parser_accepts_only_explicit_clean_pass() -> None:
    verdict = _parse_critic_json('{"verdict":"PASS","defects":[],"fix_instructions":""}')
    assert verdict.passed
    assert verdict.verdict == "PASS"


def test_remote_stage_a_output_rejects_nonzero_empty_or_invalid_results() -> None:
    with pytest.raises(RuntimeError, match="return_code=1"):
        parse_remote_stage_a_output(1, "", "container failed")
    with pytest.raises(ValueError, match="empty stdout"):
        parse_remote_stage_a_output(0, "", "")
    with pytest.raises(ValueError, match="invalid payload"):
        parse_remote_stage_a_output(0, '{"issues": [], "evidence_blocks": ["ok", 1]}', "")

    assert parse_remote_stage_a_output(0, '{"issues": [], "evidence_blocks": []}', "") == {
        "issues": [],
        "evidence_blocks": [],
    }


@pytest.mark.asyncio
async def test_remote_stage_a_failure_is_reported_as_unverified(tmp_path: Path) -> None:
    async def broken_checker() -> dict[str, Any]:
        raise RuntimeError("container exec failed")

    router = _SpyRouter()
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Complete the task.",
        contract=TaskContract(),
        router=router,  # type: ignore[arg-type]
        remote_stage_a_checker=broken_checker,
    )
    outcome = await verifier.verify_before_finish(
        in_wrapup=False,
        current_turn=1,
        deadline_monotonic=time.monotonic() + 120,
    )

    assert not outcome.passed
    assert outcome.should_retry
    assert outcome.verification_status == "failed"
    assert any("Remote Stage-A checker failed" in issue for issue in outcome.defects)
    assert router.critic_calls == 0


@pytest.mark.asyncio
async def test_stage_a_exhaustion_stops_without_claiming_pass(tmp_path: Path) -> None:
    async def checker() -> dict[str, Any]:
        return {"issues": ["missing read-back"], "evidence_blocks": []}

    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Complete the task.",
        contract=TaskContract(),
        remote_stage_a_checker=checker,
    )
    verifier.stage_a_failures = 2
    outcome = await verifier.verify_before_finish(
        in_wrapup=False,
        current_turn=3,
        deadline_monotonic=time.monotonic() + 20,
    )

    assert not outcome.passed
    assert not outcome.should_retry
    assert outcome.stage == "stage_a_exhausted"
    assert outcome.verification_status == "missing_evidence"


@pytest.mark.asyncio
async def test_loop_reports_verification_incomplete_without_retry_budget(tmp_path: Path) -> None:
    class _EmptyGateway:
        async def complete(self, *, model: str, tier: ModelTier, **kwargs: Any) -> LLMResponse:
            return LLMResponse(
                text="Done.",
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(input_tokens=10, output_tokens=2),
                tier=tier,
                model=model,
            )

    async def checker() -> dict[str, Any]:
        return {"issues": ["remote evidence unavailable"], "evidence_blocks": []}

    cfg = HarnessConfig(
        base_url="https://api.example/v1",
        api_key="x",
        model_flash="v-flash",
        model_swift="v-swift",
        model_pro="v-pro",
        cwd=tmp_path,
        max_turns=5,
    )
    loop = BuilderAgentLoop(
        config=cfg,
        router=ThreeTierRouter(cfg, _EmptyGateway()),  # type: ignore[arg-type]
        tools=ToolRegistry(),
        system_prompt=load_builder_system_prompt(has_browser=False, has_desktop_mcp=False),
        remote_stage_a_checker=checker,
    )

    report = await loop.run("Complete the task.")

    assert report.stop_reason == "verification_incomplete"
    assert report.verification_status == "missing_evidence"
    assert not report.success_exit


@pytest.mark.asyncio
async def test_remote_bash_blocks_bulk_pdftoppm_loop() -> None:
    bash = RemoteBashTool(environment=object())
    res = await bash.execute({"command": "for i in $(seq 1 20); do pdftoppm -png tl_$i.pdf p_$i; done"})
    assert res.is_error
    assert "BỊ CHẶN" in res.content


def test_classify_mutation_readback_recognizes_erp_python_and_curl_get() -> None:
    mut1, rb1 = TwoStageVerifier._classify_mutation_readback("biz_http", {"url": "http://shop.local:8080/erp?m=kho"}, "HTTP 200")
    assert not mut1 and rb1

    mut2, rb2 = TwoStageVerifier._classify_mutation_readback(
        "python_exec",
        {"code": "import urllib.request; print(urllib.request.urlopen('http://erp.local:8080/products').read())"},
        "SP1: GN=95000",
    )
    assert not mut2 and rb2

    mut3, rb3 = TwoStageVerifier._classify_mutation_readback(
        "bash",
        {"command": "curl -s http://erp.local:8080/products"},
        "name='SP1'",
    )
    assert not mut3 and rb3


def test_python_http_classifier_ignores_unrelated_data_and_dict_get() -> None:
    get_only = """
import urllib.request
data = {"quantity": 3}
req = urllib.request.Request("http://erp.local/products", headers={"Cookie": "x"})
print(urllib.request.urlopen(req).read())
"""
    mut, readback = TwoStageVerifier._classify_python_http(get_only)
    assert not mut and readback

    post_without_readback = """
import urllib.request
req = urllib.request.Request("http://erp.local/products", data=body)
urllib.request.urlopen(req)
status = result.get("status")
"""
    mut, readback = TwoStageVerifier._classify_python_http(post_without_readback)
    assert mut and not readback

    post_then_readback = """
import urllib.request
req = urllib.request.Request("http://erp.local/products", data=body)
urllib.request.urlopen(req)
print(urllib.request.urlopen("http://erp.local/products").read())
"""
    mut, readback = TwoStageVerifier._classify_python_http(post_then_readback)
    assert mut and readback

    helper_calls = """
import urllib.request
def get(url):
    req = urllib.request.Request(url, headers={"Cookie": "x"})
    return urllib.request.urlopen(req).read()
def post(body):
    req = urllib.request.Request("http://erp.local/update", data=body)
    return urllib.request.urlopen(req).read()
post(b"quantity=3")
print(get("http://erp.local/item"))
"""
    mut, readback = TwoStageVerifier._classify_python_http(helper_calls)
    assert mut and readback


def test_batch_coverage_reconciles_retry_by_actual_item_paths(tmp_path: Path) -> None:
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Read the supplied files.",
        contract=TaskContract(),
    )
    first = {
        "items_read_paths": ["/app/files/a.png"],
        "missing": [{"path": "/app/files/b.png", "reason": "not_found"}],
        "truncated_items": ["/app/files/c.png"],
        "pdf_pages_info": [{"path": "/app/files/doc.pdf", "unread_pages": [3]}],
        "decode_errors": [],
    }
    verifier._update_pending_coverage("batch_vision_read", {"paths": ["/app/files/*"]}, first)
    assert len(verifier.pending_evidence_issues()) == 3

    retry = {
        "items_read_paths": [
            "/app/files/b.png",
            "/app/files/c.png",
            "/app/files/doc.pdf#page3",
        ],
        "missing": [],
        "truncated_items": [],
        "pdf_pages_info": [{"path": "/app/files/doc.pdf", "unread_pages": []}],
        "decode_errors": [],
    }
    verifier._update_pending_coverage(
        "batch_vision_read",
        {"paths": ["/app/files/b.png", "/app/files/c.png", "/app/files/doc.pdf"]},
        retry,
    )
    assert verifier.pending_evidence_issues() == []


def test_gui_screenshot_readback_is_fresh_and_channel_matched(tmp_path: Path) -> None:
    gui_verifier = TwoStageVerifier(cwd=tmp_path, task_text="Update the GUI.", contract=TaskContract())
    gui_verifier.note_tool_execution(
        "desktop_gui",
        {"action": "click", "x": 20, "y": 30},
        "GUI updated and screenshot attached",
        False,
        images=[object()],
    )
    assert gui_verifier.post_mutation_readback_verified

    cross_channel_verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Update the web app.",
        contract=TaskContract(),
    )
    cross_channel_verifier.note_tool_execution(
        "biz_http",
        {"method": "POST", "url": "http://erp.local/orders"},
        "HTTP 200",
        False,
    )
    cross_channel_verifier.note_tool_execution(
        "desktop_gui",
        {"action": "screenshot"},
        "GUI screenshot",
        False,
    )
    assert not cross_channel_verifier.post_mutation_readback_verified

    stale_zoom_verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Update the GUI.",
        contract=TaskContract(),
    )
    stale_zoom_verifier.note_tool_execution(
        "desktop_gui",
        {"action": "screenshot"},
        "Fresh initial screenshot",
        False,
        images=[object()],
    )
    stale_zoom_verifier.note_tool_execution(
        "desktop_gui",
        {"action": "click", "x": 20, "y": 30, "screenshot_after": False},
        "Click completed without a fresh screenshot",
        False,
    )
    stale_zoom_verifier.note_tool_execution(
        "desktop_gui",
        {"action": "zoom_region", "x1": 1, "y1": 1, "x2": 10, "y2": 10},
        "Zoomed cached screenshot",
        False,
        images=[object()],
    )
    assert not stale_zoom_verifier.post_mutation_readback_verified
