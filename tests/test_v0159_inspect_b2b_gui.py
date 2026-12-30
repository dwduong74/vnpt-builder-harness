"""Regression tests for vnpt-builder-harness v0.15.9:
1. RemoteInspectDocumentTool generates valid Python with ZERO NUL bytes and compiles/executes cleanly.
2. cpu_ocr catches ONNXRuntimeError / RapidOCR exceptions gracefully across engine modes.
3. _register_dynamic_document_tools omits doc_ocr and doc_catalog when b2b_config is active.
4. _build_harbor_system_prompt places B2B workflow before document/web sections & refines GUI zoom_region guidance.
"""

from __future__ import annotations

import base64
import importlib
import io
import re
import subprocess
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, ImageDraw

from vnpt_harness.core.task_state import TaskState
from vnpt_harness.tools import cpu_ocr
from vnpt_harness.tools.cpu_ocr import default_tessdata_dir, recognize_image
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.tools.remote_tools import RemoteInspectDocumentTool


def _load_harbor_agent_module(monkeypatch: pytest.MonkeyPatch):
    """Import vnpt_harness.harbor_agent cleanly even when optional `harbor` isn't installed."""
    try:
        return importlib.import_module("vnpt_harness.harbor_agent")
    except ModuleNotFoundError as exc:
        if exc.name and not exc.name.startswith("harbor"):
            raise

    harbor_pkg = types.ModuleType("harbor")
    agents_pkg = types.ModuleType("harbor.agents")
    agents_base = types.ModuleType("harbor.agents.base")
    t2_pkg = types.ModuleType("harbor.agents.terminus_2")
    t2_mod = types.ModuleType("harbor.agents.terminus_2.terminus_2")
    env_pkg = types.ModuleType("harbor.environments")
    env_base = types.ModuleType("harbor.environments.base")
    models_pkg = types.ModuleType("harbor.models")
    models_agent = types.ModuleType("harbor.models.agent")
    models_ctx = types.ModuleType("harbor.models.agent.context")

    class _AgentCapabilities:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class _BaseAgent:
        def __init__(self, *args, **kwargs):
            pass

    class _Terminus2:
        MODEL_CONNECTION = object()

    class _BaseEnvironment:
        pass

    class _AgentContext:
        pass

    agents_base.AgentCapabilities = _AgentCapabilities
    agents_base.BaseAgent = _BaseAgent
    t2_mod.Terminus2 = _Terminus2
    env_base.BaseEnvironment = _BaseEnvironment
    models_ctx.AgentContext = _AgentContext

    for name, mod in (
        ("harbor", harbor_pkg),
        ("harbor.agents", agents_pkg),
        ("harbor.agents.base", agents_base),
        ("harbor.agents.terminus_2", t2_pkg),
        ("harbor.agents.terminus_2.terminus_2", t2_mod),
        ("harbor.environments", env_pkg),
        ("harbor.environments.base", env_base),
        ("harbor.models", models_pkg),
        ("harbor.models.agent", models_agent),
        ("harbor.models.agent.context", models_ctx),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "vnpt_harness.harbor_agent", raising=False)
    return importlib.import_module("vnpt_harness.harbor_agent")


def _extract_b64_python(command: str) -> str:
    match = re.search(r"b64decode\('([^']+)'\)", command)
    assert match is not None, f"Expected base64 python runner in command: {command[:200]}"
    return base64.b64decode(match.group(1)).decode("utf-8")


def _make_sample_png(text: str = "HOA DON 2026") -> bytes:
    img = Image.new("RGB", (420, 120), "white")
    draw = ImageDraw.Draw(img)
    draw.text((20, 35), text, fill="black", font_size=32)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. RemoteInspectDocumentTool zero null-byte & compile() + execution check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inspect_document_generated_script_has_zero_null_bytes_and_executes_cleanly(
    tmp_path: Path,
) -> None:
    captured_scripts: list[str] = []

    class _LocalExecEnv:
        async def exec(self, *, command: str, timeout_sec: int = 45) -> Any:
            script = _extract_b64_python(command)
            captured_scripts.append(script)
            assert "\x00" not in script, "Generated inspect_document script MUST NOT contain literal NUL bytes!"
            assert "\x0c" not in script, "Generated inspect_document script MUST NOT contain literal form-feed bytes!"
            compile(script, "<inspect_doc>", "exec")
            proc = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            return SimpleNamespace(return_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    # Normal UTF-8 text file executes end-to-end with zero SyntaxError
    txt_file = tmp_path / "quy_che.txt"
    txt_file.write_text("Điều 1: Quy chế bán hàng B2B năm 2026.\n", encoding="utf-8")

    tool = RemoteInspectDocumentTool(_LocalExecEnv())
    res_txt = await tool.execute({"path": str(txt_file)})
    assert res_txt.is_error is False
    assert "Quy chế bán hàng B2B" in res_txt.content

    # Binary file with PNG signature / NUL bytes triggers clean BINARY_FILE rejection (not SyntaxError!)
    bin_file = tmp_path / "fake_image.bin"
    bin_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00")
    res_bin = await tool.execute({"path": str(bin_file)})
    assert res_bin.is_error is True
    assert "SyntaxError" not in res_bin.content
    assert "nhị phân" in res_bin.content

    assert len(captured_scripts) == 2


# ---------------------------------------------------------------------------
# 2. cpu_ocr ONNXRuntimeError resilience & clean fallback
# ---------------------------------------------------------------------------


def test_cpu_ocr_catches_onnx_runtime_error_and_falls_back_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = _make_sample_png("MA DON HANG DH-101")
    tdir = default_tessdata_dir()

    class _FakeONNXEngine:
        def __call__(self, _bgr: Any) -> Any:
            raise RuntimeError("ONNXRuntimeError: [ONNXRuntimeError] : 1 : FAIL : Non-zero status code")

    monkeypatch.setattr(cpu_ocr, "_get_rapidocr", lambda: _FakeONNXEngine())

    # Case A: engine='rapidocr' falls back to Tesseract cleanly and records rapidocr_error
    res_rapid = recognize_image(raw, engine="rapidocr", tessdata_dir=tdir)
    assert isinstance(res_rapid, dict)
    assert "rapidocr_error" in res_rapid or "error" in res_rapid
    assert res_rapid["confidence_tier"] in ("CPU_TRUSTED", "VERIFY_FLASH", "ESCALATE_PRO")
    if tdir is not None:
        assert res_rapid.get("fallback_from") == "rapidocr"
        assert "ONNXRuntimeError" in res_rapid.get("rapidocr_error", "")

    # Case B: engine='both' catches RapidOCR ONNXRuntimeError and returns Tesseract result + rapidocr_error
    res_both = recognize_image(raw, engine="both", tessdata_dir=tdir)
    assert isinstance(res_both, dict)
    assert res_both["confidence_tier"] in ("CPU_TRUSTED", "VERIFY_FLASH", "ESCALATE_PRO")
    assert "ONNXRuntimeError" in res_both.get("rapidocr_error", "")

    # Case C: engine='auto' succeeds via Tesseract without crashing
    res_auto = recognize_image(raw, engine="auto", tessdata_dir=tdir)
    assert isinstance(res_auto, dict)
    assert res_auto["confidence_tier"] in ("CPU_TRUSTED", "VERIFY_FLASH", "ESCALATE_PRO")

    # Case D: Both engines fail (e.g. non-RuntimeError ONNX exception + Tesseract error) -> structured error dict
    class _RawONNXError(Exception):
        pass

    def _fail_rapid_init() -> Any:
        raise _RawONNXError("ONNXRuntimeError during session init")

    def _fail_tess(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("tesseract unavailable")

    monkeypatch.setattr(cpu_ocr, "_get_rapidocr", _fail_rapid_init)
    monkeypatch.setattr(cpu_ocr, "recognize_tesseract", _fail_tess)

    for eng in ("auto", "rapidocr", "both"):
        err_res = recognize_image(raw, engine=eng, tessdata_dir=tdir)
        assert err_res["text"] == ""
        assert err_res["confidence"] == 0.0
        assert err_res["confidence_tier"] == "ESCALATE_PRO"
        assert "ONNXRuntimeError" in err_res.get("error", "")


# ---------------------------------------------------------------------------
# 3. _register_dynamic_document_tools omits doc_ocr & doc_catalog on B2B
# ---------------------------------------------------------------------------


def test_register_dynamic_document_tools_b2b_omits_doc_ocr_and_doc_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    tdir = default_tessdata_dir()
    assert tdir is not None

    state = TaskState(deadline=time.monotonic() + 300)
    try:
        registry = ToolRegistry()
        meta = ha._RemoteProbeMeta(
            probe_ok=True,
            has_session=True,
            biz_hosts=["mail.local", "shop.local"],
            pdf_count=8,
            image_file_count=2,
        )
        ha._register_dynamic_document_tools(
            registry,
            SimpleNamespace(),
            router=SimpleNamespace(),
            state=state,
            probe_meta=meta,
            has_web=True,
            is_gui_task=False,
            ocr_dir=tdir,
            b2b_config={"day": "2026-12-20", "entry": "/orders", "workbook": "/app/files/so_giao.xlsx"},
            mail_attachments=10,
        )
        names = {s.name for s in registry.list_specs()}
        assert "doc_ocr" not in names
        assert "doc_catalog" not in names
        assert {"batch_vision_read", "doc_table", "doc_crop", "inspect_document"} <= names
    finally:
        state.memory.db.close()


# ---------------------------------------------------------------------------
# 4. System prompt B2B priority placement & GUI zoom_region anti-loop guidance
# ---------------------------------------------------------------------------


def test_system_prompt_b2b_priority_placement_and_gui_zoom_guidance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _load_harbor_agent_module(monkeypatch)

    # B2B prompt places QUY TRÌNH ƯU TIÊN SỐ 1 BEFORE Tài liệu & Đọc ảnh and Web App nội bộ
    b2b_meta = ha._RemoteProbeMeta(
        probe_ok=True,
        has_session=True,
        biz_hosts=["mail.local", "shop.local"],
        pdf_count=2,
    )
    b2b_tools = {
        "update_task_plan",
        "verify_artifact",
        "python_exec",
        "bash",
        "read_file",
        "write_file",
        "biz_http",
        "b2b_orders",
        "inspect_document",
        "batch_vision_read",
        "doc_table",
        "doc_crop",
    }
    _, b2b_prompt = ha._build_harbor_system_prompt(
        "Xử lý đơn hàng B2B hôm nay và xuất /app/output/answer.json",
        b2b_meta,
        b2b_tools,
        has_web=True,
        b2b_work=object(),
    )
    idx_discipline = b2b_prompt.index("## Kỷ luật thực thi & Kiểm toán trước khi ghi")
    idx_b2b = b2b_prompt.index("## QUY TRÌNH ƯU TIÊN SỐ 1: ĐƠN HÀNG B2B (b2b_orders)")
    idx_docs = b2b_prompt.index("## Tài liệu & Đọc ảnh")
    idx_web = b2b_prompt.index("## Web App nội bộ")
    assert idx_discipline < idx_b2b < idx_docs < idx_web
    assert "b2b_orders(action='sources')" in b2b_prompt
    assert b2b_prompt.count("b2b_orders(action='sources')") == 1

    # Also verify run() source prepends the pinned Turn-1 B2B directive to state.inventory
    ha_src = Path(ha.__file__).read_text(encoding="utf-8")
    assert "[B2B CHUYÊN DỤNG ĐÃ SẴN SÀNG] BẮT BUỘC gọi b2b_orders(action='sources') NGAY Ở LƯỢT 1" in ha_src

    # GUI http_8000 prompt warns against repeated zoom_region loops and guides sharp 1280x720 full screenshots
    gui_meta = ha._RemoteProbeMeta(
        probe_ok=True,
        gui_mode="http_8000",
        gui_display=":99",
    )
    gui_tools = {
        "update_task_plan",
        "verify_artifact",
        "python_exec",
        "bash",
        "read_file",
        "write_file",
        "desktop_gui",
    }
    _, gui_prompt = ha._build_harbor_system_prompt(
        "Mở ứng dụng quản lý đơn hàng và quy chế trên desktop, duyệt hoặc từ chối từng đơn.",
        gui_meta,
        gui_tools,
        has_web=False,
    )
    assert "KHÔNG lặp `zoom_region`" in gui_prompt
    assert "screenshot(observation='full')" in gui_prompt
    assert "Page_Down" in gui_prompt
    assert "tab nghiệp vụ" in gui_prompt
    assert "scroll(dy=3)" in gui_prompt


def test_batch_vision_coverage_header_never_truncated_mid_json() -> None:
    import json

    from vnpt_harness.tools.remote_tools import _truncate_output

    cov_report = {
        "total_items_rendered": 60,
        "items_read": 60,
        "items_read_paths": [
            f"/tmp/vh-mail-abcdef12/0123456789abcdef01234567/tl_gia_101_{i:02d}.pdf#page1"
            for i in range(60)
        ],
    }
    header = "[V Flash 128K Batch Vision] Coverage: 60/60\n[COVERAGE REPORT]\n" + json.dumps(
        cov_report, ensure_ascii=False
    )
    assert len(header) > 4500
    body = "X" * 12_000
    body_budget = max(2_000, 14_000 - len(header))
    content = f"{header}\n\n{_truncate_output(body, body_budget)}"
    cov_idx = content.index("[COVERAGE REPORT]\n") + len("[COVERAGE REPORT]\n")
    json_line = content[cov_idx:].splitlines()[0]
    parsed = json.loads(json_line)
    assert parsed["items_read"] == 60
    assert len(parsed["items_read_paths"]) == 60
