"""Unit tests for VNPT Builder Harness v0.4 upgrades:
1. Zero-dependency stdlib `.xlsx` reader, cell patcher, and writer (`xlsx_stdlib.py`)
2. `RemoteBatchVisionTool` (`batch_vision_read`) chunking via V Flash + coverage/missing reporting
3. Chachamaru Non-Executing `AdvisorVerdict` JSON parsing + `trigger_hash` deduplication
4. 4-Contract Blind Reviewer treating `UNCERTAIN` as not passed
5. Per-model adaptive pacer isolation (`v-swift` 429 does not throttle `v-flash`)
6. Runtime Floor Guardrail blocking `/app/.session` and `/app/.gui_token` overwrites
"""

from __future__ import annotations

import base64
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from vnpt_harness.config import HarnessConfig
from vnpt_harness.llm.gateway import OpenAIGatewayProvider
from vnpt_harness.llm.router import ThreeTierRouter, _parse_critic_json
from vnpt_harness.tools.remote_tools import RemoteBatchVisionTool, RemoteWriteFileTool
from vnpt_harness.tools.xlsx_stdlib import format_xlsx_preview, read_xlsx, update_xlsx_cells, write_new_xlsx
from vnpt_harness.types import LLMResponse, ModelTier, TokenUsage


def _png_b64(w: int = 200, h: int = 120) -> str:
    img = Image.new("RGB", (w, h), (235, 240, 245))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_xlsx_stdlib_write_read_and_patch_vietnamese_utf8(tmp_path: Path) -> None:
    src = tmp_path / "data.xlsx"
    dst = tmp_path / "out.xlsx"

    write_new_xlsx(
        src,
        {
            "Sổ chi": [
                ["Kỳ kế toán", "Ngày chốt", "Văn phòng phẩm", "Trạng thái"],
                ["01/2026", "31/01/2026", None, None],
                ["02/2026", "28/02/2026", 500000, "Cũ"],
            ]
        },
    )
    loaded = read_xlsx(src)
    assert "Sổ chi" in loaded
    assert loaded["Sổ chi"]["cells"]["A1"] == "Kỳ kế toán"
    assert loaded["Sổ chi"]["cells"]["C3"] == 500000

    update_xlsx_cells(
        src,
        dst,
        {
            "Sổ chi": {
                "C2": 1500000,
                "D2": "Đã duyệt",
                "E2": "=SUM(C2:C3)",
            }
        },
    )
    patched = read_xlsx(dst)
    assert patched["Sổ chi"]["cells"]["C2"] == 1500000
    assert patched["Sổ chi"]["cells"]["D2"] == "Đã duyệt"
    assert patched["Sổ chi"]["formulas"]["E2"] == "=SUM(C2:C3)"
    assert patched["Sổ chi"]["cells"]["B2"] == "31/01/2026"

    prev = format_xlsx_preview(dst)
    assert "Sổ chi" in prev
    assert "Đã duyệt" in prev
    assert "=SUM(C2:C3)" in prev


@pytest.mark.asyncio
async def test_batch_vision_read_chunks_and_reports_coverage_and_missing() -> None:
    sample_b64 = _png_b64()
    payload = {
        "items": [{"label": f"/app/files/hd_{i}.png", "b64": sample_b64} for i in range(1, 7)],
        "missing": [{"path": "/app/files/missing.png", "reason": "not_found"}],
        "truncated": 0,
        "total_found": 6,
    }

    class _MockEnv:
        async def exec(self, *, command: str, timeout_sec: int = 45):
            return SimpleNamespace(return_code=0, stdout=json.dumps(payload), stderr="")

    flash_calls: list[int] = []

    class _MockRouter:
        async def offload_flash(self, *, instruction: str, content: str, images=None, max_tokens: int = 2048):
            flash_calls.append(len(images or []))
            return f"Trích xuất OK ({len(images or [])} ảnh)"

    tool = RemoteBatchVisionTool(_MockEnv(), router=_MockRouter(), chunk_size=4)  # type: ignore[arg-type]
    res = await tool.execute(
        {
            "paths": ["/app/files/hoa_don", "/app/files/missing.png"],
            "question": "Trích xuất mã hóa đơn và tổng tiền",
        }
    )
    assert not res.is_error
    assert sorted(flash_calls) == [2, 4]
    assert "Coverage: 6/6" in res.content
    assert "missing.png" in res.content


@pytest.mark.asyncio
async def test_advisor_verdict_json_parsing_and_trigger_hash_dedup() -> None:
    calls = 0

    class _FakeGateway:
        async def complete(self, **kwargs) -> LLMResponse:
            nonlocal calls
            calls += 1
            return LLMResponse(
                text=json.dumps(
                    {
                        "decision": "PLAN",
                        "summary": "Thiếu openpyxl trong container",
                        "executor_instructions": [
                            "Import /tmp/vh_xlsx.py để đọc và cập nhật tệp Excel.",
                            "Gọi verify_artifact sau khi ghi /app/output/data.xlsx.",
                        ],
                        "confidence": 0.92,
                    },
                    ensure_ascii=False,
                ),
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(200, 80),
                tier=ModelTier.PRO,
                model="vnptai-hackathon-2026/v-pro",
            )

    cfg = HarnessConfig(
        base_url="https://api.genai.vnpt.vn/llm/v1",
        api_key="k",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
    )
    router = ThreeTierRouter(cfg, _FakeGateway())  # type: ignore[arg-type]
    adv1 = await router.advise_pro(task_prompt="Xử lý Excel", situation="ModuleNotFoundError: openpyxl", trigger_key="err_openpyxl")
    adv2 = await router.advise_pro(task_prompt="Xử lý Excel", situation="ModuleNotFoundError: openpyxl", trigger_key="err_openpyxl")

    assert adv1 is not None and adv2 is not None
    assert calls == 1  # Deduplicated by trigger_hash!
    assert adv1.decision == "PLAN"
    assert len(adv1.executor_instructions) == 2
    assert "CỐ VẤN ĐỘC LẬP V PRO (PLAN" in adv1.to_prompt_block()


def test_four_contract_critic_treats_uncertain_as_not_passed() -> None:
    v_uncertain = _parse_critic_json('{"verdict": "UNCERTAIN", "defects": [], "fix_instructions": "Chụp thêm bằng chứng"}')
    assert not v_uncertain.passed
    assert v_uncertain.verdict == "UNCERTAIN"
    assert len(v_uncertain.defects) == 1

    v_pass = _parse_critic_json('{"verdict": "PASS", "defects": [], "fix_instructions": ""}')
    assert v_pass.passed
    assert v_pass.verdict == "PASS"


def test_per_model_adaptive_pacer_isolation() -> None:
    OpenAIGatewayProvider._cooldown_until_by_model.clear()
    OpenAIGatewayProvider._cooldown_until = 0.0
    gw = OpenAIGatewayProvider(
        base_url="http://localhost",
        api_key="k",
        min_call_interval_sec=1.5,
        cooldown_interval_sec=3.5,
        cooldown_duration_sec=35.0,
    )
    now = time.monotonic()
    gw._trigger_adaptive_cooldown("vnptai-hackathon-2026/v-swift")
    assert OpenAIGatewayProvider._cooldown_until_by_model.get("vnptai-hackathon-2026/v-swift", 0.0) >= now + 30.0
    assert OpenAIGatewayProvider._cooldown_until_by_model.get("vnptai-hackathon-2026/v-flash", 0.0) == 0.0
    # Cleanup shared class state
    OpenAIGatewayProvider._cooldown_until_by_model.clear()
    OpenAIGatewayProvider._cooldown_until = 0.0


@pytest.mark.asyncio
async def test_write_file_guardrail_blocks_session_overwrite() -> None:
    called = False

    class _MockEnv:
        async def exec(self, *, command: str, timeout_sec: int = 45):
            nonlocal called
            called = True
            return SimpleNamespace(return_code=0, stdout="ok", stderr="")

    wf = RemoteWriteFileTool(_MockEnv())
    res = await wf.execute({"path": "/app/.session", "content": "corrupted"})
    assert res.is_error
    assert "GUARDRAIL" in res.content
    assert not called


@pytest.mark.asyncio
async def test_gui_unchanged_state_hash_triggers_hard_cutoff_and_biz_http_blocks_duplicate_post() -> None:
    from vnpt_harness.tools.remote_tools import RemoteBizHttpTool, RemoteUnifiedGuiTool

    same_png = _png_b64(1280, 720)

    class _StaticGuiEnv:
        async def exec(self, *, command: str, timeout_sec: int = 45):
            return SimpleNamespace(
                return_code=0,
                stdout=json.dumps({"results": [{"type": "click", "status": 200}], "image_b64": same_png}),
                stderr="",
            )

    gui = RemoteUnifiedGuiTool(_StaticGuiEnv(), mode="http_8000")
    r0 = await gui.execute({"action": "screenshot"})
    assert not r0.is_error
    r1 = await gui.execute({"action": "click", "x": 820, "y": 720})
    assert not r1.is_error
    assert "KHÔNG ĐỔI" in r1.content
    r2 = await gui.execute({"action": "click", "x": 830, "y": 725})
    assert r2.is_error  # Hard cutoff on 2nd consecutive unchanged screen!
    assert "CẮT VÒNG LẶP GUI" in r2.content

    class _OkPostEnv:
        async def exec(self, *, command: str, timeout_sec: int = 45):
            return SimpleNamespace(return_code=0, stdout="HTTP 200 | POST http://shop.local:8080/erp", stderr="")

    biz = RemoteBizHttpTool(_OkPostEnv())
    p1 = await biz.execute({"url": "http://shop.local:8080/erp", "method": "POST", "form_data": {"id": "1", "qty": "5"}})
    assert not p1.is_error
    p2 = await biz.execute({"url": "http://shop.local:8080/erp", "method": "POST", "form_data": {"id": "1", "qty": "5"}})
    assert p2.is_error
    assert "CHẶN GỬI LẶP MUTATION" in p2.content
