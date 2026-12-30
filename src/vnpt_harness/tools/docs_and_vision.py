"""Tier-2 Document & Vision tools (100% deterministic offline parsing + VNPT Vision offload).

Zero local ML/ONNX models whatsoever! Uses:
- pymupdf4llm / PyMuPDF for fast structured PDF extraction & blank/scan page rendering.
- Pure-Python parsers (python-docx, openpyxl, python-pptx, beautifulsoup4, zipfile) for Office/HTML/ZIP.
- Pillow resizing + optional V Flash (128K) / V Pro side-channel reading for long docs or scanned PDFs.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from vnpt_harness.llm.router import ThreeTierRouter
from vnpt_harness.tools.image_utils import encode_image_bytes, encode_image_file
from vnpt_harness.tools.registry import BaseTool
from vnpt_harness.types import ImageAttachment, ToolResult, ToolSpec

logger = logging.getLogger(__name__)


def _resolve_path(cwd: Path, raw_path: str) -> Path:
    p = Path(raw_path)
    return p if p.is_absolute() else (cwd / p)


def _parse_page_selection(pages_str: str | None, total_pages: int) -> list[int]:
    """Parse 1-indexed page spec like '1-3,5' into 0-indexed sorted page indices."""
    if not pages_str:
        return list(range(total_pages))
    selected: set[int] = set()
    for part in pages_str.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            lo = max(1, int(lo_s.strip()))
            hi = min(total_pages, int(hi_s.strip()))
            for p in range(lo, hi + 1):
                selected.add(p - 1)
        else:
            p = int(part)
            if 1 <= p <= total_pages:
                selected.add(p - 1)
    return sorted(selected)


class InspectDocumentTool(BaseTool):
    """Reads PDF/DOCX/XLSX/PPTX/HTML/CSV/ZIP offline, with scan-page Vision & V Flash 128K offload."""

    def __init__(
        self,
        cwd: Path,
        *,
        router: ThreeTierRouter | None = None,
        max_inline_chars: int = 12_000,
        max_image_dim: int = 1280,
        jpeg_quality: int = 80,
    ) -> None:
        self._cwd = cwd
        self._router = router
        self._max_inline_chars = max_inline_chars
        self._max_image_dim = max_image_dim
        self._jpeg_quality = jpeg_quality

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="inspect_document",
            description=(
                "Đọc và chuyển đổi tài liệu PDF, DOCX, XLSX, PPTX, HTML, CSV, ZIP sang Markdown sạch "
                "(hoàn toàn offline, giữ nguyên tiếng Việt và bảng biểu). "
                "Với PDF scan/ảnh ít chữ, tự động render ảnh trang để đọc bằng Vision. "
                "Nếu tài liệu dài, truyền thêm `question` để offload đọc nhanh qua V Flash (128K)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Đường dẫn tới tệp tài liệu."},
                    "pages": {
                        "type": "string",
                        "description": "Tùy chọn cho PDF: danh sách trang 1-indexed, ví dụ '1-3,5'.",
                    },
                    "question": {
                        "type": "string",
                        "description": "Câu hỏi/yêu cầu trích xuất cụ thể (tự dùng V Flash 128K khi tài liệu dài).",
                    },
                    "render_pages_as_images": {
                        "type": "boolean",
                        "description": "Bắt buộc render các trang PDF đã chọn thành ảnh (hữu ích cho biểu đồ/sơ đồ).",
                    },
                },
                "required": ["path"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        path = _resolve_path(self._cwd, str(args.get("path", "")))
        if not path.exists() or not path.is_file():
            return ToolResult(content=f"Không tìm thấy tệp tài liệu: `{path}`", is_error=True)

        question = str(args.get("question") or "").strip()
        pages_str = args.get("pages")
        force_render = bool(args.get("render_pages_as_images", False))
        suffix = path.suffix.lower()

        if suffix == ".pdf":
            text, images, meta = self._extract_pdf(path, pages_str, force_render)
        else:
            text, images, meta = self._extract_generic(path)

        # If content is long and a specific question is provided, offload to V Flash (128K)
        if question and self._router is not None and (len(text) > self._max_inline_chars or images):
            try:
                answer = await self._router.offload_flash(
                    instruction=f"Tài liệu: `{path.name}` ({meta}). Hãy trả lời/trích xuất chính xác theo yêu cầu: {question}",
                    content=text,
                    images=images[:3],
                    use_pro_for_hard_vision=bool(images and force_render),
                )
                return ToolResult(
                    content=f"[Kết quả trích xuất từ `{path.name}` ({meta})]\n{answer}",
                )
            except Exception as exc:
                logger.warning("Offload read failed (%s); returning inline text.", exc)

        if len(text) > self._max_inline_chars:
            half = self._max_inline_chars // 2
            omitted = len(text) - self._max_inline_chars
            text = (
                f"{text[:half]}\n\n"
                f"[... đã cắt bớt {omitted} ký tự; truyền `pages` (cho PDF) hoặc `question` để trích xuất chính xác bằng V Flash 128K ...]\n\n"
                f"{text[-half:]}"
            )

        header = f"Document: {path} ({meta})\n"
        return ToolResult(content=header + text, images=images[:2])

    def _extract_pdf(
        self,
        path: Path,
        pages_str: str | None,
        force_render: bool,
    ) -> tuple[str, list[ImageAttachment], str]:
        import pdfplumber
        import pymupdf

        with pymupdf.open(path) as doc, pdfplumber.open(path) as plumber_doc:
            total_pages = len(doc)
            try:
                selected_idx = _parse_page_selection(pages_str, total_pages)
            except ValueError:
                selected_idx = list(range(total_pages))

            parts: list[str] = []
            images: list[ImageAttachment] = []
            scanned_pages: list[int] = []

            for idx in selected_idx:
                page_num = idx + 1
                page = doc[idx]
                raw_text = (page.get_text("text") or "").strip()

                # Pure Python table extraction via pdfplumber (100% zero ML/ONNX)
                table_blocks: list[str] = []
                try:
                    p_tables = plumber_doc.pages[idx].extract_tables() or []
                    for t_idx, raw_rows in enumerate(p_tables, 1):
                        if raw_rows:
                            rows = [["" if c is None else str(c) for c in r] for r in raw_rows]
                            table_blocks.append(f"### Bảng {t_idx} (Trang {page_num})\n{_rows_to_markdown_table(rows)}")
                except Exception:
                    pass

                md_sections = [s for s in [raw_text, *table_blocks] if s]
                md = "\n\n".join(md_sections).strip()
                parts.append(f"## Trang {page_num}/{total_pages}\n{md or '(Trang không có văn bản — dạng ảnh/scan)'}")

                # Detect scanned/chart pages (very little selectable text) or explicit force_render
                needs_img = force_render or (len(raw_text) < 40)
                if needs_img and len(images) < 3:
                    scanned_pages.append(page_num)
                    pix = page.get_pixmap(dpi=150)
                    img_att = encode_image_bytes(
                        pix.tobytes("png"),
                        label=f"{path.name}_page_{page_num}",
                        max_dim=self._max_image_dim,
                        jpeg_quality=self._jpeg_quality,
                    )
                    images.append(img_att)

        meta = f"PDF {total_pages} trang, đã đọc {len(selected_idx)} trang"
        if scanned_pages:
            meta += f", render ảnh trang {scanned_pages}"
        return "\n\n".join(parts), images, meta

    def _extract_generic(self, path: Path) -> tuple[str, list[ImageAttachment], str]:
        suffix = path.suffix.lower()
        if suffix == ".docx":
            return _extract_docx(path), [], "DOCX pure-python"
        if suffix in {".xlsx", ".xlsm"}:
            return _extract_xlsx(path), [], "XLSX pure-python"
        if suffix == ".pptx":
            return _extract_pptx(path), [], "PPTX pure-python"
        if suffix in {".html", ".htm"}:
            return _extract_html(path), [], "HTML pure-python"
        if suffix == ".zip":
            return _extract_zip(path), [], "ZIP archive listing"
        # Plain text / CSV / TSV / JSON / XML / Markdown / Log
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        return text or "(Tệp không có nội dung văn bản)", [], f"{suffix.upper().lstrip('.') or 'TEXT'} UTF-8"


def _rows_to_markdown_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    col_count = max(len(r) for r in rows)
    padded = [r + [""] * (col_count - len(r)) for r in rows]
    clean = [[c.replace("\n", " ").replace("|", "\\|").strip() for c in r] for r in padded]
    header = "| " + " | ".join(clean[0]) + " |"
    sep = "| " + " | ".join("---" for _ in range(col_count)) + " |"
    body = ["| " + " | ".join(r) + " |" for r in clean[1:]]
    return "\n".join([header, sep, *body])


def _extract_docx(path: Path) -> str:
    from docx import Document

    doc = Document(str(path))
    parts: list[str] = []
    for para in doc.paragraphs:
        txt = para.text.strip()
        if not txt:
            continue
        style = (para.style.name if para.style else "").lower()
        if "heading 1" in style:
            parts.append(f"# {txt}")
        elif "heading 2" in style:
            parts.append(f"## {txt}")
        elif "heading 3" in style:
            parts.append(f"### {txt}")
        else:
            parts.append(txt)

    for idx, table in enumerate(doc.tables, 1):
        rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
        if rows:
            parts.append(f"### Bảng {idx}\n{_rows_to_markdown_table(rows)}")

    return "\n\n".join(parts).strip() or "(DOCX không có văn bản)"


def _extract_xlsx(path: Path, max_preview_rows: int = 80) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    parts: list[str] = []
    try:
        for name in wb.sheetnames:
            ws = wb[name]
            all_rows: list[list[str]] = []
            total_rows = 0
            for row in ws.iter_rows(values_only=True):
                total_rows += 1
                if len(all_rows) < max_preview_rows:
                    vals = ["" if v is None else str(v) for v in row]
                    if any(vals):
                        all_rows.append(vals)
            note = (
                f" *(hiển thị {len(all_rows)}/{total_rows} dòng — hãy dùng `python_exec` với `pandas`/`openpyxl` nếu cần tính toán toàn bộ)*"
                if total_rows > len(all_rows)
                else f" ({total_rows} dòng)"
            )
            table_md = _rows_to_markdown_table(all_rows) if all_rows else "(Sheet trống)"
            parts.append(f"## Sheet: {name}{note}\n{table_md}")
    finally:
        wb.close()
    return "\n\n".join(parts).strip() or "(Workbook trống)"


def _extract_pptx(path: Path) -> str:
    from pptx import Presentation

    prs = Presentation(str(path))
    parts: list[str] = []
    for idx, slide in enumerate(prs.slides, 1):
        slide_lines = [f"## Slide {idx}"]
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                txt = shape.text_frame.text.strip()
                if txt:
                    slide_lines.append(txt)
            if getattr(shape, "has_table", False):
                rows = [[c.text.strip() for c in r.cells] for r in shape.table.rows]
                if rows:
                    slide_lines.append(_rows_to_markdown_table(rows))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                slide_lines.append(f"*Notes:* {notes}")
        parts.append("\n\n".join(slide_lines))
    return "\n\n".join(parts).strip() or "(PPTX trống)"


def _extract_html(path: Path) -> str:
    from bs4 import BeautifulSoup

    raw = path.read_text(encoding="utf-8", errors="replace")
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()

    lines: list[str] = []
    if soup.title and soup.title.string:
        lines.append(f"# {soup.title.string.strip()}")

    for table_idx, tbl in enumerate(soup.find_all("table"), 1):
        rows: list[list[str]] = []
        for tr in tbl.find_all("tr"):
            cells = [td.get_text(" ", strip=True) for td in tr.find_all(["th", "td"])]
            if cells:
                rows.append(cells)
        if rows:
            tbl.replace_with(f"\n\n### Bảng HTML {table_idx}\n{_rows_to_markdown_table(rows)}\n\n")

    body_text = soup.get_text("\n")
    cleaned = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
    lines.extend(cleaned)
    return "\n".join(lines).strip() or "(HTML không có văn bản)"


def _extract_zip(path: Path) -> str:
    import zipfile

    with zipfile.ZipFile(path, "r") as zf:
        infos = zf.infolist()
        lines = [f"ZIP `{path.name}` ({len(infos)} mục):"]
        for info in infos[:150]:
            lines.append(f"- {info.filename} ({info.file_size} bytes)")
        if len(infos) > 150:
            lines.append(f"... (+{len(infos) - 150} mục khác)")
    return "\n".join(lines)


class ViewImageTool(BaseTool):
    """Loads a local image file, resizes it cleanly with Pillow, and attaches it for Vision."""

    def __init__(self, cwd: Path, *, max_image_dim: int = 1280, jpeg_quality: int = 80) -> None:
        self._cwd = cwd
        self._max_image_dim = max_image_dim
        self._jpeg_quality = jpeg_quality

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="view_image",
            description=(
                "Xem và phân tích một tệp hình ảnh cục bộ (PNG/JPG/WebP/BMP). "
                "Ảnh tự động thu nhỏ hợp lý để tiết kiệm token Vision."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Đường dẫn tệp hình ảnh."},
                    "note": {"type": "string", "description": "Ghi chú điều cần quan sát trong ảnh."},
                },
                "required": ["path"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        path = _resolve_path(self._cwd, str(args.get("path", "")))
        if not path.exists() or not path.is_file():
            return ToolResult(content=f"Không tìm thấy tệp ảnh: `{path}`", is_error=True)

        try:
            att = encode_image_file(
                path,
                max_dim=self._max_image_dim,
                jpeg_quality=self._jpeg_quality,
            )
        except Exception as exc:
            return ToolResult(content=f"Không thể đọc ảnh `{path}`: {exc}", is_error=True)

        note = str(args.get("note") or "")
        info = f"Đã tải ảnh `{path.name}` ({att.width}x{att.height}, {att.mime_type})."
        if note:
            info += f" Mục tiêu quan sát: {note}"
        return ToolResult(content=info, images=[att])
