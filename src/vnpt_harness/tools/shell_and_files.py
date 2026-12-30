"""Tier-1 Shell & File tools: fast, deterministic, UTF-8 Vietnamese-safe, tight output caps."""

from __future__ import annotations

import asyncio
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from vnpt_harness.tools.registry import BaseTool
from vnpt_harness.types import ToolResult, ToolSpec


def _resolve_path(cwd: Path, raw_path: str) -> Path:
    p = Path(raw_path)
    return p if p.is_absolute() else (cwd / p)


def _truncate_head_tail(
    text: str,
    max_chars: int,
    spill_dir: Path,
    spill_name: str,
) -> str:
    if len(text) <= max_chars:
        return text

    spill_note = ""
    try:
        spill_dir.mkdir(parents=True, exist_ok=True)
        spill_path = spill_dir / spill_name
        spill_path.write_text(text, encoding="utf-8", errors="replace")
        spill_note = f" (toàn bộ {len(text)} ký tự đã lưu tại `{spill_path}` — hãy grep hoặc đọc bằng inspect_document/read_file)"
    except OSError:
        pass

    half = max_chars // 2
    omitted = len(text) - max_chars
    return (
        f"{text[:half]}\n\n"
        f"[... đã cắt bớt {omitted} ký tự ở giữa để tiết kiệm token{spill_note} ...]\n\n"
        f"{text[-half:]}"
    )


class BashTool(BaseTool):
    """Executes shell commands with strict timeout clamping and head+tail truncation + spill file."""

    def __init__(
        self,
        cwd: Path,
        spill_dir: Path,
        *,
        default_timeout_sec: float = 45.0,
        max_output_chars: int = 8_000,
    ) -> None:
        self._cwd = cwd
        self._spill_dir = spill_dir
        self._default_timeout = default_timeout_sec
        self._max_chars = max_output_chars
        self._cmd_counter = 0

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="bash",
            description=(
                "Chạy lệnh shell (bash/python/jq/curl...) trong thư mục làm việc. "
                "Ưu tiên dùng python script cho xử lý CSV/Excel/JSON/tính toán phức tạp. "
                "Output quá dài tự động cắt giữ đầu+cuối và lưu bản đầy đủ vào tệp log."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Lệnh shell cần chạy."},
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "Thời gian chờ tối đa (giây, mặc định 45).",
                    },
                },
                "required": ["command"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        command = str(args.get("command", "")).strip()
        if not command:
            return ToolResult(content="Thiếu tham số `command`.", is_error=True)

        req_timeout = args.get("timeout_seconds", self._default_timeout)
        try:
            eff_timeout = min(float(req_timeout), float(timeout_seconds))
        except (TypeError, ValueError):
            eff_timeout = min(self._default_timeout, float(timeout_seconds))
        eff_timeout = max(2.0, eff_timeout)

        self._cmd_counter += 1
        env = os.environ.copy()
        py_dir = str(Path(sys.executable).parent)
        env["PATH"] = py_dir + os.pathsep + env.get("PATH", "")
        env["PYTHONIOENCODING"] = "utf-8"

        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(self._cwd),
                env=env,
            )
            try:
                stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=eff_timeout)
            except TimeoutError:
                try:
                    proc.kill()
                    await proc.wait()
                except ProcessLookupError:
                    pass
                return ToolResult(
                    content=f"Lệnh quá thời gian ({eff_timeout:.0f}s) và đã bị dừng: `{command[:200]}`",
                    is_error=True,
                )
        except OSError as exc:
            return ToolResult(content=f"Không thể chạy lệnh: {exc}", is_error=True)

        output = stdout_bytes.decode("utf-8", errors="replace") if stdout_bytes else ""
        output = _truncate_head_tail(
            output,
            self._max_chars,
            self._spill_dir,
            f"bash_{self._cmd_counter:03d}.txt",
        )
        exit_code = proc.returncode if proc.returncode is not None else 0
        body = output.strip() or "(Lệnh hoàn tất, không có output)"
        if exit_code != 0:
            body = f"{body}\n[Exit code: {exit_code}]"
        return ToolResult(content=body, is_error=(exit_code != 0))


class PythonExecTool(BaseTool):
    """Runs a Python 3.12 script directly via sys.executable (zero shell-quoting issues)."""

    def __init__(
        self,
        cwd: Path,
        spill_dir: Path,
        *,
        default_timeout_sec: float = 45.0,
        max_output_chars: int = 8_000,
    ) -> None:
        self._cwd = cwd
        self._spill_dir = spill_dir
        self._default_timeout = default_timeout_sec
        self._max_chars = max_output_chars
        self._counter = 0

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="python_exec",
            description=(
                "Chạy trực tiếp đoạn mã Python 3.12 (có sẵn pandas, openpyxl, duckdb, pymupdf, PIL, json, csv...) "
                "trong thư mục làm việc mà không bị lỗi escape dấu nháy của shell. "
                "LUÔN ưu tiên dùng `python_exec` thay vì `bash` khi xử lý CSV/Excel/JSON/log/tính toán."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Toàn bộ mã nguồn Python cần chạy."},
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "Thời gian chờ tối đa (giây, mặc định 45).",
                    },
                },
                "required": ["code"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        code = str(args.get("code", "")).strip()
        if not code:
            return ToolResult(content="Thiếu tham số `code`.", is_error=True)

        req_timeout = args.get("timeout_seconds", self._default_timeout)
        try:
            eff_timeout = min(float(req_timeout), float(timeout_seconds))
        except (TypeError, ValueError):
            eff_timeout = min(self._default_timeout, float(timeout_seconds))
        eff_timeout = max(2.0, eff_timeout)

        self._counter += 1
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"

        script_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".py",
                encoding="utf-8",
                delete=False,
            ) as tf:
                tf.write(code)
                script_path = Path(tf.name)

            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                str(script_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(self._cwd),
                env=env,
            )
            try:
                stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=eff_timeout)
            except TimeoutError:
                try:
                    proc.kill()
                    await proc.wait()
                except ProcessLookupError:
                    pass
                return ToolResult(
                    content=f"`python_exec` quá thời gian ({eff_timeout:.0f}s) và đã bị dừng.",
                    is_error=True,
                )
        except OSError as exc:
            return ToolResult(content=f"Không thể chạy Python: {exc}", is_error=True)
        finally:
            if script_path is not None:
                try:
                    script_path.unlink(missing_ok=True)
                except OSError:
                    pass

        output = stdout_bytes.decode("utf-8", errors="replace") if stdout_bytes else ""
        output = _truncate_head_tail(
            output,
            self._max_chars,
            self._spill_dir,
            f"py_{self._counter:03d}.txt",
        )
        exit_code = proc.returncode if proc.returncode is not None else 0
        body = output.strip() or "(Python hoàn tất, không có output)"
        if exit_code != 0:
            body = f"{body}\n[Exit code: {exit_code}]"
        return ToolResult(content=body, is_error=(exit_code != 0))


class ReadFileTool(BaseTool):
    """Reads text files by line range with UTF-8 encoding."""

    def __init__(self, cwd: Path, max_chars: int = 12_000) -> None:
        self._cwd = cwd
        self._max_chars = max_chars

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="read_file",
            description="Đọc nội dung tệp văn bản theo khoảng dòng (hỗ trợ UTF-8 tiếng Việt).",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Đường dẫn tệp (tuyệt đối hoặc tương đối)."},
                    "start_line": {"type": "integer", "description": "Dòng bắt đầu (từ 1)."},
                    "end_line": {"type": "integer", "description": "Dòng kết thúc (bao gồm)."},
                },
                "required": ["path"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        path = _resolve_path(self._cwd, str(args.get("path", "")))
        if not path.exists() or not path.is_file():
            return ToolResult(content=f"Không tìm thấy tệp: `{path}`", is_error=True)

        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            return ToolResult(content=f"Lỗi đọc tệp `{path}`: {exc}", is_error=True)

        total = len(lines)
        start = max(1, int(args.get("start_line") or 1))
        end = min(total, int(args.get("end_line") or min(total, start + 199)))
        selected = [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)]
        text = "\n".join(selected)
        if len(text) > self._max_chars:
            text = text[: self._max_chars] + "\n[... cắt bớt do quá dài; hãy đọc theo khoảng dòng nhỏ hơn ...]"
        header = f"File: {path} (dòng {start}-{end}/{total})\n"
        return ToolResult(content=header + text)


class WriteFileTool(BaseTool):
    """Creates or overwrites a UTF-8 file, creating parent directories automatically."""

    def __init__(self, cwd: Path) -> None:
        self._cwd = cwd

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="write_file",
            description="Tạo mới hoặc ghi đè tệp văn bản (UTF-8), tự động tạo thư mục cha nếu chưa có.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Đường dẫn tệp đích (ví dụ /app/output/result.json)."},
                    "content": {"type": "string", "description": "Toàn bộ nội dung cần ghi."},
                },
                "required": ["path", "content"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        raw_path = str(args.get("path", "")).strip()
        if not raw_path:
            return ToolResult(content="Thiếu tham số `path`.", is_error=True)
        path = _resolve_path(self._cwd, raw_path)
        content = str(args.get("content", ""))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            size = path.stat().st_size
            return ToolResult(content=f"Đã ghi `{path}` ({size} bytes, {len(content.splitlines())} dòng).")
        except OSError as exc:
            return ToolResult(content=f"Lỗi ghi tệp `{path}`: {exc}", is_error=True)


class EditFileTool(BaseTool):
    """Exact find-and-replace edit inside a UTF-8 file."""

    def __init__(self, cwd: Path) -> None:
        self._cwd = cwd

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="edit_file",
            description="Thay thế chính xác một đoạn văn bản trong tệp hiện có.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Đường dẫn tệp."},
                    "old_text": {"type": "string", "description": "Đoạn văn bản gốc cần thay."},
                    "new_text": {"type": "string", "description": "Đoạn văn bản thay thế."},
                },
                "required": ["path", "old_text", "new_text"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        path = _resolve_path(self._cwd, str(args.get("path", "")))
        if not path.exists():
            return ToolResult(content=f"Không tìm thấy tệp: `{path}`", is_error=True)

        old_text = str(args.get("old_text", ""))
        new_text = str(args.get("new_text", ""))
        if not old_text:
            return ToolResult(content="`old_text` không được rỗng.", is_error=True)

        text = path.read_text(encoding="utf-8", errors="replace")
        count = text.count(old_text)
        if count == 0:
            return ToolResult(content=f"Không tìm thấy `old_text` trong `{path}`.", is_error=True)
        if count > 1:
            return ToolResult(
                content=f"`old_text` xuất hiện {count} lần trong `{path}`. Hãy thêm ngữ cảnh để khớp duy nhất 1 chỗ.",
                is_error=True,
            )
        updated = text.replace(old_text, new_text, 1)
        path.write_text(updated, encoding="utf-8")
        return ToolResult(content=f"Đã cập nhật `{path}` thành công.")


class GlobFilesTool(BaseTool):
    """Finds files by glob pattern."""

    def __init__(self, cwd: Path) -> None:
        self._cwd = cwd

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="glob_files",
            description="Tìm danh sách tệp theo mẫu glob (ví dụ `**/*.pdf`, `*.csv`).",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Mẫu glob."},
                    "root": {"type": "string", "description": "Thư mục gốc (mặc định là cwd)."},
                },
                "required": ["pattern"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        pattern = str(args.get("pattern", "*"))
        root = _resolve_path(self._cwd, str(args.get("root"))) if args.get("root") else self._cwd
        if not root.exists():
            return ToolResult(content=f"Thư mục không tồn tại: `{root}`", is_error=True)
        matches = sorted(str(p) for p in root.glob(pattern))[:150]
        if not matches:
            return ToolResult(content=f"Không có tệp nào khớp `{pattern}` trong `{root}`.")
        return ToolResult(content="\n".join(matches))


class GrepFilesTool(BaseTool):
    """Searches text inside files with regex."""

    def __init__(self, cwd: Path) -> None:
        self._cwd = cwd

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="grep_files",
            description="Tìm chuỗi/regex bên trong các tệp văn bản (UTF-8).",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Biểu thức regex cần tìm."},
                    "path": {"type": "string", "description": "Tệp hoặc thư mục cần tìm (mặc định cwd)."},
                    "ignore_case": {"type": "boolean", "description": "Không phân biệt hoa thường."},
                },
                "required": ["pattern"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        raw_pat = str(args.get("pattern", ""))
        flags = re.IGNORECASE if args.get("ignore_case") else 0
        try:
            rx = re.compile(raw_pat, flags)
        except re.error as exc:
            return ToolResult(content=f"Regex không hợp lệ: {exc}", is_error=True)

        target = _resolve_path(self._cwd, str(args.get("path"))) if args.get("path") else self._cwd
        if not target.exists():
            return ToolResult(content=f"Đường dẫn không tồn tại: `{target}`", is_error=True)

        files = [target] if target.is_file() else [
            p for p in target.rglob("*")
            if p.is_file() and p.stat().st_size <= 2_000_000 and ".git" not in p.parts
        ]

        hits: list[str] = []
        for f in files:
            try:
                for lineno, line in enumerate(f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{f}:{lineno}: {line[:220]}")
                        if len(hits) >= 80:
                            break
            except OSError:
                continue
            if len(hits) >= 80:
                break

        if not hits:
            return ToolResult(content=f"Không tìm thấy `{raw_pat}` trong `{target}`.")
        return ToolResult(content="\n".join(hits))
