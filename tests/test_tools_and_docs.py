"""Tests for Shell/File tools, Vietnamese PDF/DOCX/XLSX offline extraction, and MCP image bridge."""

from __future__ import annotations

import base64
import io
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pymupdf
import pytest
from docx import Document
from PIL import Image

from vnpt_harness.tools.docs_and_vision import InspectDocumentTool, ViewImageTool
from vnpt_harness.tools.mcp_bridge import extract_mcp_result
from vnpt_harness.tools.shell_and_files import (
    BashTool,
    EditFileTool,
    GlobFilesTool,
    GrepFilesTool,
    ReadFileTool,
    WriteFileTool,
)


@pytest.mark.asyncio
async def test_file_tools_vietnamese_utf8(tmp_path: Path) -> None:
    writer = WriteFileTool(tmp_path)
    reader = ReadFileTool(tmp_path)
    editor = EditFileTool(tmp_path)
    globber = GlobFilesTool(tmp_path)
    grepper = GrepFilesTool(tmp_path)

    r_w = await writer.execute({"path": "output/báo_cáo.txt", "content": "Dòng 1: Hà Nội\nDòng 2: Đà Nẵng\n"})
    assert not r_w.is_error

    r_r = await reader.execute({"path": "output/báo_cáo.txt"})
    assert "Hà Nội" in r_r.content and "Đà Nẵng" in r_r.content

    r_e = await editor.execute({"path": "output/báo_cáo.txt", "old_text": "Đà Nẵng", "new_text": "TP. Hồ Chí Minh"})
    assert not r_e.is_error

    r_g = await grepper.execute({"pattern": "Hồ Chí Minh"})
    assert "Hồ Chí Minh" in r_g.content

    r_gl = await globber.execute({"pattern": "**/*.txt"})
    assert "báo_cáo.txt" in r_gl.content


@pytest.mark.asyncio
async def test_bash_truncation_and_spill_file(tmp_path: Path) -> None:
    spill = tmp_path / "spill"
    bash = BashTool(tmp_path, spill, default_timeout_sec=10.0, max_output_chars=400)
    res = await bash.execute({"command": 'python -c "print(\'A\'*1000)"'})
    assert not res.is_error
    assert "đã cắt bớt" in res.content
    assert (spill / "bash_001.txt").exists()


@pytest.mark.asyncio
async def test_inspect_document_vietnamese_pdf_docx_xlsx(tmp_path: Path) -> None:
    # 1. Generate a 2-page PDF: Page 1 has selectable text, Page 2 is a pure scanned/image page
    pdf_path = tmp_path / "sample.pdf"
    doc = pymupdf.open()
    p1 = doc.new_page()
    p1.insert_text((72, 72), "VNPT AI Hackathon 2026 - Track 2 The Builder\nRevenue: 6400000 VND")
    p2 = doc.new_page()
    img = Image.new("RGB", (300, 120), color=(30, 120, 200))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    p2.insert_image(pymupdf.Rect(50, 50, 350, 170), stream=buf.getvalue())
    doc.save(pdf_path)
    doc.close()

    # 2. Generate Vietnamese DOCX
    docx_path = tmp_path / "van_ban.docx"
    d = Document()
    d.add_heading("Báo cáo Quý 4", level=1)
    d.add_paragraph("Tổng doanh thu khu vực Hà Nội đạt 3.000.000 VNĐ.")
    d.save(docx_path)

    # 3. Generate Vietnamese XLSX
    xlsx_path = tmp_path / "bang_so_lieu.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "DoanhThu"
    ws.append(["Khu vực", "Doanh thu"])
    ws.append(["Hà Nội", 3000000])
    ws.append(["Đà Nẵng", 900000])
    wb.save(xlsx_path)

    tool = InspectDocumentTool(tmp_path)

    r_pdf = await tool.execute({"path": "sample.pdf"})
    assert not r_pdf.is_error
    assert "VNPT AI Hackathon 2026" in r_pdf.content
    # Page 2 had no selectable text -> automatically rendered as Vision ImageAttachment!
    assert len(r_pdf.images) == 1
    assert r_pdf.images[0].mime_type == "image/jpeg"

    r_docx = await tool.execute({"path": "van_ban.docx"})
    assert not r_docx.is_error
    assert "Hà Nội" in r_docx.content

    r_xlsx = await tool.execute({"path": "bang_so_lieu.xlsx"})
    assert not r_xlsx.is_error
    assert "3000000" in r_xlsx.content

    # 4. ViewImageTool resizes oversized image cleanly
    big_img = tmp_path / "big.png"
    Image.new("RGB", (2560, 1440), color=(10, 200, 50)).save(big_img)
    view = ViewImageTool(tmp_path, max_image_dim=1280)
    r_img = await view.execute({"path": "big.png"})
    assert not r_img.is_error
    assert len(r_img.images) == 1
    assert max(r_img.images[0].width, r_img.images[0].height) == 1280


def test_mcp_bridge_extracts_image_instead_of_dumping_raw_base64() -> None:
    raw = io.BytesIO()
    Image.new("RGB", (1920, 1080), color=(100, 150, 200)).save(raw, format="PNG")
    b64 = base64.b64encode(raw.getvalue()).decode("ascii")

    fake_mcp_res = SimpleNamespace(
        isError=False,
        content=[
            SimpleNamespace(type="image", data=b64, mimeType="image/png"),
            SimpleNamespace(type="text", text='{"ok": true, "snapshot_id": "s1"}'),
        ],
    )
    tr = extract_mcp_result(fake_mcp_res, server_name="desktop", max_image_dim=1280)
    assert not tr.is_error
    assert len(tr.images) == 1
    assert tr.images[0].width == 1280
    assert "snapshot_id" in tr.content
    # Crucially, raw PNG base64 string must NOT be dumped into text content!
    assert b64[:40] not in tr.content
