"""Tests for Semantic Stall Detector and 100% pure-Python (zero ONNX/Magika) document parsers."""

from __future__ import annotations

import importlib.util
import zipfile
from pathlib import Path

import pytest
from pptx import Presentation

from vnpt_harness.core.guards import StuckLoopDetector
from vnpt_harness.tools.docs_and_vision import InspectDocumentTool


def test_semantic_stall_readonly_thrashing_and_noop_ui() -> None:
    det = StuckLoopDetector(max_readonly_streak=4)
    for i in range(3):
        s = det.record("read_file", {"path": f"f{i}.txt"}, is_error=False, output_text="abc")
        assert not s.is_stuck
    # 4th consecutive read-only call triggers semantic stall nudge
    s4 = det.record("glob_files", {"pattern": "*.py"}, is_error=False, output_text="a.py")
    assert s4.is_stuck and s4.is_semantic_stall

    # No-op UI observation cycle: 2 consecutive browser_exec calls with identical page state
    det_ui = StuckLoopDetector()
    s_ui1 = det_ui.record("browser_exec", {"code": "await click_id(1)"}, is_error=False, output_text="URL: http://localhost/a\n[1] Submit")
    assert not s_ui1.is_stuck
    s_ui2 = det_ui.record("browser_exec", {"code": "await click_id(2)"}, is_error=False, output_text="URL: http://localhost/a\n[1] Submit")
    assert s_ui2.is_stuck and s_ui2.is_semantic_stall


def test_zero_disallowed_non_ocr_ml_packages() -> None:
    """Guarantee disallowed non-OCR ML/VLM packages (magika, transformers, etc.) are not installed.

    Note: onnxruntime is explicitly allowed as the CPU runtime for BTC-permitted RapidOCR (PP-OCR, FAQ Q24).
    """
    for disallowed in ("magika", "transformers", "vllm", "llama_cpp"):
        assert importlib.util.find_spec(disallowed) is None


@pytest.mark.asyncio
async def test_pure_python_pptx_html_and_zip_parsers(tmp_path: Path) -> None:
    # 1. PPTX with Vietnamese text
    pptx_path = tmp_path / "deck.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[0])
    slide.shapes.title.text = "Chiến lược AI Có Chủ Quyền 2026"
    slide.placeholders[1].text = "Mục tiêu doanh thu: 7.000 triệu VNĐ"
    prs.save(str(pptx_path))

    # 2. HTML with table & script noise
    html_path = tmp_path / "page.html"
    html_path.write_text(
        "<html><head><title>Báo Cáo Nội Bộ</title><script>var secret='ignore';</script></head>"
        "<body><table><tr><th>Khu vực</th><th>Điểm</th></tr><tr><td>Đà Nẵng</td><td>98</td></tr></table></body></html>",
        encoding="utf-8",
    )

    # 3. ZIP archive
    zip_path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("du_lieu/ket_qua.txt", "OK")

    tool = InspectDocumentTool(tmp_path)

    r_pptx = await tool.execute({"path": "deck.pptx"})
    assert not r_pptx.is_error
    assert "Chiến lược AI Có Chủ Quyền 2026" in r_pptx.content
    assert "7.000" in r_pptx.content

    r_html = await tool.execute({"path": "page.html"})
    assert not r_html.is_error
    assert "Đà Nẵng" in r_html.content
    assert "var secret" not in r_html.content

    r_zip = await tool.execute({"path": "bundle.zip"})
    assert not r_zip.is_error
    assert "du_lieu/ket_qua.txt" in r_zip.content
