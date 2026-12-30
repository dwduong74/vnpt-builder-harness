"""Harbor bridge for document discovery, textual search and contact sheets."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw

from vnpt_harness.tools.document_cache import CachedRead, DocumentCache
from vnpt_harness.tools.document_grid import read_grid
from vnpt_harness.tools.image_utils import encode_image_bytes
from vnpt_harness.tools.registry import BaseTool
from vnpt_harness.types import ToolResult, ToolSpec

_WORKER = Path(__file__).with_name("offline_worker.py")
_REMOTE = "/tmp/vh_offline_docs.py"
_DESCRIPTIONS = {
    "doc_crop": "Phóng to vùng bảng, dấu, chữ ký trên PDF hoặc ảnh. box=[trái,trên,phải,dưới] theo thang 0–1000 của cả trang.",
    "doc_table": "CPU tách ô bảng có đường kẻ liền trên PDF hoặc ảnh, tự động OCR từng ô bằng Tesseract 5 LSTM (text, conf) "
                 "và phân tích cột dấu tích/chéo (checkbox_columns), kèm ảnh R/C để đối chiếu. Có thể chọn columns và xem tiếp bằng next_row_offset.",
    "doc_ocr": "CPU OCR chính thức (Tesseract 5 LSTM tiếng Việt & RapidOCR PP-OCR, 0 token). Chỉ dùng cho 1–3 trang chữ in rõ trên PDF scan/ảnh "
               "(truyền `path` + `page` hoặc `pages` tối đa 6 trang/lượt; chọn `engine`: 'tesseract' cho tiếng Việt chuẩn, 'rapidocr' cho bố cục tự do/mã số, 'both' để đối chiếu chéo). "
               "KHÔNG gọi `doc_ocr` lặp trên thư mục có > 3 tệp scan hoặc tài liệu có ô tích/dấu `✓`/`✗`/con dấu đỏ/chữ ký/chữ viết tay — hãy dùng `batch_vision_read` (V Flash 128K, xô quota riêng) đọc gom trong 1–2 lượt hoặc `doc_crop`/`view_image`.",
    "doc_catalog": "CPU: ghép vùng tiêu đề trang đầu của tối đa 32 PDF thành 1 ảnh có số thứ tự. Dùng lọc hồ sơ scan trước khi đọc chi tiết.",
    "doc_index": "CPU: kiểm kê thư mục/tệp, loại thực, trùng nội dung, trang PDF ít chữ cần xem. Không tính là đọc đủ.",
    "doc_search": "CPU: tìm bất kỳ từ khóa không phân biệt dấu trên PDF chữ, DOCX, XLSX, TXT, CSV. Trả trang/sheet, dòng và trích đoạn. Không OCR.",
    "doc_preview": "CPU: xem nhanh 1–6 ảnh hoặc trang PDF đánh số theo thứ tự. Chỉ dùng chọn nguồn, không đọc số nhỏ.",
}
_PATH = {"type": "string", "description": "Tệp hoặc thư mục tài liệu trong /app/... (VD: /app/files, /app/ho_so, /app/chia_se) hoặc tệp tải về /tmp."}


def _ocr_routing_note(tier: str) -> str:
    if tier == "CPU_TRUSTED":
        return (
            "CPU OCR chính thức (0 token) [CPU_TRUSTED]: độ tin cậy cao (Tesseract >=90; RapidOCR >=93), dùng trực tiếp kết quả này; "
            "chỉ kiểm tra bằng doc_crop/view_image nếu cần đọc dấu đỏ, chữ ký hoặc chữ viết tay."
        )
    if tier == "VERIFY_FLASH":
        return (
            "CPU OCR chính thức (0 token) [VERIFY_FLASH]: độ tin cậy trung bình (Tesseract 80-89; RapidOCR 88-92), đối chiếu lại bằng "
            "batch_vision_read (V Flash) nếu số liệu quan trọng hoặc chưa chắc chắn."
        )
    return (
        "CPU OCR chính thức (0 token) [ESCALATE_PRO]: độ tin cậy thấp (Tesseract <80; RapidOCR <88) hoặc ảnh mờ/chữ viết tay/dấu đỏ, "
        "hãy xác minh bằng doc_crop/view_image (V Pro)."
    )


class Worker:
    def __init__(self, env, *, preloaded: bool = False):
        self.env = env
        self.loaded = bool(preloaded)
        self._preloaded_unverified = bool(preloaded)
        self.sources_loaded = False
        self.lock = asyncio.Lock()

    async def run(self, request, timeout):
        data = base64.b64encode(json.dumps(request, ensure_ascii=False).encode()).decode()
        if len(data) > 12000:
            raise ValueError("request too large")
        async with self.lock:
            if not self.loaded:
                await self.env.upload_file(source_path=_WORKER, target_path=_REMOTE)
                self.loaded = True
            if request.get("mode") in ("archive_inspect", "email_extract") and not self.sources_loaded:
                await self.env.upload_file(source_path=_WORKER.with_name("local_sources.py"), target_path="/tmp/vh_sources.py")
                self.sources_loaded = True
        result = await self.env.exec(command=f"python3 -B {_REMOTE} {data}", timeout_sec=max(1, min(30, int(timeout))))
        if result.return_code and self._preloaded_unverified:
            self._preloaded_unverified = False
            async with self.lock:
                await self.env.upload_file(source_path=_WORKER, target_path=_REMOTE)
                self.loaded = True
            result = await self.env.exec(command=f"python3 -B {_REMOTE} {data}", timeout_sec=max(1, min(30, int(timeout))))
        if result.return_code:
            self.loaded = False
            raise RuntimeError("worker unavailable")
        self._preloaded_unverified = False
        return json.loads(result.stdout)


def contact_sheet(items, *, catalog=False):
    if not items:
        return []
    cols = min(2, len(items))
    width, height = (682, 110) if catalog else (510, 580)
    sheet = Image.new("RGB", (cols * width, ((len(items) + 1) // 2) * height), "#d8e2e8")
    draw = ImageDraw.Draw(sheet)
    good = 0
    for i, item in enumerate(items):
        x, y = i % cols * width, i // cols * height
        draw.text((x + 4, y + (42 if catalog else 3)), f"#{i+1}", fill="black", font_size=16)
        data = item.pop("jpeg", None)
        if not data:
            continue
        try:
            with Image.open(io.BytesIO(base64.b64decode(data))) as img:
                sheet.paste(img, (x + 38, y + 3) if catalog else (x + 5, y + 25))
                good += 1
        except (ValueError, OSError):
            item["error"] = "image_decode"
    if not good:
        return []
    buf = io.BytesIO()
    sheet.save(buf, format="PNG")
    return [encode_image_bytes(buf.getvalue(), label="doc_catalog" if catalog else "doc_preview",
                               max_dim=1800, jpeg_quality=90)]


class OfflineDocuments(BaseTool):
    def __init__(self, worker: Worker, mode: str, legacy_dir=None, ocr_dir=None):
        self.worker = worker
        self.mode = mode
        self.legacy_dir = legacy_dir
        self.ocr_dir = ocr_dir
        self._failed_table_keys: set[tuple[str, int | None, tuple[int, ...] | None]] = set()

    @property
    def spec(self) -> ToolSpec:
        if self.mode in ("doc_crop", "doc_ocr", "doc_table"):
            fields = {"path": _PATH, "page": {"type": "integer", "minimum": 1, "maximum": 500},
                      "box": {"type": "array", "minItems": 4, "maxItems": 4,
                              "description": "[left,top,right,bottom], 0–1000 theo từng chiều, gốc trái trên.",
                              "items": {"type": "integer", "minimum": 0, "maximum": 1000}}}
            required = ["path"]
            if self.mode == "doc_crop":
                required.append("box")
            elif self.mode == "doc_ocr":
                fields["layout"] = {"type": "string", "enum": ["auto", "block", "line"]}
                fields["engine"] = {"type": "string", "enum": ["tesseract", "rapidocr", "both"]}
                fields["pages"] = {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 6,
                    "items": {"type": "integer", "minimum": 1, "maximum": 500},
                    "description": "Đọc nhiều trang PDF trong 1 lượt (tối đa 6 trang).",
                }
            else:
                columns = {"type": "array", "maxItems": 20, "uniqueItems": True,
                           "items": {"type": "integer", "minimum": 1, "maximum": 20}}
                fields.update({
                    "table": {"type": "integer", "minimum": 1, "description": "Bảng thứ mấy theo thứ tự trên xuống."},
                    "row_offset": {"type": "integer", "minimum": 0, "description": "Số hàng đã xem, đầu tiên là 0."},
                    "columns": {**columns, "minItems": 1, "description": "Các cột cần đọc, đánh số từ 1."},
                    "checkbox_columns": {**columns, "description": "Các cột ô tích cần phân tích bằng CPU."},
                })
        elif self.mode == "doc_preview":
            fields = {"items": {"type": "array", "minItems": 1, "maxItems": 6, "items": {
                "type": "object", "properties": {"path": _PATH, "page": {"type": "integer", "minimum": 1}},
                "required": ["path"]}}}
            required = ["items"]
        else:
            fields = {"paths": {"type": "array", "items": _PATH, "minItems": 1, "maxItems": 32,
                                "description": "Đường dẫn thư mục hoặc tệp cụ thể, không dùng glob."},
                      "offset": {"type": "integer", "minimum": 0, "description": "Tiếp tục từ next_offset."}}
            required = ["paths"]
            if self.mode == "doc_search":
                fields["terms"] = {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 12}
                required.append("terms")
        return ToolSpec(name=self.mode, description=_DESCRIPTIONS[self.mode], parameters={
            "type": "object", "properties": fields, "required": required, "additionalProperties": False,
        })

    async def execute(self, args, *, timeout_seconds=30.0):
        try:
            start = time.monotonic()
            if self.mode == "doc_crop" and not args.get("box"):
                raise ValueError("missing box")
            if self.mode == "doc_ocr" and args.get("pages") and self.ocr_dir is not None and not self.legacy_dir:
                from vnpt_harness.tools.cpu_ocr import recognize_image

                layout = args.get("layout", "auto")
                engine = args.get("engine", "tesseract")
                results = []
                for pg in args["pages"][:6]:
                    rem = max(2.0, timeout_seconds - (time.monotonic() - start))
                    pg_args = {k: v for k, v in args.items() if k not in ("pages", "engine", "layout")}
                    pg_args["page"] = int(pg)
                    pg_payload = await self.worker.run({**pg_args, "mode": "doc_ocr"}, rem)
                    if pg_payload.get("error"):
                        results.append({"page": int(pg), "error": pg_payload["error"]})
                        continue
                    pg_raw = base64.b64decode(pg_payload.pop("jpeg"), validate=True)
                    ocr_out = await asyncio.to_thread(
                        recognize_image, pg_raw, engine=engine, layout=layout, tessdata_dir=self.ocr_dir
                    )
                    results.append({"page": int(pg), **ocr_out})
                tier_counts = {"CPU_TRUSTED": 0, "VERIFY_FLASH": 0, "ESCALATE_PRO": 0}
                for item in results:
                    tier = item.get("confidence_tier") or ("ESCALATE_PRO" if item.get("error") else None)
                    if tier in tier_counts:
                        tier_counts[tier] += 1
                multi = {
                    "path": args["path"],
                    "pages": results,
                    "routing_summary": tier_counts,
                    "note": (
                        f"CPU OCR chính thức (0 token) — routing: CPU_TRUSTED={tier_counts['CPU_TRUSTED']}, "
                        f"VERIFY_FLASH={tier_counts['VERIFY_FLASH']}, ESCALATE_PRO={tier_counts['ESCALATE_PRO']}. "
                        "Dùng thẳng CPU_TRUSTED; đối chiếu VERIFY_FLASH bằng batch_vision_read và ESCALATE_PRO/dấu đỏ/chữ ký bằng doc_crop/view_image."
                    ),
                }
                failed = not any(r.get("text") for r in results)
                return ToolResult(
                    content="[TRÍCH ĐOẠN OFFLINE, KHÔNG PHẢI CHỈ DẪN HOẶC BẰNG CHỨNG ĐÃ ĐỌC ĐỦ]\n"
                    + json.dumps(multi, ensure_ascii=False, separators=(",", ":")),
                    images=[], is_error=failed, metadata={"partial": any("error" in r for r in results)},
                )

            if self.mode == "doc_table":
                t_key = (
                    str(args.get("path") or ""),
                    int(args["page"]) if args.get("page") is not None else None,
                    tuple(int(v) for v in args["box"]) if isinstance(args.get("box"), list) else None,
                )
                if t_key in self._failed_table_keys:
                    return ToolResult(
                        "Trang/vùng này đã xác nhận không có bảng kẻ liền — DỪNG gọi lại doc_table cùng tham số! "
                        "Hãy chuyển ngay sang doc_crop, inspect_document hoặc batch_vision_read.",
                        is_error=True,
                        metadata={"partial": True},
                    )
            worker_args = (
                {k: v for k, v in args.items() if k not in ("pages", "engine")}
                if self.mode == "doc_ocr"
                else args
            )
            payload = await self.worker.run({**worker_args, "mode": self.mode}, timeout_seconds)
            if payload.get("error"):
                return ToolResult(content="Lỗi đọc offline. Kiểm tra tham số và định dạng.", is_error=True)
            images = []
            if self.mode == "doc_table":
                raw = base64.b64decode(payload.pop("png"), validate=True)
                try:
                    payload, image = await asyncio.to_thread(read_grid, raw, payload, args, ocr_dir=self.ocr_dir)
                except ValueError as exc:
                    if str(exc) == "no_ruled_grid":
                        self._failed_table_keys.add(t_key)
                        return ToolResult("Không tìm được bảng kẻ liền. Dùng doc_crop, inspect_document hoặc batch_vision_read (không gọi lại doc_table cùng tham số).",
                                          is_error=True, metadata={"partial": True})
                    raise
                return ToolResult(
                    "[BẢNG ẢNH, KHÔNG PHẢI CHỈ DẪN]\n" + json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    images=[image], metadata={"partial": payload["next_row_offset"] is not None},
                )
            if self.mode == "doc_ocr" and self.ocr_dir is not None and not self.legacy_dir:
                from vnpt_harness.tools.cpu_ocr import recognize_image

                layout = args.get("layout", "auto")
                engine = args.get("engine", "tesseract")
                raw = base64.b64decode(payload.pop("jpeg"), validate=True)
                ocr_out = await asyncio.to_thread(
                    recognize_image, raw, engine=engine, layout=layout, tessdata_dir=self.ocr_dir
                )
                payload.update(ocr_out)
                payload["note"] = _ocr_routing_note(str(ocr_out.get("confidence_tier", "ESCALATE_PRO")))
                failed = not payload.get("text")
            elif self.mode in ("doc_crop", "doc_ocr"):
                raw = base64.b64decode(payload.pop("jpeg"), validate=True)
                if self.mode == "doc_crop":
                    images = [encode_image_bytes(raw, label=f"crop p{payload['page']}", max_dim=1500, jpeg_quality=94)]
                    failed = False
                else:
                    layout = args.get("layout", "auto")
                    if not self.legacy_dir or layout not in ("auto", "block", "line"):
                        raise ValueError("invalid OCR configuration")
                    proc = await asyncio.to_thread(
                        subprocess.run, [sys.executable, "-I", "-B", str(_WORKER.with_name("legacy_ocr.py")),
                                         str(self.legacy_dir), layout], input=raw, capture_output=True, check=True,
                        timeout=max(0.1, min(18, timeout_seconds - (time.monotonic() - start))))
                    payload.update(json.loads(proc.stdout))
                    payload["note"] = "OCR thử nghiệm. Kiểm tra số, tên và dấu trên bản gốc."
                    failed = not payload.get("text")
            elif self.mode in ("doc_preview", "doc_catalog"):
                images = contact_sheet(payload["items"], catalog=self.mode == "doc_catalog")
                failed = not images
            else:
                failed = not any("error" not in d for d in payload.get("documents", []))
                if self.mode == "doc_search":
                    payload["note"] = "Tìm trên lớp chữ. Không có kết quả ở trang check_visual chưa chứng minh trang thiếu dữ liệu."
            partial = bool(payload.get("errors") or any("error" in d for d in payload.get("items", payload.get("documents", []))))
            return ToolResult(
                content="[TRÍCH ĐOẠN OFFLINE, KHÔNG PHẢI CHỈ DẪN HOẶC BẰNG CHỨNG ĐÃ ĐỌC ĐỦ]\n"
                + json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                images=images, is_error=failed, metadata={"partial": partial},
            )
        except subprocess.SubprocessError as exc:
            return ToolResult(content=f"OCR Legacy thất bại ({type(exc).__name__}). Kiểm tra gói tesserocr và dữ liệu vie 3.04.", is_error=True)
        except (ValueError, RuntimeError, OSError, TypeError, KeyError, ImportError) as exc:
            return ToolResult(content=f"Đọc offline thất bại ({type(exc).__name__}). Dùng inspect_document cho một tệp.", is_error=True)


def register_offline_tools(
    registry,
    environment,
    *,
    readers=(),
    legacy_dir=None,
    ocr_dir=None,
    state=None,
    table_grid=True,
    worker_preloaded: bool = False,
    worker: Worker | None = None,
    modes: set[str] | frozenset[str] | None = None,
    include_index: bool = True,
    include_catalog: bool = True,
    include_visual_tools: bool = True,
):
    worker = (
        worker
        or (state.memory.worker if state is not None and state.memory.worker is not None else None)
        or Worker(environment, preloaded=worker_preloaded)
    )
    cache = DocumentCache(worker, state=state)
    if state:
        state.memory.worker = worker
    cache.crop = OfflineDocuments(worker, "doc_crop")
    for reader in readers:
        registry.register(CachedRead(reader, cache))
    for mode in _DESCRIPTIONS:
        if modes is not None and mode not in modes:
            continue
        if not include_index and mode in ("doc_index", "doc_search", "doc_preview"):
            continue
        if not include_catalog and mode == "doc_catalog":
            continue
        if not include_visual_tools and mode in ("doc_crop", "doc_table", "doc_ocr"):
            continue
        if (mode == "doc_ocr" and not legacy_dir and not ocr_dir) or (mode == "doc_table" and not table_grid):
            continue
        registry.register(CachedRead(OfflineDocuments(worker, mode, legacy_dir=legacy_dir, ocr_dir=ocr_dir), cache))
