"""Deterministic Artifact & Schema Validator Tool (inspired by harness-antigravity schema-validation-loop).

Zero-token structural inspection of output files (.json, .csv, .tsv, .xlsx, .txt, .md, .png, .jpg)
to catch empty files, invalid JSON, NaN/Infinity leaks, column mismatches, missing keys, and UTF-8
mojibake BEFORE the agent tries to finish.
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vnpt_harness.tools.registry import BaseTool
from vnpt_harness.types import ToolResult, ToolSpec

# Common UTF-8 -> Latin-1/CP1252 mojibake sequences seen when Vietnamese text is mishandled
_MOJIBAKE_PATTERNS = ("Ã¡", "Ã ", "áº", "á»", "Æ°", "Ä‘", "Ã´", "Ãª")


@dataclass(slots=True)
class ArtifactAuditResult:
    path: str
    exists: bool
    size_bytes: int = 0
    valid: bool = False
    issues: list[str] = field(default_factory=list)
    summary: str = ""
    preview: str = ""


def _check_json_nan(obj: Any, prefix: str = "$") -> list[str]:
    bad: list[str] = []
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        bad.append(f"Giá trị NaN/Infinity không hợp lệ tại `{prefix}`")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            bad.extend(_check_json_nan(v, f"{prefix}.{k}"))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj[:200]):
            bad.extend(_check_json_nan(item, f"{prefix}[{idx}]"))
    return bad


def _detect_mojibake(text: str) -> str | None:
    hits = [pat for pat in _MOJIBAKE_PATTERNS if pat in text]
    if len(hits) >= 2:
        return f"Phát hiện dấu hiệu lỗi mã hóa dấu tiếng Việt (mojibake: {hits[:3]})"
    return None


def audit_artifact_file(
    path: Path,
    *,
    expected_keys: list[str] | None = None,
    expected_columns: list[str] | None = None,
    sample_rows: int = 5,
) -> ArtifactAuditResult:
    """Run deterministic structural, schema, and UTF-8 checks on a single output file."""
    if not path.exists():
        return ArtifactAuditResult(
            path=str(path),
            exists=False,
            valid=False,
            issues=[f"Tệp không tồn tại: `{path}`"],
        )
    if not path.is_file():
        return ArtifactAuditResult(
            path=str(path),
            exists=True,
            valid=False,
            issues=[f"`{path}` là thư mục, không phải tệp."],
        )

    size = path.stat().st_size
    if size == 0:
        return ArtifactAuditResult(
            path=str(path),
            exists=True,
            size_bytes=0,
            valid=False,
            issues=[f"Tệp `{path}` đang RỖNG (0 bytes)."],
        )

    suffix = path.suffix.lower()
    issues: list[str] = []
    summary = f"{suffix or 'FILE'} ({size} bytes)"
    preview = ""

    if suffix == ".json":
        try:
            raw = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            return ArtifactAuditResult(
                path=str(path),
                exists=True,
                size_bytes=size,
                valid=False,
                issues=[f"Tệp JSON không phải UTF-8 hợp lệ: {exc}"],
            )
        moj = _detect_mojibake(raw)
        if moj:
            issues.append(moj)
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            return ArtifactAuditResult(
                path=str(path),
                exists=True,
                size_bytes=size,
                valid=False,
                issues=[f"Cú pháp JSON lỗi: {exc}"],
                preview=raw[:400],
            )
        issues.extend(_check_json_nan(parsed))
        if isinstance(parsed, dict):
            keys = list(parsed.keys())
            summary = f"JSON object ({size} bytes, {len(keys)} khóa: {keys[:15]})"
            if expected_keys:
                missing = [k for k in expected_keys if k not in parsed]
                if missing:
                    issues.append(f"Thiếu khóa JSON bắt buộc: {missing} (hiện có: {keys})")
        elif isinstance(parsed, list):
            summary = f"JSON array ({size} bytes, {len(parsed)} phần tử)"
            if expected_keys and parsed and isinstance(parsed[0], dict):
                first_keys = list(parsed[0].keys())
                missing = [k for k in expected_keys if k not in parsed[0]]
                if missing:
                    issues.append(f"Phần tử đầu thiếu khóa JSON: {missing} (hiện có: {first_keys})")
        preview = json.dumps(parsed, ensure_ascii=False, indent=2)[:800]

    elif suffix in {".csv", ".tsv"}:
        delim = "\t" if suffix == ".tsv" else ","
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            return ArtifactAuditResult(
                path=str(path),
                exists=True,
                size_bytes=size,
                valid=False,
                issues=[f"Tệp CSV/TSV không phải UTF-8 hợp lệ: {exc}"],
            )
        moj = _detect_mojibake(raw)
        if moj:
            issues.append(moj)
        rows = list(csv.reader(raw.splitlines(), delimiter=delim))
        if not rows:
            issues.append("CSV không có dòng dữ liệu nào.")
        else:
            header = rows[0]
            col_counts = {len(r) for r in rows if any(c.strip() for c in r)}
            if len(col_counts) > 1:
                issues.append(f"Số cột giữa các dòng CSV không đồng nhất: {sorted(col_counts)}")
            if expected_columns:
                missing_cols = [c for c in expected_columns if c not in header]
                if missing_cols:
                    issues.append(f"Thiếu cột CSV bắt buộc: {missing_cols} (header hiện tại: {header})")
            summary = f"CSV ({len(rows) - 1} dòng dữ liệu, cột={header})"
            preview = "\n".join(raw.splitlines()[: sample_rows + 1])[:800]

    elif suffix in {".xlsx", ".xlsm"}:
        import openpyxl

        try:
            wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
            sheet_summaries: list[str] = []
            preview_lines: list[str] = []
            for sname in wb.sheetnames:
                ws = wb[sname]
                s_rows = list(ws.iter_rows(max_row=max(2, sample_rows + 1), values_only=True))
                total_r = ws.max_row or len(s_rows)
                headers = [str(v) if v is not None else "" for v in (s_rows[0] if s_rows else [])]
                sheet_summaries.append(f"{sname}({total_r} dòng, cột={headers[:10]})")
                if expected_columns and sname == wb.sheetnames[0]:
                    missing_cols = [c for c in expected_columns if c not in headers]
                    if missing_cols:
                        issues.append(f"Sheet `{sname}` thiếu cột: {missing_cols} (hiện có: {headers})")
                for r in s_rows[: sample_rows + 1]:
                    preview_lines.append(f"[{sname}] " + " | ".join("" if v is None else str(v) for v in r))
            wb.close()
            if not sheet_summaries:
                issues.append("Workbook không có sheet nào.")
            summary = f"XLSX ({', '.join(sheet_summaries)})"
            preview = "\n".join(preview_lines)[:800]
        except Exception as exc:
            issues.append(f"Không thể đọc tệp XLSX: {exc}")

    elif suffix in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
        from PIL import Image

        try:
            with Image.open(path) as img:
                img.verify()
            with Image.open(path) as img2:
                w, h = img2.size
                if w < 2 or h < 2:
                    issues.append(f"Kích thước ảnh quá nhỏ bất thường ({w}x{h}).")
                summary = f"Image {img2.format} ({w}x{h}, mode={img2.mode}, {size} bytes)"
        except Exception as exc:
            issues.append(f"Tệp ảnh bị hỏng/không đọc được: {exc}")

    else:
        # Text / Markdown / HTML / SQL / etc.
        try:
            raw = path.read_text(encoding="utf-8")
            moj = _detect_mojibake(raw)
            if moj:
                issues.append(moj)
            lines = raw.splitlines()
            if not raw.strip():
                issues.append("Tệp chỉ chứa khoảng trắng.")
            summary = f"UTF-8 Text ({size} bytes, {len(lines)} dòng)"
            preview = "\n".join(lines[: max(5, sample_rows * 2)])[:800]
        except UnicodeDecodeError:
            summary = f"Binary file ({size} bytes)"

    return ArtifactAuditResult(
        path=str(path),
        exists=True,
        size_bytes=size,
        valid=(len(issues) == 0),
        issues=issues,
        summary=summary,
        preview=preview,
    )


class VerifyArtifactTool(BaseTool):
    """Tool allowing the agent to validate output schema, encoding, and contents deterministically."""

    def __init__(self, cwd: Path) -> None:
        self._cwd = cwd

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="verify_artifact",
            description=(
                "Kiểm chứng nhanh định dạng, mã hóa UTF-8 tiếng Việt, khóa JSON / tên cột CSV-XLSX, "
                "lỗi NaN/rỗng và xem bản xem trước của tệp đầu ra trước khi kết thúc nhiệm vụ."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Đường dẫn tệp đầu ra cần kiểm chứng."},
                    "expected_keys": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Tùy chọn cho JSON: danh sách tên khóa bắt buộc phải có.",
                    },
                    "expected_columns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Tùy chọn cho CSV/XLSX: danh sách tên cột bắt buộc phải có.",
                    },
                },
                "required": ["path"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        raw_p = str(args.get("path", "")).strip()
        if not raw_p:
            return ToolResult(content="Thiếu tham số `path`.", is_error=True)
        target = Path(raw_p) if Path(raw_p).is_absolute() else (self._cwd / raw_p)
        res = audit_artifact_file(
            target,
            expected_keys=args.get("expected_keys"),
            expected_columns=args.get("expected_columns"),
        )
        status = "VALID (HỢP LỆ)" if res.valid else "INVALID (CÓ LỖI)"
        lines = [f"[{status}] {res.path} — {res.summary}"]
        if res.issues:
            lines.append("Các lỗi phát hiện:")
            lines.extend(f"  - {iss}" for iss in res.issues)
        if res.preview:
            lines.append(f"Preview:\n{res.preview}")
        return ToolResult(content="\n".join(lines), is_error=(not res.valid))
