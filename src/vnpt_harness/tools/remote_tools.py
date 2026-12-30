"""Remote Container Tool Suite for Harbor BaseAgent (100% via `environment.exec(...)`).

Strictly complies with Track 2 rules:
- Never reads host files (outside self.logs_dir), never calls docker, never touches external network.
- All file, shell, Python, HTTP Biz App, PDF/Office, Vision, and Desktop GUI operations execute
  inside the task container through `await environment.exec(...)`.

v0.3 upgrades:
- `RemoteBizHttpTool` (`biz_http`): safe Cookie authentication using immutable `/tmp/.vh_session_backup`,
  automatic `/app/.session` self-healing, structured HTML table/form/link extraction, and binary attachment download.
- `RemoteUnifiedGuiTool` (`desktop_gui`): unified driver for BOTH `track2-gui-desktop` (`http://gui.local:8000`)
  and `track2-gui-service` (`DISPLAY=:99` X11 via xdotool/xclip/scrot/import), with 1:1 coordinate grid overlay,
  red crosshair reticle, `zoom_region`, and multi-step `batch` execution.
- `RemoteInspectDocumentTool` (`inspect_document`): auto-renders scanned PDF pages (< 40 chars text)
  inside the container and returns Vision `ImageAttachment`s directly.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import logging
import re
import time
import zlib
from pathlib import Path
from typing import Any

from vnpt_harness.core.action_policy import Observation
from vnpt_harness.llm.router import ThreeTierRouter
from vnpt_harness.tools import mailbox_scan, period_ledger, period_scan
from vnpt_harness.tools.document_grid import batch_table_view, group_short_pdf_pages
from vnpt_harness.tools.gui_grid import annotate_gui_screenshot, crop_zoom_region
from vnpt_harness.tools.gui_panel import classic_scrollbar, panel_sheet
from vnpt_harness.tools.gui_vision import Frame, valid_box
from vnpt_harness.tools.image_utils import encode_image_bytes
from vnpt_harness.tools.registry import BaseTool
from vnpt_harness.types import ImageAttachment, ToolResult, ToolSpec

logger = logging.getLogger(__name__)

# Matches official `track2-gui-desktop` `/opt/env/env_api.py` safety blocks
_BLOCKED_KEY_COMBOS: set[frozenset[str]] = {
    frozenset({"ctrl", "alt", "t"}),
    frozenset({"alt", "f2"}),
    frozenset({"alt", "f3"}),
    frozenset({"f12"}),
    frozenset({"ctrl", "shift", "i"}),
    frozenset({"ctrl", "shift", "j"}),
    frozenset({"ctrl", "shift", "c"}),
}


async def _exec_in_container(
    environment: Any,
    command: str,
    *,
    timeout_sec: int = 45,
) -> tuple[int, str, str]:
    """Call Harbor BaseEnvironment.exec() and normalize (return_code, stdout, stderr)."""
    res = await environment.exec(command=command, timeout_sec=max(5, int(timeout_sec)))
    rc = int(getattr(res, "return_code", 0) or 0)
    stdout = str(getattr(res, "stdout", "") or "")
    stderr = str(getattr(res, "stderr", "") or "")
    return rc, stdout, stderr


def _truncate_output(text: str, max_chars: int = 8_000) -> str:
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    omitted = len(text) - max_chars
    return f"{text[:half]}\n\n[... đã cắt bớt {omitted} ký tự ở giữa để tiết kiệm token ...]\n\n{text[-half:]}"


def _normalize_key_combo(keys: list[str]) -> list[str]:
    aliases = {
        "control": "ctrl",
        "return": "enter",
        "escape": "esc",
    }
    return [aliases.get(str(k).strip().lower(), str(k).strip().lower()) for k in keys if str(k).strip()]


def _is_int_like(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, (int, float)):
        return True
    if isinstance(val, str):
        try:
            float(val.strip())
            return True
        except ValueError:
            return False
    return False


_GUI_HTTP_ACTIONS = frozenset({
    "screenshot",
    "status",
    "click",
    "double_click",
    "drag",
    "type",
    "key",
    "scroll",
    "wait",
    "zoom_region",
    "batch",
})
_GUI_X11_ACTIONS = _GUI_HTTP_ACTIONS | frozenset({"maximize_window", "inspect_panel"})


def _valid_gui_actions_for_mode(mode: str) -> frozenset[str]:
    return _GUI_X11_ACTIONS if mode == "x11_99" else _GUI_HTTP_ACTIONS


def _validate_gui_action(action: dict[str, Any], *, mode: str) -> str | None:
    """Validate an action dict against Track 2 GUI constraints (HTTP vs X11) before calling container."""
    act = str(action.get("action") or action.get("type") or "").strip().lower()
    valid_actions = _valid_gui_actions_for_mode(mode)
    if act not in valid_actions:
        if mode != "x11_99" and act in _GUI_X11_ACTIONS:
            return (
                f"Hành động `{act}` chỉ hỗ trợ chế độ X11 (x11_99), không hỗ trợ trên `{mode}`. "
                f"Hợp lệ cho `{mode}`: {sorted(valid_actions)}."
            )
        return f"Hành động GUI không hợp lệ: `{act}`. Hợp lệ cho `{mode}`: {sorted(valid_actions)}."

    if act == "click":
        if not _is_int_like(action.get("x")) or not _is_int_like(action.get("y")):
            return "Tọa độ `x`, `y` cho `click` phải là số nguyên (không phải list/rỗng)."
        btn = str(action.get("button", "left")).lower()
        if btn not in ("left", "right", "middle"):
            return f"Nút chuột không hợp lệ: `{btn}` (chỉ nhận left/right/middle)."
        if mode == "http_8000" and btn == "right" and int(float(action["y"])) >= 692:
            return "Bị chặn: không được click chuột phải vào thanh panel dưới (y >= 692) trên gui.local:8000."

    elif act == "double_click":
        if not _is_int_like(action.get("x")) or not _is_int_like(action.get("y")):
            return "Tọa độ `x`, `y` cho `double_click` phải là số nguyên."

    elif act == "drag":
        for k in ("x", "y", "to_x", "to_y"):
            if not _is_int_like(action.get(k)):
                return f"Tham số `{k}` cho `drag` phải là số nguyên."

    elif act == "type":
        text = action.get("text")
        if text is None or str(text) == "":
            return "Thiếu tham số `text` cho hành động `type`."
        if len(str(text)) > 2000:
            return "Chuỗi `text` vượt quá giới hạn 2000 ký tự của GUI API."

    elif act == "key":
        keys = action.get("keys")
        if not isinstance(keys, list) or not keys:
            return "Thiếu mảng `keys` (VD: ['ctrl', 's'] hoặc ['enter']) cho hành động `key`."
        norm = _normalize_key_combo(keys)
        if frozenset(norm) in _BLOCKED_KEY_COMBOS:
            return f"Tổ hợp phím bị hệ thống cấm: {norm}."
        if mode == "http_8000":
            mods = {"ctrl", "alt", "shift", "super"}
            non_mods = [k for k in norm if k not in mods]
            if len(non_mods) != 1 or any(k in mods for k in norm[-1:]):
                return (
                    f"Tổ hợp phím không hợp lệ cho `http_8000`: {norm}. "
                    "Phải đặt các phím modifier (ctrl/alt/shift/super) ở trước và đúng 1 phím chính ở cuối (VD: ['ctrl', 'a'] hoặc ['Page_Down'])."
                )

    elif act == "scroll":
        for k in ("x", "y", "dy"):
            if not _is_int_like(action.get(k)):
                return f"Tham số `{k}` cho `scroll` phải là số nguyên."

    elif act == "zoom_region":
        for k in ("x1", "y1", "x2", "y2"):
            if not _is_int_like(action.get(k)):
                return f"Tọa độ `{k}` cho `zoom_region` phải là số nguyên."

    return None


_GUI_SHELL_NET_RE = re.compile(
    r"(?:\b(?:curl|wget|nc|ncat|nmap|telnet)\b|\b(?:urllib\.request|http\.client|socket\.create_connection|socket\.socket|requests\.(?:get|post|put|patch|delete))\b|\b172\.\d{1,3}\.\d{1,3}\.\d{1,3}\b|\b(?:erp|shop|mail|gui)\.local\b)",
    re.IGNORECASE,
)


class RemotePythonTool(BaseTool):
    """Executes Python 3 code inside the task container via base64 transport (zero shell escaping bugs)."""

    def __init__(
        self, environment: Any, *, max_output_chars: int = 8_000,
        gui_mode: bool = False, observe_price_requests: bool = False,
    ) -> None:
        self._env = environment
        self._max_chars = max_output_chars
        self._gui_mode = gui_mode
        self._observe_price_requests = observe_price_requests and not gui_mode
        self._counter = 0

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="python_exec",
            description=(
                "Chạy trực tiếp đoạn mã Python 3 bên trong container của nhiệm vụ (không bị lỗi escape dấu nháy shell). "
                "LUÔN ưu tiên dùng `python_exec` để xử lý Excel/CSV/PDF/chuyển mã/đối chiếu bảng dữ liệu/tính toán và ghi tệp `/app/output/...`. "
                "TUYỆT ĐỐI KHÔNG nhúng bảng mã hoặc bảng dữ liệu khổng lồ vào code — hãy đọc trực tiếp từ tệp trên đĩa!"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Toàn bộ mã nguồn Python cần chạy trong container."},
                    "timeout_seconds": {"type": "integer", "description": "Timeout giây (mặc định 45)."},
                },
                "required": ["code"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        code = str(args.get("code", "")).strip()
        if not code:
            return ToolResult(content="Thiếu tham số `code`.", is_error=True)
        if self._gui_mode and _GUI_SHELL_NET_RE.search(code):
            return ToolResult(
                content=(
                    "[BỊ CHẶN TRÊN TASK GUI] Ứng dụng nằm tách biệt bên trong trình duyệt Desktop ảo, "
                    "KHÔNG thể truy cập mạng/HTTP/quét IP từ `python_exec`. Hãy thao tác trực tiếp bằng `desktop_gui` "
                    "(chỉ dùng `python_exec` để tính toán, lưu `/tmp/gui_notes.json` và ghi `/app/output/answer.json`)."
                ),
                is_error=True,
            )

        req_t = args.get("timeout_seconds", 45)
        try:
            eff_t = max(5, int(min(float(req_t), float(timeout_seconds))))
        except (TypeError, ValueError):
            eff_t = max(5, int(min(45.0, float(timeout_seconds))))

        self._counter += 1
        b64 = base64.b64encode(code.encode("utf-8")).decode("ascii")
        script_path = f"/tmp/_vh_py_{self._counter:03d}.py"
        python_command = f"python3 {script_path}"
        if self._observe_price_requests:
            bootstrap = (
                "import runpy, sys\n"
                "sys.path.insert(0, '/tmp')\n"
                "try:\n"
                "    from vh_verifier_probe import observe_python_price_requests\n"
                "except ImportError:\n"
                "    pass\n"
                "else:\n"
                "    observe_python_price_requests()\n"
                f"runpy.run_path({script_path!r}, run_name='__main__')\n"
            )
            bootstrap_b64 = base64.b64encode(bootstrap.encode("utf-8")).decode("ascii")
            python_command = f"python3 -c \"import base64; exec(base64.b64decode('{bootstrap_b64}'))\""
        cmd = (
            f"python3 -c \"import base64,pathlib; pathlib.Path('{script_path}').write_bytes(base64.b64decode('{b64}'))\" "
            f"&& PYTHONIOENCODING=utf-8 {python_command}"
        )
        try:
            rc, stdout, stderr = await _exec_in_container(self._env, cmd, timeout_sec=eff_t)
        except Exception as exc:
            return ToolResult(content=f"`python_exec` lỗi thực thi/timeout ({eff_t}s): {exc}", is_error=True)

        combined = "\n".join(p for p in (stdout.strip(), stderr.strip()) if p)
        combined = _truncate_output(combined, self._max_chars)
        body = combined or "(Python hoàn tất, không có output)"
        if rc != 0:
            body = f"{body}\n[Exit code: {rc}]"
        return ToolResult(content=body, is_error=(rc != 0))


class RemoteBashTool(BaseTool):
    """Executes shell commands inside the task container with head+tail truncation & .session protection."""

    def __init__(self, environment: Any, *, max_output_chars: int = 8_000, gui_mode: bool = False) -> None:
        self._env = environment
        self._max_chars = max_output_chars
        self._gui_mode = gui_mode

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="bash",
            description=(
                "Chạy lệnh shell bash trong container (ls, find, pdftotext, libreoffice...). "
                "LƯU Ý: KHÔNG dùng `curl -b/-c /app/.session` (sẽ hỏng phiên đăng nhập); hãy dùng công cụ `biz_http` cho web nội bộ."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Lệnh bash cần chạy."},
                    "timeout_seconds": {"type": "integer", "description": "Timeout giây (mặc định 45)."},
                },
                "required": ["command"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        command = str(args.get("command", "")).strip()
        if not command:
            return ToolResult(content="Thiếu tham số `command`.", is_error=True)
        if self._gui_mode and _GUI_SHELL_NET_RE.search(command):
            return ToolResult(
                content=(
                    "[BỊ CHẶN TRÊN TASK GUI] Ứng dụng web nằm trong màn hình desktop ảo, KHÔNG thể curl/dò IP từ `bash`. "
                    "Hãy dùng `desktop_gui(action='click'/'batch'/'screenshot')` để thao tác trực tiếp trên giao diện!"
                ),
                is_error=True,
            )
        if ("pdftoppm" in command or "montage" in command) and any(
            loop_kw in command for loop_kw in ("for ", "xargs", "seq ")
        ):
            return ToolResult(
                content=(
                    "[BỊ CHẶN BỞI BỘ BẢO VỆ TÀI NGUYÊN] Không chạy vòng lặp `pdftoppm`/`montage` hàng loạt trong `bash` "
                    "(gây tràn bộ nhớ container & tốn lượt). Hãy dùng `batch_vision_read(paths=[...], question=...)`!"
                ),
                is_error=True,
            )
        req_t = args.get("timeout_seconds", 45)
        try:
            eff_t = max(5, int(min(float(req_t), float(timeout_seconds))))
        except (TypeError, ValueError):
            eff_t = max(5, int(min(45.0, float(timeout_seconds))))

        # Guard against accidentally destroying `/app/.session` via `curl -c /app/.session`
        safe_cmd = command
        if ".session" in command:
            safe_cmd = (
                f"{command}; _vh_rc=$?; "
                "if [ -f /tmp/.vh_session_backup ]; then "
                "  if ! grep -q '^session=' /app/.session 2>/dev/null; then "
                "    cp -f /tmp/.vh_session_backup /app/.session 2>/dev/null || true; "
                "  fi; "
                "fi; exit $_vh_rc"
            )

        try:
            rc, stdout, stderr = await _exec_in_container(self._env, safe_cmd, timeout_sec=eff_t)
        except Exception as exc:
            return ToolResult(content=f"`bash` lỗi/timeout ({eff_t}s): {exc}", is_error=True)

        combined = "\n".join(p for p in (stdout.strip(), stderr.strip()) if p)
        combined = _truncate_output(combined, self._max_chars)
        body = combined or "(Lệnh hoàn tất, không có output)"
        if rc != 0:
            body = f"{body}\n[Exit code: {rc}]"
        return ToolResult(content=body, is_error=(rc != 0))


class RemoteBizHttpTool(BaseTool):
    """Dedicated HTTP client for Track 2 Biz Web Apps (`shop.local`, `mail.local`, `erp.local`).

    Automatically attaches raw cookie from immutable `/tmp/.vh_session_backup` (never corrupts `/app/.session`),
    extracts compact structured Markdown (tables, forms, inputs, links) from HTML responses, and supports
    downloading attachments (`save_to`) directly to disk inside the container.
    """

    def __init__(
        self,
        environment: Any,
        *,
        max_output_chars: int = 5_500,
        reply_label: str = "",
        action_ledger: Any | None = None,
    ) -> None:
        from vnpt_harness.core.action_policy import ActionPolicyLedger

        self._reply_label = reply_label
        self._env = environment
        self._max_chars = max_output_chars
        self._completed_mutations: set[str] = set()
        self._action_ledger: ActionPolicyLedger = action_ledger if action_ledger is not None else ActionPolicyLedger()

    @staticmethod
    def _build_write_intent(
        method: str,
        url: str,
        form_data: Any,
        json_data: Any,
    ) -> Any:
        from vnpt_harness.core.action_policy import Intent
        from vnpt_harness.tools.mail_contract import extract_mail_obligation

        payload = form_data if isinstance(form_data, dict) else (json_data if isinstance(json_data, dict) else {})
        mail_info = extract_mail_obligation(url, payload)
        if mail_info["is_mail_write"]:
            parent = mail_info["parent_id"]
            recip = mail_info["recipient"]
            return Intent(
                operation="mail_reply",
                entity_id=parent or recip or url,
                parent_id=parent,
                target=url,
                recipient=recip,
            )

        # Generic entity-level business write extraction (never uses full-payload hash)
        url_clean = url.split("?", 1)[0]
        m_act = re.search(
            r"/(?:admin|api/v\d+|erp|quan-ly)/([a-z0-9_-]+)/([A-Za-z0-9_.-]+)/(duyet|tu-choi|approve|reject|cancel|huy|close|dong|apply|ap-dung)",
            url_clean,
            re.I,
        )
        if m_act:
            res_type, eid, act = m_act.group(1).lower(), m_act.group(2), m_act.group(3).lower()
            op = f"{res_type}_decision" if act in ("duyet", "tu-choi", "approve", "reject") else f"{res_type}_{act}"
            return Intent(operation=op, entity_id=eid, target=url_clean)

        # Single-item POST with explicit entity ID in payload (refunds, discounts, stock, orders, tickets)
        if isinstance(payload, dict):
            sku = str(payload.get("sku") or payload.get("ma_hang") or payload.get("vt") or "").strip()
            oid = str(
                payload.get("order_id") or payload.get("orderId") or payload.get("ma_don")
                or payload.get("ma_don_mua") or payload.get("ma_don_hang") or payload.get("po_id")
                or payload.get("ticket_id") or payload.get("claim_id") or payload.get("id")
                or payload.get("ma") or payload.get("ma_phieu") or payload.get("so_phieu")
                or payload.get("so_phieu_giao")
                or payload.get("customer_id") or payload.get("ma_kh") or payload.get("ma_khach")
                or payload.get("khach_hang") or ""
            ).strip()
            wh = str(payload.get("warehouse_id") or payload.get("kho") or "").strip()
            m_url_parent = re.search(
                r"/(?:orders|don-hang|tickets|claims|vouchers|phieu|invoices|hoa-don)/([A-Za-z0-9_.-]+)/(?:items|lines|dong|chi-tiet|reply|comments?|notes?)\b",
                url_clean,
                re.I,
            )
            url_parent = m_url_parent.group(1) if m_url_parent else ""
            po_ref = str(payload.get("po_number") or payload.get("so_po") or "").strip()
            parent_val = wh or url_parent or po_ref
            code = str(payload.get("code") or payload.get("ma_giam_gia") or "").strip()
            if oid or sku:
                path_tail = url_clean.rstrip("/").rsplit("/", 1)[-1].lower() or "write"
                if "refund" in url_clean.lower() or "hoan" in url_clean.lower():
                    amt_raw = payload.get("amount", payload.get("so_tien"))
                    amt = amt_raw if isinstance(amt_raw, (int, float)) and not isinstance(amt_raw, bool) else None
                    return Intent(
                        operation="refund_create",
                        entity_id=f"{oid}:{sku}" if (oid and sku) else (oid or sku),
                        parent_id=oid or url_parent,
                        target=url_clean,
                        amount=amt,
                    )
                if "promo" in url_clean.lower() or "discount" in url_clean.lower() or "giam-gia" in url_clean.lower() or code:
                    return Intent(
                        operation="discount_apply",
                        entity_id=oid or sku,
                        scope_tag=code,
                        target=url_clean,
                    )
                if "kiem-ke" in url_clean.lower() or "ton-kho" in url_clean.lower() or "kho" in path_tail:
                    return Intent(
                        operation="stock_adjust",
                        entity_id=sku or oid,
                        parent_id=wh,
                        target=url_clean,
                    )
                return Intent(
                    operation=f"http_{method.lower()}_{path_tail}",
                    entity_id=oid or sku,
                    parent_id=parent_val,
                    target=url_clean,
                )

        # Fallback: stable key on (method, endpoint path) without hashing changing body fields
        return Intent(operation=f"http_{method.lower()}", entity_id=url_clean, target=url_clean)

    @staticmethod
    def _response_indicates_non_confirmed(combined: str) -> tuple[bool, str]:
        """Detect login redirects, preview/confirmation steps, or business errors inside HTTP 200."""
        low = combined.lower()
        if "<input" in low and 'type="password"' in low or "đăng nhập" in low and "password" in low:
            return True, "login_page_detected"
        if re.search(r"http\s+(?:4\d\d|5\d\d)", low) or "http_error" in low or "urlerror" in low or "timeout" in low:
            return True, "http_or_transport_error"
        if re.search(
            r"(?:\bxác nhận (?:gửi|thao tác)\b|\bbạn sắp\b|\bconfirm\s+submit\b|\bxem trước\b|\bpreview\s+only\b|name=['\"]xac_nhan['\"])",
            low,
        ):
            return True, "preview_or_confirm_step"
        return False, ""

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="biz_http",
            description=(
                "Công cụ HTTP chuyên dụng cho các ứng dụng web nội bộ (`http://shop.local:8080`, `http://mail.local:8080`, `http://erp.local:8080`...). "
                "TỰ ĐỘNG gắn đúng header `Cookie` từ phiên `/app/.session` mà không bao giờ ghi đè hỏng phiên. "
                "Tự động rút gọn HTML thành Bảng dữ liệu + Danh sách Form (action, method, tên trường input/select) + Link + Nội dung chính. "
                "Dùng `save_to` để tải tệp đính kèm (PDF/CSV/ảnh) về `/tmp/...`."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL đầy đủ, VD: `http://shop.local:8080/admin` hoặc `http://mail.local:8080/mail`."},
                    "method": {
                        "type": "string",
                        "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"],
                        "description": "Phương thức HTTP (mặc định GET).",
                    },
                    "form_data": {
                        "type": "object",
                        "description": "Dữ liệu form `application/x-www-form-urlencoded` cho POST/PUT.",
                    },
                    "json_data": {
                        "type": "object",
                        "description": "Dữ liệu JSON `application/json` cho POST/PUT/PATCH.",
                    },
                    "headers": {
                        "type": "object",
                        "description": "Header bổ sung tùy chọn.",
                    },
                    "save_to": {
                        "type": "string",
                        "description": "Đường dẫn trong container để lưu tệp tải về (VD: `/tmp/file.pdf`).",
                    },
                    "raw_html": {
                        "type": "boolean",
                        "description": "Đặt true nếu cần xem mã HTML gốc thay vì bản bóc tách gọn (mặc định false).",
                    },
                },
                "required": ["url"],
            },
        )

    async def collect_mailbox(self, seeds: list[str], *, timeout_seconds: float) -> dict:
        result = await self.execute({"url": seeds[0]}, timeout_seconds=timeout_seconds, _seeds=seeds)
        if result.is_error:
            raise ValueError("mailbox collection failed")
        return json.loads(result.content)

    async def collect_period(self, spec: dict, *, timeout_seconds: float) -> dict:
        result = await self.execute({"url": spec["url"]}, timeout_seconds=timeout_seconds, _period_spec=spec)
        if result.is_error:
            raise ValueError("period collection failed")
        return json.loads(result.content)

    async def execute(
        self, args: dict[str, Any], *, timeout_seconds: float = 45.0, _seeds: list[str] | None = None,
        _period_spec: dict | None = None, _same_origin: bool = False,
    ) -> ToolResult:
        url = str(args.get("url", "")).strip()
        if not url:
            return ToolResult(content="Thiếu tham số `url`.", is_error=True)
        method = str(args.get("method") or "GET").upper()
        form_data = args.get("form_data")
        json_data = args.get("json_data")
        extra_headers = args.get("headers") or {}
        save_to = str(args.get("save_to") or "").strip()
        raw_html = bool(args.get("raw_html", False))

        mut_sig = ""
        reserved_key = ""
        is_write_method = method in ("POST", "PUT", "PATCH", "DELETE")
        if self._reply_label and method in ("POST", "PUT", "PATCH"):
            from vnpt_harness.tools.mail_contract import check_reply
            try:
                check_reply(form_data or json_data, self._reply_label)
            except ValueError as exc:
                return ToolResult(content=f"Chưa gửi. {exc}", is_error=True)
        if is_write_method:
            intent = self._build_write_intent(method, url, form_data, json_data)
            # Only bypass ledger if this is a non-mail price/form update that explicitly targets
            # distinct entities via form_data (e.g., GN[SKU] bulk form) or when caller is internal B2B
            # multi-line add_item on the same order URL with different SKUs.
            is_bulk_or_multi = (
                intent.operation == f"http_{method.lower()}"
                and isinstance(form_data, dict)
                and any("[" in str(k) for k in form_data)
            )
            if not is_bulk_or_multi:
                dec = self._action_ledger.reserve(intent, channel="biz_http")
                if not dec.allow:
                    tag = (
                        "CHẶN GỬI LẶP MUTATION"
                        if dec.reason in ("ALREADY_CONFIRMED", "READBACK_REQUIRED")
                        else "CHẶN TRƯỚC KHI GỬI"
                    )
                    return ToolResult(
                        content=(
                            f"[{tag} · {dec.reason}] Khóa nghiệp vụ `{dec.action_key}` bị chặn "
                            f"trước khi tới tầng gửi mạng. {dec.next_action}"
                        ),
                        is_error=True,
                    )
                reserved_key = dec.action_key
            if not args.get("allow_duplicate"):
                mut_sig = hashlib.sha1(
                    json.dumps([method, url, form_data, json_data], sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
                ).hexdigest()[:16]
                if mut_sig in self._completed_mutations:
                    if reserved_key:
                        self._action_ledger.release_unsent(reserved_key, reason="duplicate_payload_sig")
                    return ToolResult(
                        content=(
                            f"[CHẶN GỬI LẶP MUTATION] Yêu cầu `{method} {url}` với đúng payload này đã thực thi thành công trước đó. "
                            "Hãy gọi `GET` để kiểm tra lại trạng thái thực tế trên trang thay vì gửi lặp!"
                        ),
                        is_error=True,
                    )

        py = f"""
import json, pathlib, re, sys, urllib.error, urllib.parse, urllib.request
from html.parser import HTMLParser

url = {url!r}
method = {method!r}
form_data = {form_data!r}
json_data = {json_data!r}
extra_headers = {extra_headers!r}
save_to = {save_to!r}
raw_html = {raw_html!r}
same_origin = {_same_origin!r}

def _load_cookie():
    backup = pathlib.Path('/tmp/.vh_session_backup')
    sess = pathlib.Path('/app/.session')
    cookie_val = ''
    if backup.is_file():
        cookie_val = backup.read_text(encoding='utf-8', errors='replace').strip()
    if not cookie_val and sess.is_file():
        lines = [ln.strip() for ln in sess.read_text(encoding='utf-8', errors='replace').splitlines() if ln.strip() and not ln.strip().startswith('#')]
        for ln in lines:
            if '=' in ln and '\\t' not in ln:
                cookie_val = ln
                break
        if cookie_val and not backup.exists():
            try:
                backup.write_text(cookie_val + '\\n', encoding='utf-8')
            except Exception:
                pass
    # Self-heal /app/.session if corrupted
    if cookie_val and sess.parent.exists():
        try:
            cur = sess.read_text(encoding='utf-8', errors='replace').strip() if sess.is_file() else ''
            if cur != cookie_val:
                sess.write_text(cookie_val + '\\n', encoding='utf-8')
        except Exception:
            pass
    return cookie_val

class _CompactHtmlParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.in_title = False
        self.title = []
        self.text_parts = []
        self.links = []
        self._cur_a_href = None
        self._cur_a_text = []
        self.tables = []
        self.table_headings = []
        self._last_heading = ""
        self._cur_heading = None
        self._cur_table = None
        self._cur_row = None
        self._cur_cell = None
        self.forms = []
        self._cur_form = None
        self._cur_select = None
        self._cur_opt = None
        self._cur_btn = None

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        ad = dict(attrs)
        if t in ('script', 'style', 'noscript', 'svg'):
            self.skip_depth += 1
            return
        if self.skip_depth > 0:
            return
        if t == 'title':
            self.in_title = True
        elif t in ('br', 'p', 'div', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'section', 'article'):
            self.text_parts.append('\\n')
        if t in ('h1', 'h2', 'h3', 'h4', 'caption', 'legend'):
            self._cur_heading = []
        if t == 'a' and ad.get('href'):
            self._cur_a_href = ad.get('href')
            self._cur_a_text = []
        if t == 'table':
            self._cur_table = []
            self._cur_table_heading = self._last_heading
        elif t == 'tr' and self._cur_table is not None:
            self._cur_row = []
        elif t in ('td', 'th') and self._cur_row is not None:
            self._cur_cell = []
        if t == 'form':
            self._cur_form = {{'action': ad.get('action', ''), 'method': (ad.get('method') or 'GET').upper(), 'fields': []}}
        elif self._cur_form is not None:
            if t == 'input':
                self._cur_form['fields'].append({{'tag': 'input', 'type': ad.get('type', 'text'), 'name': ad.get('name', ''), 'value': ad.get('value', ''), 'checked': 'checked' in ad}})
            elif t == 'textarea':
                self._cur_form['fields'].append({{'tag': 'textarea', 'name': ad.get('name', '')}})
            elif t == 'select':
                self._cur_select = {{'tag': 'select', 'name': ad.get('name', ''), 'options': []}}
                self._cur_form['fields'].append(self._cur_select)
            elif t == 'option' and self._cur_select is not None:
                self._cur_opt = [ad.get('value', ''), 'selected' in ad, []]
            elif t == 'button':
                self._cur_btn = {{'tag': 'button', 'type': ad.get('type', 'submit'), 'name': ad.get('name', ''), 'value': ad.get('value', ''), 'text': []}}

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ('script', 'style', 'noscript', 'svg'):
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth > 0:
            return
        if t == 'title':
            self.in_title = False
        if t in ('h1', 'h2', 'h3', 'h4', 'caption', 'legend') and self._cur_heading is not None:
            hd = ' '.join(''.join(self._cur_heading).split())[:100]
            if hd:
                self._last_heading = hd
                if t == 'caption' and self._cur_table is not None:
                    self._cur_table_heading = hd
            self._cur_heading = None
        if t == 'a' and self._cur_a_href is not None:
            lbl = ' '.join(''.join(self._cur_a_text).split())[:80]
            self.links.append((lbl, self._cur_a_href))
            self._cur_a_href = None
            self._cur_a_text = []
        if t in ('td', 'th') and self._cur_cell is not None and self._cur_row is not None:
            self._cur_row.append(' '.join(''.join(self._cur_cell).split()))
            self._cur_cell = None
        elif t == 'tr' and self._cur_row is not None and self._cur_table is not None:
            if any(c for c in self._cur_row):
                self._cur_table.append(self._cur_row)
            self._cur_row = None
        elif t == 'table' and self._cur_table is not None:
            if self._cur_table:
                self.tables.append(self._cur_table)
                self.table_headings.append(getattr(self, '_cur_table_heading', ''))
            self._cur_table = None
        if t == 'option' and self._cur_opt is not None and self._cur_select is not None:
            val, sel, txt = self._cur_opt
            lbl = ' '.join(''.join(txt).split())
            self._cur_select['options'].append(f"{{val or lbl}} ({{lbl}}){{'*' if sel else ''}}")
            self._cur_opt = None
        elif t == 'select':
            self._cur_select = None
        elif t == 'button' and self._cur_btn is not None and self._cur_form is not None:
            self._cur_btn['text'] = ' '.join(''.join(self._cur_btn['text']).split())
            self._cur_form['fields'].append(self._cur_btn)
            self._cur_btn = None
        elif t == 'form' and self._cur_form is not None:
            self.forms.append(self._cur_form)
            self._cur_form = None

    def handle_data(self, data):
        if self.skip_depth > 0:
            return
        if self.in_title:
            self.title.append(data)
        if self._cur_heading is not None:
            self._cur_heading.append(data)
        if self._cur_a_href is not None:
            self._cur_a_text.append(data)
        if self._cur_cell is not None:
            self._cur_cell.append(data)
        if self._cur_opt is not None:
            self._cur_opt[2].append(data)
        if self._cur_btn is not None:
            self._cur_btn['text'].append(data)
        if self._cur_table is None:
            self.text_parts.append(data)

cookie = _load_cookie()
req_headers = {{'User-Agent': 'VNPTBuilderHarness/0.3'}}
if cookie:
    req_headers['Cookie'] = cookie
for k, v in (extra_headers or {{}}).items():
    req_headers[str(k)] = str(v)

body_bytes = None
if json_data is not None:
    body_bytes = json.dumps(json_data, ensure_ascii=False).encode('utf-8')
    req_headers.setdefault('Content-Type', 'application/json; charset=utf-8')
elif form_data is not None:
    pairs = []
    for k, v in form_data.items():
        if isinstance(v, list):
            for item in v:
                pairs.append((str(k), str(item)))
        elif v is not None:
            pairs.append((str(k), str(v)))
    body_bytes = urllib.parse.urlencode(pairs).encode('utf-8')
    req_headers.setdefault('Content-Type', 'application/x-www-form-urlencoded; charset=utf-8')

class _CookiePreservingRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if same_origin and urllib.parse.urlsplit(req.full_url)[:2] != urllib.parse.urlsplit(newurl)[:2]:
            raise ValueError('cross-origin redirect')
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and cookie:
            new_req.add_unredirected_header('Cookie', cookie)
        return new_req

opener = urllib.request.build_opener(_CookiePreservingRedirect)
req = urllib.request.Request(url, data=body_bytes, headers=req_headers, method=method)

sys.path.insert(0, '/tmp')
try:
    from vh_verifier_probe import record_price_evidence
except ImportError:
    record_price_evidence = None
if record_price_evidence is not None and method != 'GET':
    record_price_evidence(method, url, form_data=body_bytes)

status = 0
final_url = url
ct = ''
raw = b''
try:
    with opener.open(req, timeout=25) as resp:
        status = resp.status
        final_url = resp.geturl()
        ct = resp.headers.get('Content-Type', '')
        raw = resp.read()
except urllib.error.HTTPError as he:
    status = he.code
    final_url = he.geturl()
    ct = he.headers.get('Content-Type', '') if he.headers else ''
    raw = he.read() if he.fp else b''

header_line = f"HTTP {{status}} | {{method}} {{final_url}} | Content-Type: {{ct}} | {{len(raw)}} bytes"
if record_price_evidence is not None and method == 'GET' and 200 <= status < 300 and len(raw) <= 2_000_000:
    if 'json' in ct.lower():
        try:
            record_price_evidence(method, final_url, payload=json.loads(raw))
        except (ValueError, TypeError):
            pass
    elif 'html' in ct.lower():
        try:
            record_price_evidence(method, final_url, html_text=raw.decode('utf-8', errors='replace'))
        except (ValueError, TypeError):
            pass
if save_to:
    dest = pathlib.Path(save_to)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)
    print(header_line)
    print(f"Đã lưu tệp về: {{dest}} ({{len(raw)}} bytes)")
    sys.exit(0 if 200 <= status < 400 else 1)

print(header_line)
ct_low = ct.lower()
if 'json' in ct_low:
    try:
        obj = json.loads(raw.decode('utf-8', errors='replace'))
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    except Exception:
        print(raw.decode('utf-8', errors='replace'))
elif 'html' in ct_low and not raw_html:
    html_str = raw.decode('utf-8', errors='replace')
    p = _CompactHtmlParser()
    p.feed(html_str)
    title = ' '.join(''.join(p.title).split())
    if title:
        print(f"### Title: {{title}}")
    if p.tables:
        print(f"\\n### Bảng dữ liệu ({{len(p.tables)}} bảng):")
        for ti, tbl in enumerate(p.tables[:6], 1):
            th = p.table_headings[ti - 1] if ti - 1 < len(p.table_headings) else ""
            th_lbl = f" [{{th}}]" if th else ""
            print(f"-- Table {{ti}}{{th_lbl}} ({{len(tbl)}} dòng) --")
            for r in tbl[:25]:
                print(" | ".join(r))
            if len(tbl) > 25:
                print(f"... (+{{len(tbl)-25}} dòng nữa — dùng biz_http(save_to='/tmp/page.html') rồi đọc bằng python_exec với html.parser để tính chính xác trên toàn bộ bảng!)")
    if p.forms:
        print(f"\\n### Forms ({{len(p.forms)}} form):")
        for fi, fm in enumerate(p.forms[:12], 1):
            print(f"- Form {{fi}}: {{fm['method']}} action={{fm['action']!r}}")
            for fld in fm['fields']:
                if fld['tag'] == 'select':
                    opts = ', '.join(fld['options'][:15])
                    print(f"    * select name={{fld['name']!r}} options=[{{opts}}]")
                elif fld['tag'] == 'button':
                    print(f"    * button type={{fld['type']}} name={{fld['name']!r}} value={{fld['value']!r}} text={{fld['text']!r}}")
                elif fld['tag'] == 'textarea':
                    print(f"    * textarea name={{fld['name']!r}}")
                else:
                    chk = ' [checked]' if fld.get('checked') else ''
                    print(f"    * input type={{fld['type']}} name={{fld['name']!r}} value={{fld['value']!r}}{{chk}}")
    if p.links:
        seen = set()
        uniq = []
        for lbl, href in p.links:
            key = (lbl, href)
            if key not in seen:
                seen.add(key)
                uniq.append(key)
        print(f"\\n### Links ({{len(uniq)}}):")
        for lbl, href in uniq[:40]:
            print(f"- [{{lbl or href}}]({{href}})")
    # Clean visible text (outside tables to avoid duplicating large table dumps)
    lines = [re.sub(r'[ \\t]+', ' ', ln).strip() for ln in ''.join(p.text_parts).splitlines()]
    clean_text = '\\n'.join(ln for ln in lines if ln)
    if clean_text:
        print("\\n### Nội dung ngoài bảng:")
        print(clean_text[:2500])
else:
    print(raw.decode('utf-8', errors='replace'))

if status >= 400:
    sys.exit(1)
"""
        if _seeds or _period_spec:
            # Reuse the existing authorized session loader. This request path only does bounded GETs.
            # The appended module is executed separately so its future import stays at the top.
            prefix = "cookie = _load_cookie()" if _period_spec else "class _CompactHtmlParser"
            transport = py[:py.index(prefix)] + f"""
import tempfile
scan_module = {{}}
exec({inspect.getsource(mailbox_scan)!r}, scan_module)
origin = scan_module['origin']
session = _load_cookie()
class SameOrigin(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if origin(req.full_url) != origin(newurl):
            raise ValueError('cross-origin redirect')
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if request is not None and session:
            request.add_unredirected_header('Cookie', session)
        return request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({{}}), SameOrigin())
def fetch(target, limit, deadline):
    from time import monotonic
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError('collection deadline')
    headers = {{'Cookie':session}} if session else {{}}
    request = urllib.request.Request(target, method='GET', headers=headers)
    with opener.open(request, timeout=min(2.5, remaining)) as response:
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError('collection response too large')
        return response.geturl(), response.headers.get_content_type(), body
"""
            seconds = max(1.0, timeout_seconds - 1.5)
            if _period_spec:
                transport += f"""
import time
ledger_module, audit_module = {{}}, {{}}
exec({inspect.getsource(period_ledger)!r}, ledger_module)
exec({inspect.getsource(period_scan)!r}, audit_module)
deadline = time.monotonic() + {seconds!r}
def read_table_page(url):
    final, mime, body = fetch(url, 3_000_000, deadline)
    if 'html' not in mime:
        raise ValueError('non HTML source')
    view = _CompactHtmlParser()
    view.feed(body.decode('utf-8'))
    view.close()
    return view, final
try:
    result = audit_module['audit']({_period_spec!r}, read_table_page, scan_module['fold'], ledger_module['reconcile'])
except (ValueError, OSError, KeyError, TimeoutError) as e:
    result = {{'error': type(e).__name__, 'reason': str(e)[:120] if type(e) is ValueError else ''}}
"""
            else:
                transport += f"""
result = scan_module['scan']({_seeds!r}, fetch, tempfile.mkdtemp(prefix='vh-mail-'), {seconds!r})
"""
            transport += "\nprint(json.dumps(result, ensure_ascii=False))"
            py = transport
        program = py.encode("utf-8")
        if _period_spec:
            # Stay below Windows' argument limit when passing this read-only collector to Docker.
            b64 = base64.b64encode(zlib.compress(program)).decode("ascii")
            runner = f"import base64,zlib; exec(zlib.decompress(base64.b64decode('{b64}')).decode())"
        else:
            b64 = base64.b64encode(program).decode("ascii")
            runner = f"import base64; exec(base64.b64decode('{b64}').decode())"
        rc, out, err = await _exec_in_container(
            self._env, f'PYTHONIOENCODING=utf-8 python3 -c "{runner}"',
            timeout_sec=min(40, max(5, int(timeout_seconds))),
        )
        if _seeds or _period_spec:
            return ToolResult(content=out.strip(), is_error=rc != 0 or not out.strip())
        combined = "\n".join(p for p in (out.strip(), err.strip()) if p)
        if reserved_key:
            non_conf, non_conf_reason = self._response_indicates_non_confirmed(combined)
            submitted_payload = form_data if isinstance(form_data, dict) else (json_data if isinstance(json_data, dict) else {})
            already_confirmed_step = any(
                str(submitted_payload.get(ck) or "").strip().lower() in ("1", "true", "yes", "on")
                for ck in ("xac_nhan", "confirm", "confirmed")
            )
            m_4xx_client = re.search(r"\bHTTP\s+(400|405|415|422)\b", combined)
            if rc == 0 and non_conf and non_conf_reason == "preview_or_confirm_step" and not already_confirmed_step:
                # 2-step web confirmation preview: server provably did NOT send/mutate yet!
                # Release reservation so the follow-up `xac_nhan=1` confirmation flows cleanly through biz_http.
                self._action_ledger.release_unsent(reserved_key, reason="confirmation_preview")
                combined += (
                    "\n[BƯỚC XÁC NHẬN 2 BƯỚC] Máy chủ vừa trả về trang xem trước/xác nhận, CHƯA lưu dữ liệu. "
                    "Hãy gửi tiếp bước xác nhận (kèm `xac_nhan=1`) trực tiếp qua `biz_http`."
                )
            elif m_4xx_client:
                # Deterministic client-side format/validation rejection (400/405/415/422):
                # server provably did NOT execute the mutation; release lock so agent can fix format & retry via biz_http.
                code_4xx = m_4xx_client.group(1)
                self._action_ledger.release_unsent(reserved_key, reason=f"http_{code_4xx}_rejected")
                combined += (
                    f"\n[HTTP {code_4xx} TỪ CHỐI ĐỊNH DẠNG/THAM SỐ] Máy chủ chưa lưu dữ liệu. "
                    "Hãy sửa đúng định dạng (VD: dùng `json_data` thay `form_data` nếu 415, hoặc đủ trường bắt buộc nếu 400/422) rồi gửi lại trực tiếp qua `biz_http`."
                )
            elif rc != 0 or non_conf:
                # Transport failed or returned login/error -> stay sent_uncertain (NEVER silently unlock!)
                self._action_ledger.mark_dispatched(
                    reserved_key,
                    uncertain=True,
                    error=non_conf_reason or f"rc={rc}",
                    channel="biz_http",
                )
            else:
                # Dispatched with HTTP 2xx: mark sent_uncertain until explicit GET/outbox readback confirms,
                # which blocks any duplicate send immediately!
                self._action_ledger.mark_dispatched(
                    reserved_key,
                    uncertain=True,
                    channel="biz_http",
                )
        if rc == 0 and mut_sig and not (reserved_key and self._action_ledger.snapshot_summary().get("by_state", {}).get("planned")):
            self._completed_mutations.add(mut_sig)
        if not is_write_method and rc == 0:
            non_conf_get, _ = self._response_indicates_non_confirmed(combined)
            if not non_conf_get:
                low_body = combined.lower()
                low_url = url.lower()
                has_sent_table = any(
                    tok in low_body for tok in ("thư đã gửi", "thư đi", "hộp thư đi", "outbox", "sent_at", "da_luu=1")
                )
                for rec in self._action_ledger.uncertain_records():
                    akey = str(rec.get("action_key") or "")
                    if not akey:
                        continue
                    eid = str(rec.get("entity_id") or "").strip()
                    pid = str(rec.get("parent_id") or "").strip()
                    recip = str(rec.get("recipient") or "").strip().lower()
                    op = str(rec.get("operation") or "").strip().lower()
                    matched = False
                    if eid and (eid.lower() in low_body or eid.lower() in low_url):
                        matched = True
                    elif pid and (pid.lower() in low_body or pid.lower() in low_url):
                        matched = True
                    elif op in ("mail_reply", "mail_send", "send_mail", "email_reply"):
                        if recip and len(recip) >= 4 and recip in low_body:
                            matched = True
                        elif has_sent_table and ("re:" in low_body or "m=" in low_url):
                            matched = True
                    if matched:
                        self._action_ledger.observe(
                            Observation(
                                action_key=akey,
                                observed_id=eid or pid or akey,
                                observed_fields={"readback_url": url},
                                source="biz_http_get",
                            )
                        )
        return ToolResult(
            content=_truncate_output(combined or "(Không có phản hồi HTTP)", self._max_chars),
            is_error=(rc != 0),
        )


class RemoteReadFileTool(BaseTool):
    """Reads a UTF-8 text file inside the container by line range."""

    def __init__(self, environment: Any, *, max_chars: int = 12_000) -> None:
        self._env = environment
        self._max_chars = max_chars

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="read_file",
            description="Đọc tệp văn bản trong container theo khoảng dòng (UTF-8 tiếng Việt).",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Đường dẫn tệp trong container (VD: /app/files/huong_dan.txt)."},
                    "start_line": {"type": "integer", "description": "Dòng bắt đầu (từ 1)."},
                    "end_line": {"type": "integer", "description": "Dòng kết thúc (bao gồm)."},
                },
                "required": ["path"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        path = str(args.get("path", "")).strip()
        start = max(1, int(args.get("start_line") or 1))
        end = int(args.get("end_line") or (start + 199))
        py = (
            "import pathlib, sys\n"
            f"p = pathlib.Path({path!r})\n"
            "if not p.is_file():\n"
            "    print('NOT_FOUND:' + str(p)); sys.exit(2)\n"
            "lines = p.read_text(encoding='utf-8', errors='replace').splitlines()\n"
            f"s = max(1, {start}); e = min(len(lines), {end})\n"
            "print(f'File: {p} (dòng {s}-{e}/{len(lines)})')\n"
            "for i in range(s, e + 1):\n"
            "    print(f'{i}: {lines[i-1]}')\n"
        )
        b64 = base64.b64encode(py.encode("utf-8")).decode("ascii")
        rc, out, err = await _exec_in_container(
            self._env,
            f"PYTHONIOENCODING=utf-8 python3 -c \"import base64; exec(base64.b64decode('{b64}').decode())\"",
            timeout_sec=min(20, max(5, int(timeout_seconds))),
        )
        if rc != 0:
            return ToolResult(content=(out or err or f"Không đọc được `{path}`").strip(), is_error=True)
        return ToolResult(content=_truncate_output(out.strip(), self._max_chars))


class RemoteWriteFileTool(BaseTool):
    """Writes a UTF-8 file inside the container safely via base64."""

    _SCRATCH_NAME_RE = re.compile(r"(?:ghi_chu|quy_che|notes?|draft|scratch|\.bak$|\.tmp$)", re.I)

    def __init__(
        self,
        environment: Any,
        *,
        expected_output_paths: list[str] | None = None,
    ) -> None:
        self._env = environment
        self._expected_output_names: set[str] = {
            Path(str(p).replace("\\", "/")).name.lower()
            for p in (expected_output_paths or [])
            if str(p).strip()
        }
        self._expected_output_paths: set[str] = {
            str(p).replace("\\", "/").strip().lower()
            for p in (expected_output_paths or [])
            if str(p).strip()
        }

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="write_file",
            description="Tạo hoặc ghi đè tệp UTF-8 trong container (tự tạo thư mục cha, VD: /app/output/ket_qua.csv).",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Đường dẫn tệp đích trong container."},
                    "content": {"type": "string", "description": "Nội dung UTF-8 cần ghi."},
                },
                "required": ["path", "content"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        path = str(args.get("path", "")).strip()
        content = str(args.get("content", ""))
        if not path:
            return ToolResult(content="Thiếu `path`.", is_error=True)
        # Runtime Floor Guardrail: protect session/token auth files from accidental overwrite
        if path in ("/app/.session", "/app/.gui_token", "/tmp/.vh_session_backup"):
            return ToolResult(
                content=f"[BỊ CHẶN BỞI GUARDRAIL] Không được ghi đè tệp xác thực hệ thống `{path}`.",
                is_error=True,
            )
        # Block scratch/notes files inside /app/output unless explicitly requested by the task!
        norm_p = path.replace("\\", "/")
        if norm_p.startswith("/app/output/") or norm_p.startswith("output/"):
            fname = Path(norm_p).name.lower()
            explicit = (norm_p.lower() in self._expected_output_paths) or (fname in self._expected_output_names)
            if not explicit and self._SCRATCH_NAME_RE.search(fname):
                return ToolResult(
                    content=(
                        f"[INVALID_OUTPUT · CHẶN TỆP NHÁP TRONG /app/output] `{path}` là tệp ghi chú/nháp "
                        "không nằm trong yêu cầu đầu ra. Hãy ghi tệp nháp vào `/tmp/...` để tránh trượt cổng `khong_tac_dong_phu`!"
                    ),
                    is_error=True,
                )
        b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
        py = (
            "import base64, pathlib\n"
            f"p = pathlib.Path({path!r})\n"
            "p.parent.mkdir(parents=True, exist_ok=True)\n"
            f"raw = base64.b64decode({b64!r})\n"
            "p.write_bytes(raw)\n"
            "print(f'Đã ghi {p} ({len(raw)} bytes)')\n"
        )
        pb64 = base64.b64encode(py.encode("utf-8")).decode("ascii")
        rc, out, err = await _exec_in_container(
            self._env,
            f"PYTHONIOENCODING=utf-8 python3 -c \"import base64; exec(base64.b64decode('{pb64}').decode())\"",
            timeout_sec=20,
        )
        if rc != 0:
            return ToolResult(content=(out or err or f"Lỗi ghi `{path}`").strip(), is_error=True)
        return ToolResult(content=out.strip())


_IMAGE_FILE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"})
_NON_VISUAL_TEXT_EXTENSIONS = frozenset(
    {
        ".csv",
        ".tsv",
        ".txt",
        ".json",
        ".jsonl",
        ".xlsx",
        ".xlsm",
        ".md",
        ".html",
        ".htm",
        ".xml",
        ".yaml",
        ".yml",
        ".log",
        ".py",
    }
)
_BINARY_SIGNATURES = (
    "\x89PNG",
    "PNG\r\n\x1a\n",
    "PNG\n\x1a\n",
    "\x00\x00\x00",
    "\xff\xd8\xff",
    "GIF87a",
    "GIF89a",
)


def _looks_like_binary_text(text: str) -> bool:
    """Detect raw binary/image bytes decoded as text so they never leak into history."""
    if not text:
        return False
    head = text[:2048]
    if any(sig in head for sig in _BINARY_SIGNATURES):
        return True
    if "PNG" in head[:32] and "\x1a" in head[:32] and "IHDR" in head[:64]:
        return True
    if head.count("\x00") >= 4:
        return True
    bad_chars = sum(
        1
        for ch in head
        if (ord(ch) < 32 and ch not in ("\t", "\n", "\r", "\x0c")) or ch == "\ufffd"
    )
    return len(head) >= 64 and (bad_chars / len(head)) >= 0.15


class RemoteInspectDocumentTool(BaseTool):
    """Reads PDF/DOCX/XLSX/CSV/HTML inside the container + auto-renders scanned PDF pages + V Flash offload."""

    def __init__(
        self,
        environment: Any,
        *,
        router: ThreeTierRouter | None = None,
        max_inline_chars: int = 12_000,
        max_image_dim: int = 1280,
        jpeg_quality: int = 84,
    ) -> None:
        self._env = environment
        self._router = router
        self._max_inline_chars = max_inline_chars
        self._max_image_dim = max_image_dim
        self._jpeg_quality = jpeg_quality

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="inspect_document",
            description=(
                "Đọc tài liệu PDF, XLSX, DOCX, HTML, CSV trong container (KHÔNG dùng cho ảnh PNG/JPG — hãy dùng `doc_ocr`, `doc_table`, `view_image`, hoặc `batch_vision_read`). "
                "Tự động phát hiện trang PDF scan (ít chữ < 40 ký tự) và render ảnh gửi thẳng vào Vision! "
                "Truyền `question` cho tài liệu dài để offload đọc nhanh qua V Flash (128K), hoặc `page_range` (VD: '1-3') để đọc từng phần PDF."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Đường dẫn tệp trong container (VD: /app/files/quy_che.pdf)."},
                    "question": {"type": "string", "description": "Câu hỏi trích xuất cụ thể (tùy chọn)."},
                    "page_range": {"type": "string", "description": "Khoảng trang PDF cần đọc, VD: '1-3' hoặc '4' (tùy chọn)."},
                },
                "required": ["path"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        path = str(args.get("path", "")).strip()
        question = str(args.get("question") or "").strip()
        page_range = str(args.get("page_range") or "").strip()
        if not path:
            return ToolResult(content="Thiếu `path`.", is_error=True)
        ext = Path(path).suffix.lower()
        if ext in _IMAGE_FILE_EXTENSIONS:
            return ToolResult(
                content=(
                    f"[KHÔNG HỖ TRỢ TỆP ẢNH TRONG `inspect_document`] `{path}` là tệp hình ảnh ({ext}), "
                    "không được giải mã ảnh nhị phân thành văn bản. Hãy dùng `doc_ocr`, `doc_table`, "
                    "`view_image`, hoặc `batch_vision_read` để đọc ảnh này."
                ),
                is_error=True,
            )

        py = f"""
import base64, json, pathlib, subprocess, sys, tempfile, zipfile, xml.etree.ElementTree as ET

p = pathlib.Path({path!r})
page_range = {page_range!r}
if not p.is_file():
    print(json.dumps({{"error": "NOT_FOUND:" + str(p)}}))
    sys.exit(2)

def _parse_pages(spec, total):
    if not spec:
        return list(range(1, total + 1))
    out = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            for x in range(max(1, int(a)), min(total, int(b)) + 1):
                out.append(x)
        elif part.isdigit():
            x = int(part)
            if 1 <= x <= total:
                out.append(x)
    return sorted(set(out)) or list(range(1, total + 1))

suf = p.suffix.lower()
images_out = []
text = ""

if suf == ".pdf":
    pages_text = []
    scan_pages = []
    total_pages = 0
    used_mupdf = False
    try:
        import pymupdf
        used_mupdf = True
        with pymupdf.open(p) as doc:
            total_pages = len(doc)
            target_pages = _parse_pages(page_range, total_pages)
            for pn in target_pages:
                pg = doc[pn - 1]
                pt = (pg.get_text("text") or "").strip()
                pages_text.append(f"## Trang {{pn}}/{{total_pages}}\\n" + (pt or "(Trang dạng ảnh scan)"))
                if len("".join(pt.split())) < 40:
                    scan_pages.append(pn)
                    if len(images_out) < 12:
                        pix = pg.get_pixmap(dpi=115)
                        images_out.append({{"page": pn, "b64": base64.b64encode(pix.tobytes("png")).decode("ascii")}})
    except Exception:
        used_mupdf = False

    if not used_mupdf:
        try:
            import pypdf
            rd = pypdf.PdfReader(str(p))
            total_pages = len(rd.pages)
            target_pages = _parse_pages(page_range, total_pages)
            for pn in target_pages:
                pt = (rd.pages[pn - 1].extract_text() or "").strip()
                pages_text.append(f"## Trang {{pn}}/{{total_pages}}\\n" + (pt or "(Trang dạng ảnh scan)"))
                if len("".join(pt.split())) < 40:
                    scan_pages.append(pn)
        except Exception:
            r = subprocess.run(["pdftotext", "-layout", str(p), "-"], capture_output=True, text=True, check=True)
            pt = (r.stdout or "").strip()
            raw_pages = pt.split("\\x0c") if "\\x0c" in pt else [pt]
            total_pages = len(raw_pages)
            try:
                info_res = subprocess.run(["pdfinfo", str(p)], capture_output=True, text=True)
                page_vals = [
                    int(ln.split(":", 1)[1].strip())
                    for ln in (info_res.stdout or "").splitlines()
                    if ln.lower().startswith("pages:") and ln.split(":", 1)[1].strip().isdigit()
                ]
                if page_vals:
                    total_pages = max(total_pages, page_vals[-1])
            except Exception:
                pass
            target_pages = _parse_pages(page_range, max(1, total_pages))
            for pn in target_pages:
                p_txt = raw_pages[pn - 1].strip() if pn - 1 < len(raw_pages) else ""
                pages_text.append(f"## Trang {{pn}}/{{total_pages}}\\n" + (p_txt or "(Trang dạng ảnh scan)"))
                if len("".join(p_txt.split())) < 40:
                    scan_pages.append(pn)

        # Render up to 12 scanned pages using pdftoppm when pymupdf is absent
        for pn in scan_pages[:12]:
            with tempfile.TemporaryDirectory() as td:
                prefix = str(pathlib.Path(td) / "pg")
                subprocess.run(["pdftoppm", "-png", "-r", "115", "-f", str(pn), "-l", str(pn), str(p), prefix], capture_output=True)
                pngs = sorted(pathlib.Path(td).glob("pg*.png"))
                if pngs:
                    images_out.append({{"page": pn, "b64": base64.b64encode(pngs[0].read_bytes()).decode("ascii")}})

    text = "\\n\\n".join(pages_text).strip()
elif suf in (".xlsx", ".xlsm"):
    sys.path.insert(0, "/tmp")
    try:
        import vh_xlsx
        text = vh_xlsx.format_xlsx_preview(p, max_rows_per_sheet=80)
    except Exception:
        try:
            import openpyxl
            wb = openpyxl.load_workbook(p, data_only=True, read_only=True)
            lines = []
            for name in wb.sheetnames:
                ws = wb[name]
                lines.append(f"## Sheet: {{name}}")
                for idx, row in enumerate(ws.iter_rows(values_only=True), 1):
                    if idx > 80:
                        lines.append("... (còn thêm dòng)")
                        break
                    vals = ["" if v is None else str(v) for v in row]
                    if any(vals):
                        lines.append(" | ".join(vals))
            wb.close()
            text = "\\n".join(lines)
        except Exception as xl_err:
            # Inline minimal stdlib fallback
            with zipfile.ZipFile(p) as z:
                ss = []
                if "xl/sharedStrings.xml" in z.namelist():
                    sr = ET.fromstring(z.read("xl/sharedStrings.xml"))
                    ss = ["".join(t.text or "" for t in si.iter() if t.tag.endswith("}}t")) for si in sr if si.tag.endswith("}}si")]
                out_l = []
                for nm in sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")):
                    out_l.append(f"## {{nm}}")
                    rt = ET.fromstring(z.read(nm))
                    for row in rt.iter():
                        if row.tag.endswith("}}row"):
                            vals = []
                            for c in row:
                                if not c.tag.endswith("}}c"): continue
                                t_a = c.attrib.get("t", "")
                                v_el = next((ch for ch in c if ch.tag.endswith("}}v")), None)
                                is_el = next((ch for ch in c if ch.tag.endswith("}}is")), None)
                                if t_a == "s" and v_el is not None and v_el.text:
                                    idx_s = int(v_el.text)
                                    vals.append(ss[idx_s] if idx_s < len(ss) else "")
                                elif is_el is not None:
                                    vals.append("".join(x.text or "" for x in is_el.iter() if x.tag.endswith("}}t")))
                                elif v_el is not None and v_el.text:
                                    vals.append(v_el.text)
                                else:
                                    vals.append("")
                            if any(vals):
                                out_l.append(" | ".join(vals))
                text = "\\n".join(out_l[:200]) or f"(Lỗi đọc xlsx: {{xl_err}})"
elif suf == ".docx":
    with zipfile.ZipFile(p) as z:
        root = ET.fromstring(z.read("word/document.xml"))
        texts = [el.text for el in root.iter() if el.tag.endswith("}}t") and el.text]
        text = " ".join(texts)
else:
    raw_head = p.read_bytes()[:2048]
    is_bin = (
        raw_head.startswith((b"\\x89PNG", b"\\xff\\xd8\\xff", b"GIF87a", b"GIF89a", b"RIFF", b"BM", b"II*\\x00", b"MM\\x00*"))
        or raw_head.count(b"\\x00") >= 4
    )
    if is_bin:
        print(json.dumps({{"error": "BINARY_FILE:" + str(p)}}, ensure_ascii=False))
        sys.exit(0)
    text = p.read_text(encoding="utf-8", errors="replace")

print(json.dumps({{"text": text, "images": images_out, "total_pages": total_pages if suf == ".pdf" else 0, "scan_pages": scan_pages if suf == ".pdf" else [], "selected_pages": target_pages if suf == ".pdf" else []}}, ensure_ascii=False))
"""
        b64 = base64.b64encode(py.encode("utf-8")).decode("ascii")
        rc, out, err = await _exec_in_container(
            self._env,
            f"PYTHONIOENCODING=utf-8 python3 -c \"import base64; exec(base64.b64decode('{b64}').decode())\"",
            timeout_sec=min(45, max(5, int(timeout_seconds))),
        )
        if rc != 0:
            return ToolResult(content=(out or err or f"Lỗi đọc `{path}`").strip(), is_error=True)

        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        try:
            payload = json.loads(lines[-1])
        except Exception:
            if _looks_like_binary_text(out):
                return ToolResult(
                    content=(
                        f"[BỊ CHẶN DỮ LIỆU NHỊ PHÂN] `{path}` chứa dữ liệu nhị phân/hình ảnh thô. "
                        "Hãy dùng `doc_ocr`, `doc_table`, `view_image`, hoặc `batch_vision_read`."
                    ),
                    is_error=True,
                )
            return ToolResult(content=_truncate_output(out.strip(), self._max_inline_chars))

        if payload.get("error"):
            err_msg = str(payload["error"])
            if err_msg.startswith("BINARY_FILE:"):
                return ToolResult(
                    content=(
                        f"[BỊ CHẶN DỮ LIỆU NHỊ PHÂN] `{path}` là tệp nhị phân/hình ảnh thô, không thể đọc như văn bản. "
                        "Hãy dùng `doc_ocr`, `doc_table`, `view_image`, hoặc `batch_vision_read`."
                    ),
                    is_error=True,
                )
            return ToolResult(content=err_msg, is_error=True)

        text = str(payload.get("text") or "").strip()
        if _looks_like_binary_text(text):
            return ToolResult(
                content=(
                    f"[BỊ CHẶN DỮ LIỆU NHỊ PHÂN] Nội dung trích từ `{path}` chứa dữ liệu nhị phân/hình ảnh thô, "
                    "không thể giải mã như văn bản. Hãy dùng `doc_ocr`, `doc_table`, `view_image`, hoặc `batch_vision_read`."
                ),
                is_error=True,
            )
        total_pages = int(payload.get("total_pages") or 0)
        scan_pages = list(payload.get("scan_pages") or [])
        all_rendered: list[tuple[int, ImageAttachment]] = []
        decode_errors: list[str] = []
        for item in payload.get("images") or []:
            try:
                raw_png = base64.b64decode(item["b64"])
                att = encode_image_bytes(
                    raw_png,
                    label=f"{path.split('/')[-1]}_p{item.get('page', 1)}",
                    max_dim=self._max_image_dim,
                    jpeg_quality=self._jpeg_quality,
                )
                all_rendered.append((int(item.get("page", 1)), att))
            except Exception as exc:
                decode_errors.append(f"page {item.get('page', '?')}: {exc}")
                logger.warning("Failed to encode rendered PDF page: %s", exc)

        rendered_page_nums = {pn for pn, _ in all_rendered}
        selected_pages = set(payload.get("selected_pages", range(1, total_pages + 1)))
        text_page_nums = selected_pages - set(scan_pages)
        pages_read_set: set[int] = set(text_page_nums) | {pn for pn, _ in all_rendered[:2]}

        attached_images: list[ImageAttachment] = [att for _, att in all_rendered[:2]]
        extra_rendered = all_rendered[2:]
        if extra_rendered and self._router is not None:
            extra_notes: list[str] = []
            for i in range(0, len(extra_rendered), 4):
                chunk = extra_rendered[i : i + 4]
                page_nums = [str(pn) for pn, _ in chunk]
                imgs = [att for _, att in chunk]
                q_prompt = (
                    f"Đây là các trang scan tiếp theo (trang {', '.join(page_nums)}) của tài liệu `{path}`."
                    + (f" Câu hỏi/mục tiêu: {question}" if question else " Hãy đọc toàn bộ nội dung văn bản, bảng biểu, con số và điều khoản trên từng trang.")
                )
                try:
                    ans = await self._router.offload_flash(
                        instruction=q_prompt,
                        content="",
                        images=imgs,
                        max_tokens=2048,
                    )
                    extra_notes.append(f"### Nội dung V Flash đọc trang {', '.join(page_nums)}\n{ans}")
                    for pn, _ in chunk:
                        pages_read_set.add(pn)
                except Exception as exc:
                    decode_errors.append(f"flash_pages_{','.join(page_nums)}: {exc}")
                    logger.warning("Flash extra-page offload failed (%s).", exc)
            if extra_notes:
                text = (text + "\n\n" + "\n\n".join(extra_notes)).strip()
        elif extra_rendered:
            rem_pages = [str(pn) for pn, _ in extra_rendered]
            text += f"\n\n[Lưu ý: còn trang scan {', '.join(rem_pages)} chưa đính kèm trực tiếp; dùng `page_range` hoặc `batch_vision_read` để đọc.]"

        unread_pages = sorted(set(range(1, total_pages + 1)) - pages_read_set) if total_pages else []
        truncated_pages = [pn for pn in scan_pages if pn not in rendered_page_nums]

        if question and self._router is not None and len(text) > self._max_inline_chars and not attached_images and not unread_pages:
            try:
                ans = await self._router.offload_flash(
                    instruction=f"Tài liệu `{path}`. Trả lời/trích xuất chính xác: {question}",
                    content=text,
                )
                return ToolResult(content=f"[V Flash 128K trích xuất từ `{path}`]\n{ans}")
            except Exception as exc:
                logger.warning("Flash offload failed (%s); returning truncated text.", exc)

        coverage_footer = ""
        if total_pages:
            cov_obj = {
                "total_pages": total_pages,
                "pages_read": sorted(pages_read_set),
                "pages_unread": unread_pages,
                "truncated_pages": truncated_pages,
                "decode_errors": decode_errors,
            }
            coverage_footer = "\n\n[COVERAGE REPORT]\n" + json.dumps(cov_obj, ensure_ascii=False)
            if unread_pages:
                coverage_footer += (
                    f"\n⚠️ CHƯA ĐỌC ĐỦ TÀI LIỆU: Còn trang {unread_pages} chưa được đọc. "
                    f"Nếu cần đầy đủ quy chế/phụ lục, hãy gọi `inspect_document` với `page_range='{unread_pages[0]}-{unread_pages[-1]}'` hoặc `batch_vision_read`."
                )

        header = f"Document: {path}"
        if total_pages:
            header += f" ({total_pages} trang)"
        if attached_images:
            header += f" (đã render {len(all_rendered)} trang scan, đính kèm {len(attached_images)} ảnh đầu vào Vision)"
        max_body = max(1000, self._max_inline_chars - len(coverage_footer))
        return ToolResult(
            content=f"{header}\n{_truncate_output(text, max_body)}{coverage_footer}",
            images=attached_images,
        )


class RemoteViewImageTool(BaseTool):
    """Fetches an image from inside the container, resizes with Pillow on host, and attaches for Vision."""

    def __init__(self, environment: Any, *, max_image_dim: int = 1280, jpeg_quality: int = 82) -> None:
        self._env = environment
        self._max_dim = max_image_dim
        self._quality = jpeg_quality

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="view_image",
            description=(
                "Đọc một tệp hình ảnh (PNG/JPG/WebP) trong container (ví dụ hóa đơn `/app/files/hoa_don/...`, "
                "biên bản viết tay...) và gửi vào kênh Vision của mô hình VNPT AI. "
                "Có thể truyền `region: [x1, y1, x2, y2]` để phóng to 1.5x vùng bảng/chữ viết tay bị nhỏ."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Đường dẫn tệp ảnh trong container."},
                    "note": {"type": "string", "description": "Thông tin cần đọc từ ảnh."},
                    "region": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 4,
                        "maxItems": 4,
                        "description": "Tùy chọn [x1, y1, x2, y2] theo pixel ảnh gốc để crop & phóng to vùng chữ nhỏ.",
                    },
                },
                "required": ["path"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        path = str(args.get("path", "")).strip()
        if not path:
            return ToolResult(content="Thiếu `path`.", is_error=True)
        py = (
            "import base64, pathlib, sys\n"
            f"p = pathlib.Path({path!r})\n"
            "if not p.is_file(): print('NOT_FOUND:' + str(p)); sys.exit(2)\n"
            "print(base64.b64encode(p.read_bytes()).decode('ascii'))\n"
        )
        b64 = base64.b64encode(py.encode("utf-8")).decode("ascii")
        rc, out, err = await _exec_in_container(
            self._env,
            f"python3 -c \"import base64; exec(base64.b64decode('{b64}').decode())\"",
            timeout_sec=min(45, max(5, int(timeout_seconds))),
        )
        if rc != 0:
            return ToolResult(content=(out or err or f"Không tìm thấy ảnh `{path}`").strip(), is_error=True)
        region = args.get("region")
        try:
            raw_bytes = base64.b64decode(out.strip())
            if isinstance(region, (list, tuple)) and len(region) == 4:
                x1, y1, x2, y2 = (int(region[0]), int(region[1]), int(region[2]), int(region[3]))
                att = crop_zoom_region(
                    raw_bytes,
                    x1,
                    y1,
                    x2,
                    y2,
                    upscale=1.5,
                    max_dim=self._max_dim,
                    label=path.split("/")[-1],
                    jpeg_quality=self._quality,
                )
            else:
                att = encode_image_bytes(
                    raw_bytes,
                    label=path.split("/")[-1],
                    max_dim=self._max_dim,
                    jpeg_quality=self._quality,
                )
        except Exception as exc:
            return ToolResult(content=f"Lỗi giải mã ảnh `{path}`: {exc}", is_error=True)

        note = str(args.get("note") or "")
        zoom_tag = f" [zoom {region}]" if isinstance(region, (list, tuple)) and len(region) == 4 else ""
        info = f"Đã tải ảnh `{path}`{zoom_tag} ({att.width}x{att.height}, {att.mime_type})."
        if note:
            info += f" Mục tiêu đọc: {note}"
        return ToolResult(content=info, images=[att])


class RemoteBatchVisionTool(BaseTool):
    """Fan-out batch image / scanned-PDF reader powered by V Flash (35B · 128K · Vision).

    Inspired by `revfactory/harness` code-driven fan-out + traceable coverage (`completed/requested`, `missing`):
    Reads up to 40 images/PDFs in a single turn by chunking 4 images per V Flash call, slashing 30-turn
    image-heavy tasks down to fewer turns. Flash shares the task's rate limits.
    """

    def __init__(
        self,
        environment: Any,
        *,
        router: ThreeTierRouter | None = None,
        max_image_dim: int = 1280,
        jpeg_quality: int = 80,
        chunk_size: int = 4,
        state=None,
        table_preview: bool = False,
        pdf_sheets: bool = False,
    ) -> None:
        self._state = state
        self._read_pages = {}
        self._env = environment
        self._router = router
        self._max_dim = max_image_dim
        self._quality = jpeg_quality
        self._chunk_size = max(1, min(6, chunk_size))
        self._table_preview = table_preview
        self._pdf_sheets = pdf_sheets

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="batch_vision_read",
            description=(
                "Đọc HÀNG LOẠT nhiều tệp ảnh (PNG/JPG/WebP) hoặc PDF scan trong 1 lượt duy nhất bằng V Flash (128K Vision). "
                "LUÔN ưu tiên dùng `batch_vision_read` thay vì gọi `view_image` từng ảnh một khi có từ 3 ảnh/chứng từ trở lên! "
                "Nhận danh sách đường dẫn tệp, thư mục, hoặc mẫu glob (VD: `['/app/files/hoa_don']` hoặc `['/app/files/*.png']`) "
                "và câu hỏi trích xuất cụ thể; trả về dữ liệu từng tệp kèm báo cáo độ phủ (`coverage` & `missing`)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Danh sách đường dẫn tệp ảnh/PDF, thư mục hoặc glob pattern trong container.",
                    },
                    "question": {
                        "type": "string",
                        "description": "Yêu cầu trích xuất chính xác cần đọc từ từng ảnh (VD: mã hóa đơn, ngày, tên hàng, tổng tiền số nguyên).",
                    },
                    "max_files": {
                        "type": "integer",
                        "description": "Số item tối đa xử lý trong 1 lần gọi (mặc định 40, tối đa 80 để tránh tràn RAM).",
                    },
                    "table_layout": {
                        "type": "string", "enum": ["auto", "full"],
                        "description": "auto: kèm ô phóng to nếu có lưới phù hợp; full: giữ ảnh nguyên trang ở độ phân giải đầy đủ.",
                    },
                },
                "required": ["paths", "question"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 90.0) -> ToolResult:
        raw_paths = args.get("paths") or []
        if isinstance(raw_paths, str):
            raw_paths = [raw_paths]
        question = str(args.get("question") or "").strip()
        if not raw_paths or not question:
            return ToolResult(content="Thiếu tham số `paths` hoặc `question`.", is_error=True)
        max_files = max(1, min(80, int(args.get("max_files") or (80 if self._pdf_sheets else 40))))

        py = f"""
import base64, glob, json, pathlib, subprocess, tempfile

IMG_EXT = {{".png", ".jpg", ".jpeg", ".webp", ".bmp"}}
NON_VISUAL_EXT = {sorted(_NON_VISUAL_TEXT_EXTENSIONS)!r}
raw_paths = {list(raw_paths)!r}
max_files = {max_files!r}
resolved = []
seen = set()
missing = []
skipped_non_visual = []

for rp in raw_paths:
    rp = str(rp).strip()
    if not rp:
        continue
    p = pathlib.Path(rp)
    if any(ch in rp for ch in "*?["):
        matches = sorted(glob.glob(rp, recursive=True))
        if not matches:
            missing.append({{"path": rp, "reason": "glob_no_match"}})
        for m in matches:
            mp = pathlib.Path(m)
            if mp.is_file() and str(mp) not in seen:
                seen.add(str(mp)); resolved.append(mp)
    elif p.is_dir():
        found = sorted(f for f in p.rglob("*") if f.is_file() and (f.suffix.lower() in IMG_EXT or f.suffix.lower() == ".pdf"))
        if not found:
            missing.append({{"path": rp, "reason": "empty_dir"}})
        for f in found:
            if str(f) not in seen:
                seen.add(str(f)); resolved.append(f)
    elif p.is_file():
        if str(p) not in seen:
            seen.add(str(p)); resolved.append(p)
    else:
        missing.append({{"path": rp, "reason": "not_found"}})

items = []
pdf_pages_info = []
truncated_items = []
for fp in resolved:
    suf = fp.suffix.lower()
    if suf in NON_VISUAL_EXT:
        skipped_non_visual.append({{
            "path": str(fp),
            "ext": suf,
            "note": "Tệp văn bản/bảng tính không cần Vision — hãy đọc bằng CPU (`python_exec`/`read_file`).",
        }})
        continue
    if len(items) >= max_files:
        truncated_items.append(str(fp))
        continue
    remaining_slots = max_files - len(items)
    try:
        if suf in IMG_EXT:
            items.append({{"label": str(fp), "b64": base64.b64encode(fp.read_bytes()).decode("ascii")}})
        elif suf == ".pdf":
            rendered = False
            max_pdf_pages = min(15, remaining_slots)
            try:
                import pymupdf
                with pymupdf.open(fp) as doc:
                    n_pages = len(doc)
                    take_n = min(max_pdf_pages, n_pages)
                    for pi in range(take_n):
                        pix = doc[pi].get_pixmap(dpi=115)
                        items.append({{"label": f"{{fp}}#page{{pi+1}}", "b64": base64.b64encode(pix.tobytes("png")).decode("ascii")}})
                    skipped = list(range(take_n + 1, n_pages + 1)) if take_n < n_pages else []
                    pdf_pages_info.append({{"path": str(fp), "rendered": take_n, "total": n_pages, "unread_pages": skipped}})
                    if skipped:
                        truncated_items.append(f"{{fp}}#pages{{skipped[0]}}-{{skipped[-1]}}")
                    rendered = True
            except Exception:
                rendered = False
            if not rendered:
                with tempfile.TemporaryDirectory() as td:
                    pref = str(pathlib.Path(td) / "pg")
                    n_pages = 0
                    try:
                        ir = subprocess.run(["pdfinfo", str(fp)], capture_output=True, text=True)
                        pvals = [int(ln.split(":", 1)[1].strip()) for ln in (ir.stdout or "").splitlines() if ln.lower().startswith("pages:") and ln.split(":", 1)[1].strip().isdigit()]
                        if pvals: n_pages = pvals[-1]
                    except Exception:
                        pass
                    subprocess.run(["pdftoppm", "-png", "-r", "115", "-f", "1", "-l", str(max_pdf_pages), str(fp), pref], capture_output=True)
                    pngs = sorted(pathlib.Path(td).glob("pg*.png"))
                    for pi, png in enumerate(pngs, 1):
                        items.append({{"label": f"{{fp}}#page{{pi}}", "b64": base64.b64encode(png.read_bytes()).decode("ascii")}})
                    tot = max(n_pages, len(pngs))
                    skipped = list(range(len(pngs) + 1, tot + 1)) if len(pngs) < tot else []
                    pdf_pages_info.append({{"path": str(fp), "rendered": len(pngs), "total": tot, "unread_pages": skipped}})
                    if skipped:
                        truncated_items.append(f"{{fp}}#pages{{skipped[0]}}-{{skipped[-1]}}")
                    if not pngs:
                        missing.append({{"path": str(fp), "reason": "pdf_render_failed"}})
        else:
            missing.append({{"path": str(fp), "reason": f"unsupported_ext:{{suf}}"}})
    except Exception as exc:
        missing.append({{"path": str(fp), "reason": str(exc)[:120]}})

print(json.dumps({{"items": items, "missing": missing, "skipped_non_visual": skipped_non_visual, "truncated": len(truncated_items), "truncated_items": truncated_items, "total_found": len(resolved), "pdf_pages_info": pdf_pages_info}}, ensure_ascii=False))
"""
        b64 = base64.b64encode(py.encode("utf-8")).decode("ascii")
        rc, out, err = await _exec_in_container(
            self._env,
            f"PYTHONIOENCODING=utf-8 python3 -c \"import base64; exec(base64.b64decode('{b64}').decode())\"",
            timeout_sec=min(60, max(5, int(timeout_seconds))),
        )
        if rc != 0:
            return ToolResult(content=f"Lỗi thu thập ảnh trong container: {(out or err).strip()[:800]}", is_error=True)

        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        try:
            payload = json.loads(lines[-1])
        except Exception as exc:
            return ToolResult(content=f"Lỗi parse kết quả `batch_vision_read`: {exc}", is_error=True)

        raw_items = payload.get("items") or []
        missing = list(payload.get("missing") or [])
        skipped_non_visual = list(payload.get("skipped_non_visual") or [])
        truncated = int(payload.get("truncated") or 0)
        truncated_items = list(payload.get("truncated_items") or [])
        pdf_pages_info = list(payload.get("pdf_pages_info") or [])
        if not raw_items:
            skip_note = ""
            if skipped_non_visual:
                skip_note = (
                    f", skipped_non_visual={json.dumps(skipped_non_visual, ensure_ascii=False)}. "
                    "Hãy đọc các tệp văn bản/bảng tính này trực tiếp bằng CPU (`python_exec` hoặc `read_file`)."
                )
            return ToolResult(
                content=f"Không tìm thấy ảnh hợp lệ nào (missing={json.dumps(missing, ensure_ascii=False)}{skip_note}).",
                is_error=True,
            )

        attachments: list[tuple[str, ImageAttachment]] = []
        image_digests = {}
        decode_errors: list[str] = []
        prepared_tables = set()
        for it in raw_items:
            lbl = str(it.get("label", "image"))
            try:
                raw = base64.b64decode(it["b64"])
                att = None
                if self._table_preview and args.get("table_layout", "auto") != "full":
                    try:
                        att = await asyncio.to_thread(batch_table_view, raw, lbl, self._max_dim)
                    except Exception:
                        logger.debug("Using the source image after table detection failed", exc_info=True)
                if att is not None:
                    prepared_tables.add(lbl)
                else:
                    att = encode_image_bytes(raw, label=lbl, max_dim=self._max_dim, jpeg_quality=self._quality)
                image_digests[lbl] = hashlib.sha256(it["b64"].encode()).digest() if self._state else lbl
                attachments.append((lbl, att))
            except Exception as exc:
                decode_errors.append(f"{lbl}:{exc}")
                missing.append({"path": lbl, "reason": f"decode_error:{exc}"})

        if self._router is None:
            # Fallback without router: attach up to 2 images directly
            direct = [att for _, att in attachments[:2]]
            return ToolResult(
                content=f"Đã tải {len(direct)}/{len(attachments)} ảnh (chưa cấu hình V Flash router).",
                images=direct,
            )

        aliases = {}
        page_keys = {}
        unique = []
        cached_lines = []
        cached_paths = set()
        for label, att in attachments:
            key = (image_digests[label], question, label in prepared_tables)
            if key in self._read_pages:
                prior, answer = self._read_pages[key]
                cached_lines.append(f"{label} (đã đọc như {prior}): {answer}")
                cached_paths.add(label)
            elif key in aliases:
                aliases[key].append(label)
            else:
                aliases[key] = [label]
                page_keys[label] = key
                unique.append((label, att))
        if self._state:
            self._state.counters["vision_reused"] += len(attachments) - len(unique)
            self._state.counters["vision_table_prepared"] += sum(label in prepared_tables for label, _ in unique)
            if self._state.remaining <= self._state.guard.reserve and unique:
                return ToolResult("Đã vào thời gian hoàn thiện. Chỉ kiểm tra vùng thiếu bằng doc_crop.", is_error=True)
        if self._pdf_sheets:
            bundles = await asyncio.to_thread(group_short_pdf_pages, unique, self._max_dim)
            if self._state:
                self._state.counters["vision_pdf_sheets"] += sum(len(labels) > 1 for labels, _ in bundles)
        else:
            bundles = [([label], attachment) for label, attachment in unique]
        chunks = [bundles[i : i + self._chunk_size] for i in range(0, len(bundles), self._chunk_size)]
        sem = asyncio.Semaphore(1)
        chunk_outputs: list[str] = [""] * len(chunks)
        completed_count = len(cached_paths)
        completed_paths: set[str] = cached_paths

        async def _run_chunk(idx: int, batch: list[tuple[list[str], ImageAttachment]]) -> None:
            nonlocal completed_count
            labels = [lbl for sources, _ in batch for lbl in sources]
            imgs = [att for _, att in batch]
            label_list = "\n".join(
                f"{i}. {sources[0]}" + (f" đến {sources[-1].rsplit('#', 1)[-1]} trong cùng PDF" if len(sources) > 1 else "")
                for i, (sources, _) in enumerate(batch, 1)
            )
            instr = (
                f"Bạn nhận được {len(imgs)} hình ảnh theo đúng thứ tự sau:\n{label_list}\n\n"
                f"Nhiệm vụ trích xuất cho TỪNG ảnh: {question}\n"
                "Hãy trình bày kết quả rõ ràng theo từng mục đúng tên tệp ở trên, giữ nguyên chính xác mọi con số, mã số, "
                "ngày tháng và dấu tiếng Việt. Nếu chữ nào bị mờ/không thấy, ghi rõ `KHÔNG RÕ`, tuyệt đối không bịa số."
            )
            if prepared_tables.intersection(labels):
                instr += (
                    "\nẢnh có hai vùng gồm nguyên trang bên trái và ô bảng phóng to bên phải. "
                    "Đọc các trường cùng hàng theo nhãn R/C. Dùng nguyên trang cho thông tin ngoài bảng."
                )
            if len(labels) > len(imgs):
                instr += (
                    "\nẢnh có nhiều nhãn PAGE chứa các trang liên tiếp của một PDF. "
                    "Đọc cả các trang trong mỗi ảnh và dẫn số trang cho dữ liệu trích xuất."
                )
            async with sem:
                try:
                    ans = await self._router.offload_flash(
                        instruction=instr,
                        content="",
                        images=imgs,
                        max_tokens=3000 if len(labels) > len(imgs) else 2048,
                    )
                    if not ans.strip():
                        raise ValueError("empty extraction")
                    extra = []
                    for label in labels:
                        group = aliases[page_keys[label]]
                        completed_paths.update(group)
                        completed_count += len(group)
                        extra.extend(f"{dupe} trùng nội dung {label}" for dupe in group[1:])
                        if len(labels) == 1 and len(self._read_pages) < 128:
                            self._read_pages[page_keys[label]] = (label, ans)
                    chunk_outputs[idx] = f"### Nhóm {idx + 1} ({len(imgs)} ảnh)\n{ans}\n" + "\n".join(extra)
                except Exception as exc:
                    for label in labels:
                        for lbl in aliases[page_keys[label]]:
                            missing.append({"path": lbl, "reason": f"v_flash_error:{type(exc).__name__}"})
                    chunk_outputs[idx] = f"### Nhóm {idx + 1} (LỖI: {exc})"

        await asyncio.gather(*(_run_chunk(i, ch) for i, ch in enumerate(chunks)))

        cov_report = {
            "total_items_rendered": len(raw_items),
            "items_read": completed_count,
            "pdf_sheets": sum(len(labels) > 1 for labels, _ in bundles),
            "table_cells_prepared": len(prepared_tables),
            "items_read_paths": sorted(completed_paths),
            "truncated_count": truncated,
            "truncated_items": truncated_items[:20],
            "decode_errors": decode_errors,
            "missing": missing,
            "skipped_non_visual": skipped_non_visual,
            "pdf_pages_info": pdf_pages_info,
        }
        header = (
            f"[V Flash 128K Batch Vision] Coverage: {completed_count}/{len(attachments)} ảnh hoàn tất"
            + (f" (còn {truncated} mục vượt giới hạn max_files={max_files})" if truncated else "")
        )
        if skipped_non_visual:
            skipped_paths = ", ".join(str(x.get("path", "")) for x in skipped_non_visual[:8])
            header += (
                f"\n[Bỏ qua {len(skipped_non_visual)} tệp văn bản/bảng tính không cần Vision: {skipped_paths} "
                "— hãy đọc bằng CPU (`python_exec` hoặc `read_file`).]"
            )
        header += "\n[COVERAGE REPORT]\n" + json.dumps(cov_report, ensure_ascii=False)
        body = "\n\n".join(p for p in cached_lines + chunk_outputs if p)
        body_budget = max(2_000, 14_000 - len(header))
        return ToolResult(content=f"{header}\n\n{_truncate_output(body, body_budget)}")


class RemoteUnifiedGuiTool(BaseTool):
    """Unified Desktop GUI driver for BOTH Track 2 GUI backends:

    1. `mode='http_8000'`: `track2-gui-desktop` sidecar (`http://gui.local:8000` + `/app/.gui_token`, 1280x720)
    2. `mode='x11_99'`: `track2-gui-service` local X11 (`DISPLAY=:99` via xdotool/xclip/scrot/import, 1280x800)

    Features:
    - 1:1 native-resolution coordinate grid overlay + red crosshair reticle at last click `(x, y)`.
    - `zoom_region(x1, y1, x2, y2)`: grid-free zoomed crop for inspecting stamps, signatures, small text.
    - `batch(actions=[...])`: execute multiple GUI actions in a single turn before capturing screenshot.
    """

    def __init__(
        self,
        environment: Any,
        *,
        mode: str = "http_8000",
        display: str = ":99",
        jpeg_quality: int = 85,
        local_only: bool = False,
        prefer_full_view: bool = False,
    ) -> None:
        self._env = environment
        self._mode = mode
        self._display = display
        self._quality = jpeg_quality
        self._frame: Frame | None = None
        self._anchored = False
        self._local_only = local_only
        self._prefer_full_view = prefer_full_view
        self._unchanged_screen_streak: int = 0
        self._last_xy: tuple[int, int] | None = None
        self._frame_sequence = 0
        self._visible_full_id: int | None = None
        self._last_full_id: int | None = None
        self._http_status_checked = False

    @property
    def visible_full_id(self) -> int | None:
        return self._visible_full_id

    @property
    def last_full_id(self) -> int | None:
        return self._last_full_id

    def invalidate_frame(self) -> None:
        """A shell command can operate the same X display outside this driver."""
        self._frame = None
        self._anchored = False
        self._visible_full_id = None
        self._last_full_id = None
        self._last_xy = None
        self._unchanged_screen_streak = 0

    async def close(self) -> None:
        self.invalidate_frame()

    @property
    def spec(self) -> ToolSpec:
        backend_hint = (
            "HTTP sidecar `http://gui.local:8000` (1280x720)"
            if self._mode == "http_8000"
            else f"X11 ảo `DISPLAY={self._display}` (1280x800)"
        )
        is_x11 = self._mode == "x11_99"
        mode_actions = [
            "screenshot",
            "status",
            *(["maximize_window"] if is_x11 else []),
            "click",
            "double_click",
            "drag",
            "type",
            "key",
            "scroll",
            "wait",
            "zoom_region",
            *(["inspect_panel"] if is_x11 else []),
            "batch",
        ]
        x11_extras = (
            "`maximize_window` (chế độ X11: phóng to cửa sổ hiện hành bằng xdotool để mở rộng cột bảng), "
            "`inspect_panel(region, list_region?, targets?)` ghép các góc ảnh cho khung X11, "
            if is_x11
            else ""
        )
        return ToolSpec(
            name="desktop_gui",
            description=(
                f"Điều khiển màn hình Desktop GUI ({backend_hint}). "
                "Tọa độ màn hình gốc. CPU lọc trùng, chỉ gửi vùng thay đổi nhỏ hoặc toàn cảnh có lưới. "
                f"Hỗ trợ các action: `screenshot`, `status` (kiểm tra trạng thái dịch vụ GUI / cửa sổ hiện hành), {x11_extras}"
                "`click(x,y,button)`, `double_click(x,y)`, `drag(x,y,to_x,to_y)`, "
                "`type(text)` (hỗ trợ tiếng Việt UTF-8), `key(keys)` (VD: ['ctrl','s'], ['enter']), `scroll(x,y,dy)` (dy>0 cuộn xuống), "
                "`wait(seconds)`, `zoom_region(x1,y1,x2,y2)` (cắt phóng to KHÔNG lưới để soi con dấu/chữ ký/số nhỏ), "
                "và `batch(actions=[...])` để gom nhiều thao tác trong 1 lượt, có thể đặt zoom_region ở bước cuối. "
                "Sau cuộn/đổi cửa sổ/zoom phải gắn tọa độ với ảnh mới (truyền `frame_id` nếu muốn khóa chống click ảnh cũ)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": mode_actions,
                        "description": "Loại thao tác GUI.",
                    },
                    "frame_id": {
                        "type": "integer",
                        "description": "Tùy chọn: frame_id ảnh gần nhất để chống click từ ảnh đã cũ.",
                    },
                    "x": {"type": "integer", "description": "Tọa độ pixel X."},
                    "y": {"type": "integer", "description": "Tọa độ pixel Y."},
                    "to_x": {"type": "integer", "description": "Tọa độ đích X (cho `drag`)."},
                    "to_y": {"type": "integer", "description": "Tọa độ đích Y (cho `drag`)."},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "Nút chuột (mặc định left)."},
                    "text": {"type": "string", "description": "Chuỗi ký tự cần nhập (cho `type`, hỗ trợ tiếng Việt)."},
                    "keys": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Danh sách phím bấm (cho `key`), VD: ['ctrl', 'a'] hoặc ['enter'].",
                    },
                    "dy": {"type": "integer", "description": "Số nấc cuộn chuột trong [-10, 10], >0 cuộn xuống (cho `scroll`)."},
                    "seconds": {"type": "number", "description": "Số giây chờ trong (0, 10] (cho `wait`)."},
                    "x1": {"type": "integer", "description": "Góc trên-trái X (cho `zoom_region`)."},
                    "y1": {"type": "integer", "description": "Góc trên-trái Y (cho `zoom_region`)."},
                    "x2": {"type": "integer", "description": "Góc dưới-phải X (cho `zoom_region`)."},
                    "y2": {"type": "integer", "description": "Góc dưới-phải Y (cho `zoom_region`)."},
                    "actions": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Tối đa 10 bước. zoom_region chỉ ở cuối và cắt ảnh mới sau batch.",
                    },
                    "screenshot_after": {
                        "type": "boolean",
                        "description": "Tự quan sát sau thao tác (mặc định true).",
                    },
                    "observation": {
                        "type": "string", "enum": ["auto", "local", "full"],
                        "description": "auto mặc định, local chỉ trả số liệu pixel không ảnh, full lấy lại toàn cảnh.",
                    },
                    "region": {
                        "type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4,
                        "description": "Vùng theo pixel gốc [x1,y1,x2,y2]. inspect_panel cần khung gồm cả thanh cuộn.",
                    },
                    "list_region": {
                        "type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4,
                        "description": "Khung danh sách bên trái khi inspect_panel chọn từng dòng.",
                    },
                    "targets": {
                        "type": "array", "maxItems": 2, "items": {
                            "type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2,
                        },
                        "description": "1–2 tọa độ dòng đã đọc trong list_region. Dùng cho inspect_panel.",
                    },
                },
                "required": ["action"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        err_msg = _validate_gui_action(args, mode=self._mode)
        if err_msg:
            return ToolResult(content=err_msg, is_error=True)

        action = str(args.get("action", "screenshot")).strip().lower()
        req_frame_id = args.get("frame_id")
        if req_frame_id is not None and action in ("click", "double_click", "drag", "scroll", "zoom_region", "batch"):
            if type(req_frame_id) is not int or self._frame is None or self._frame_sequence <= 0 or req_frame_id != self._frame_sequence:
                return ToolResult(
                    content=(
                        f"Từ chối thao tác `{action}` vì `frame_id={req_frame_id}` đã cũ hoặc chưa đồng bộ "
                        f"(hiện hành: {self._frame_sequence if self._frame is not None else 'chưa có ảnh'}). "
                        "Hãy chụp `screenshot(observation='full')` trước khi click theo ảnh mới."
                    ),
                    is_error=True,
                )
        if action == "status":
            data = await self._run_container_actions(
                [{"type": "status"}],
                capture_screenshot=False,
                timeout_sec=min(20, max(5, int(timeout_seconds))),
            )
            if data.get("error"):
                return ToolResult(content=f"Lỗi kiểm tra trạng thái GUI ({self._mode}): {data['error']}", is_error=True)
            if self._mode == "http_8000":
                self._http_status_checked = True
                info = data.get("status_info")
                return ToolResult(
                    content="GUI HTTP status: " + json.dumps(info, ensure_ascii=False, separators=(",", ":")),
                    metadata={"gui_view": "status", "gui_status": info},
                )
            win = data.get("window_info") or {}
            return ToolResult(
                content="GUI X11 window status: " + json.dumps(win, ensure_ascii=False, separators=(",", ":")),
                metadata={"gui_view": "status", "window_info": win},
            )
        if action == "maximize_window" and self._mode != "x11_99":
            return ToolResult(
                content="maximize_window chỉ hỗ trợ chế độ X11 (x11_99); trên http_8000 hãy dùng key ['alt', 'f10'] hoặc click nút phóng to cửa sổ.",
                is_error=True,
            )
        mode = "local" if self._local_only else args.get("observation", "auto")
        if mode not in ("local", "auto", "full"):
            return ToolResult("observation phải là auto, local hoặc full.", is_error=True)
        region = args.get("region")
        if action == "inspect_panel":
            if mode == "local" or self._mode != "x11_99" or not valid_box(region, 1280, 800):
                return ToolResult("inspect_panel cần vùng X11 hợp lệ và chế độ ảnh.", is_error=True)
            targets = args.get("targets", [])
            if not isinstance(targets, list) or len(targets) > 2:
                return ToolResult("targets cần danh sách tối đa hai tọa độ dòng.", is_error=True)
            if targets:
                place = args.get("list_region")
                if not valid_box(place, 1280, 800) or place[2] > region[0]:
                    return ToolResult("Chọn list_region bên trái khung ảnh.", is_error=True)
                if any(not isinstance(p, list) or len(p) != 2 or any(type(v) is not int for v in p)
                       or not (place[0] <= p[0] < place[2] and place[1] <= p[1] < place[3]) for p in targets):
                    return ToolResult("Chỉ chọn tọa độ dòng nằm trong list_region.", is_error=True)
                if len({tuple(p) for p in targets}) != len(targets):
                    return ToolResult("targets có tọa độ trùng.", is_error=True)
            return await self._inspect_panel(region, timeout_seconds, targets=targets)
        if region is not None and (mode != "local" or not valid_box(region, 1280, 800 if self._mode == "x11_99" else 720)):
            return ToolResult("region cần observation=local và vùng hợp lệ trong màn hình.", is_error=True)

        # Handle `zoom_region` directly on cached (or freshly captured) raw PNG bytes
        if action == "zoom_region":
            if mode == "local":
                return ToolResult("Chế độ local tắt ảnh zoom. Dùng screenshot với region để đo pixel.", is_error=True)
            if self._frame is None:
                shot_res = await self._run_container_actions([], capture_screenshot=True, timeout_sec=min(35, max(5, int(timeout_seconds))))
                if shot_res.get("error"):
                    return ToolResult(content=f"Lỗi chụp màn hình cho `zoom_region`: {shot_res['error']}", is_error=True)
                if shot_res.get("image_b64"):
                    self._frame = Frame.read(base64.b64decode(shot_res["image_b64"]))
            if self._frame is None:
                return ToolResult(content="Không lấy được ảnh màn hình để phóng to vùng chọn.", is_error=True)

            return self._zoom_result(self._frame, args)

        # Build action list for single action or batch
        actions_to_run: list[dict[str, Any]] = []
        final_zoom: dict[str, Any] | None = None
        if action == "batch":
            raw_list = args.get("actions")
            if not isinstance(raw_list, list) or not raw_list:
                return ToolResult(content="Tham số `actions` phải là danh sách không rỗng cho `batch`.", is_error=True)
            allowed = raw_list[:10]
            for idx, sub in enumerate(allowed, 1):
                if not isinstance(sub, dict):
                    return ToolResult(content=f"Mục thứ {idx} trong `batch.actions` không phải object.", is_error=True)
                sub_act = str(sub.get("action") or sub.get("type") or "").strip().lower()
                if sub_act == "screenshot":
                    # Batch already captures a screenshot at the end; skip redundant trailing/inline screenshot
                    continue
                if sub_act in ("batch", "inspect_panel", "status"):
                    return ToolResult(content=f"Không lồng `{sub_act}` bên trong `batch`.", is_error=True)
                if sub_act == "maximize_window" and self._mode != "x11_99":
                    return ToolResult(
                        content="maximize_window trong `batch` chỉ hỗ trợ chế độ X11 (x11_99).",
                        is_error=True,
                    )
                sub_err = _validate_gui_action(sub, mode=self._mode)
                if sub_err:
                    return ToolResult(content=f"Lỗi ở bước {idx} trong `batch`: {sub_err}", is_error=True)
                if sub_act == "zoom_region":
                    if mode == "local" or idx != len(allowed):
                        return ToolResult("zoom_region chỉ ở cuối batch và cần chế độ ảnh.", is_error=True)
                    final_zoom = sub
                    continue
                actions_to_run.append(self._normalize_payload(sub))
        elif action != "screenshot":
            actions_to_run.append(self._normalize_payload(args))

        capture_after = action == "screenshot" or final_zoom is not None or bool(args.get("screenshot_after", True))

        # Track last pointer coordinate for red crosshair overlay
        last_xy: tuple[int, int] | None = None
        for act_obj in actions_to_run:
            if act_obj["type"] in ("click", "double_click", "scroll"):
                last_xy = (int(act_obj["x"]), int(act_obj["y"]))
            elif act_obj["type"] == "drag":
                last_xy = (int(act_obj["to_x"]), int(act_obj["to_y"]))
        if last_xy is not None:
            self._last_xy = last_xy

        started = time.monotonic()
        previous, anchored = self._frame, self._anchored
        # A timeout or unobserved action must never leave a zoomable stale frame.
        self._frame, self._anchored = None, False
        self._visible_full_id = None
        if any(a["type"] != "wait" for a in actions_to_run):
            self._last_full_id = None
        data = await self._run_container_actions(
            actions_to_run,
            capture_screenshot=capture_after,
            timeout_sec=min(40, max(5, int(timeout_seconds))),
        )
        if data.get("error"):
            return ToolResult(content=f"Lỗi GUI ({self._mode}): {data['error']}", is_error=True)
        if self._mode == "http_8000" and data.get("status_info") is not None:
            self._http_status_checked = True

        summary = [f"GUI {action}, {len(actions_to_run)} thao tác"]
        win_info = data.get("window_info")
        if isinstance(win_info, dict) and win_info:
            w_title = str(win_info.get("window_title") or "").strip()
            w_geom = str(win_info.get("window_geometry") or "").strip()
            if w_title or w_geom:
                summary.append(f"Cửa sổ: {w_title or '(không tiêu đề)'}" + (f" [{w_geom}]" if w_geom else ""))
        if not capture_after:
            meta_skip: dict[str, Any] = {"gui_view": "skipped"}
            if isinstance(win_info, dict) and win_info:
                meta_skip["window_info"] = win_info
            return ToolResult("Đã thao tác, chưa quan sát lại.", metadata=meta_skip)
        if not data.get("image_b64"):
            return ToolResult("Thiếu ảnh GUI. Chụp lại trước khi thao tác tiếp.", is_error=True)

        current = Frame.read(base64.b64decode(data["image_b64"]), previous)
        acted = any(a["type"] != "wait" for a in actions_to_run)
        if acted and current.unchanged and timeout_seconds - (time.monotonic() - started) > 5.5:
            # One read-only refresh, never replay the action or report an assumed save.
            await asyncio.sleep(0.15)
            fresh = await self._run_container_actions([], capture_screenshot=True, timeout_sec=5)
            if not fresh.get("error") and fresh.get("image_b64"):
                current = Frame.read(base64.b64decode(fresh["image_b64"]), previous)
        self._frame = current
        only_maximize = len(actions_to_run) == 1 and actions_to_run[0].get("type") == "maximize_window"
        if not current.unchanged:
            self._unchanged_screen_streak = 0
        elif acted:
            self._unchanged_screen_streak += 1
        stuck = acted and self._unchanged_screen_streak >= 2
        if current.unchanged:
            if only_maximize and not stuck:
                summary.append(
                    "KHÔNG ĐỔI sau maximize_window (cửa sổ có thể đã phóng to sẵn hoặc không hỗ trợ phóng to thêm). "
                    "Kiểm tra trạng thái cửa sổ và tiếp tục thao tác, không lặp maximize_window."
                )
            else:
                summary.append("KHÔNG ĐỔI. Chưa xác minh thao tác. Không bấm lặp.")
            if stuck:
                summary.append("CẮT VÒNG LẶP GUI. Kiểm tra lại tọa độ, tiêu điểm (focus) và trạng thái.")
                if mode == "auto" and self._unchanged_screen_streak == 2:
                    layout = current.layout(None, previous)
                    summary.append(f"Khối màu ước tính {layout['color_blocks']}. "
                                   "Dùng screenshot observation=local, region=[x1,y1,x2,y2] trên danh sách "
                                   "để tìm hàng, hoặc khoanh một icon để dò vị trí lặp. Chưa xác định ý nghĩa nút.")
        elif current.comparable:
            summary.append(f"ĐÃ THAY ĐỔI tại {current.change}. Thay đổi pixel chưa chứng minh đã lưu.")
        if last_xy:
            summary.append(f"Điểm cuối {last_xy}.")
        if final_zoom is not None:
            result = self._zoom_result(current, final_zoom)
            result.content = "\n".join([*summary, result.content])
            result.is_error = stuck
            result.metadata["gui_source_pixels"] = current.pixels
            return result
        view, crop = current.view(mode, anchored)
        if self._prefer_full_view and view == "delta":
            view, crop = "full", None
        images: list[ImageAttachment] = []
        meta = {"gui_view": view, "gui_source_pixels": current.pixels, "gui_same": current.unchanged}
        if isinstance(win_info, dict) and win_info:
            meta["window_info"] = win_info
        if data.get("status_info") is not None:
            meta["gui_status"] = data["status_info"]
        if view == "local":
            layout = current.layout(region, previous)
            meta["gui_layout"] = layout
            summary.append("CPU, tọa độ ước lượng. " + json.dumps(layout, separators=(",", ":")))
        elif view == "unchanged":
            summary.append("Ảnh trùng đã bỏ. Dùng screenshot observation=full nếu cần đọc lại.")
        elif crop:
            images.append(current.delta_image(crop))
            summary.append(f"Ảnh vùng 1:1 {crop}. Cộng ({crop[0]},{crop[1]}) vào tọa độ trong ảnh để click."
                           " Dùng screenshot observation=full để xác nhận cuối.")
        else:
            images.append(annotate_gui_screenshot(current.png, last_xy=self._last_xy, label=f"gui_{action}",
                                                  jpeg_quality=self._quality))
            self._frame_sequence += 1
            if not stuck:
                self._visible_full_id = self._frame_sequence
                self._last_full_id = self._frame_sequence
            summary.append(f"Toàn cảnh 1:1 {current.rgb.size}, lưới 100/50 px, frame_id={self._frame_sequence}.")
        self._anchored = view == "full" or (anchored and (view != "local" or current.unchanged))
        meta["gui_pixels"] = sum(i.width * i.height for i in images)
        return ToolResult("\n".join(summary), images=images, is_error=stuck, metadata=meta)

    @staticmethod
    def _zoom_result(frame: Frame, args: dict[str, Any]) -> ToolResult:
        x1, y1, x2, y2 = (int(float(args[key])) for key in ("x1", "y1", "x2", "y2"))
        image = crop_zoom_region(frame.png, x1, y1, x2, y2, upscale=1.5, jpeg_quality=90)
        return ToolResult(
            f"Đã phóng to vùng sạch (không lưới) [{x1},{y1}] -> [{x2},{y2}] "
            f"(ảnh xuất {image.width}x{image.height}). Hãy đọc kỹ con dấu/chữ ký/chữ nhỏ trong ảnh.",
            images=[image], metadata={"gui_view": "zoom", "gui_pixels": image.width*image.height},
        )

    async def _inspect_panel(self, box: list[int], timeout_seconds: float, *, targets: list[list[int]]) -> ToolResult:
        """Move only the detected scroll thumbs of the explicitly chosen panel."""
        started = time.monotonic()
        frame = self._frame
        self._visible_full_id = None

        async def capture(actions):
            remaining = timeout_seconds - (time.monotonic()-started)
            if remaining < 3:
                raise TimeoutError("panel budget")
            data = await self._run_container_actions(actions, capture_screenshot=True, timeout_sec=min(8, int(remaining)))
            if data.get("error") or not data.get("image_b64"):
                raise ValueError("panel screenshot unavailable")
            return Frame.read(base64.b64decode(data["image_b64"]))

        labels = {"x": "Phai", "y": "Duoi"}
        images, notes = [], []

        async def scan(current: Frame):
            frame = current
            if not valid_box(box, *frame.rgb.size) or box[2]-box[0] < 100 or box[3]-box[1] < 100:
                raise ValueError("invalid panel region")
            bars = {axis: classic_scrollbar(frame.rgb, box, axis) for axis in labels}
            axes = [a for a, bar in bars.items() if bar]
            if axes:
                frame = await capture([bars[a].drag(False) for a in axes])
            panels = [("Dau khung" if axes else "Vung dang thay", frame.rgb.crop(box))]
            moves = [("x", True), ("y", True), ("x", False)] if len(axes) == 2 else [(a, True) for a in axes]
            for axis, end in moves:
                bar = classic_scrollbar(frame.rgb, box, axis)
                if not bar:
                    break
                frame = await capture([bar.drag(end)])
                panels.append((labels[axis] if end else "Trai duoi", frame.rgb.crop(box)))
            coordinates = ", ".join(f"{a}={bars[a].fixed}" for a in axes) or "chưa định vị được"
            return frame, panel_sheet(panels), (coordinates, len(panels))

        try:
            if targets:
                for x, y in targets:
                    frame = await capture([{"type":"click", "x":x, "y":y}])
                    frame, pic, (coords, views) = await scan(frame)
                    images.append(pic)
                    notes.append(f"Dòng ({x},{y}) ảnh {len(images)}, {views} góc, thanh cuộn {coords}.")
            else:
                frame, pic, (coords, views) = await scan(frame or await capture([]))
                images.append(pic)
                notes.append(f"Thanh cuộn {coords}. Có {views} ảnh vùng.")
        except (ValueError, OSError, TimeoutError):
            self.invalidate_frame()
            notes.append("Dừng vì chưa chụp đủ các dòng yêu cầu.")
            if not images:
                return ToolResult("Không đọc đủ khung. Dùng screenshot và zoom_region trên vùng đã thấy.", is_error=True)
        else:
            self._frame = frame
        self._anchored = False
        message = f"Vùng gốc {box}. " + " ".join(notes) + (
            " Đọc mã ngay trên ảnh chứng từ. Chụp toàn cảnh để xác nhận trạng thái sau ghi."
        )
        return ToolResult(message, images=images, metadata={"gui_view": "panel",
                          "gui_pixels": sum(i.width*i.height for i in images), "gui_source_pixels": frame.pixels})

    @staticmethod
    def _normalize_payload(raw: dict[str, Any]) -> dict[str, Any]:
        act = str(raw.get("action") or raw.get("type") or "").strip().lower()
        if act == "click":
            out: dict[str, Any] = {"type": "click", "x": int(float(raw["x"])), "y": int(float(raw["y"]))}
            if raw.get("button"):
                out["button"] = str(raw["button"]).lower()
            return out
        if act == "double_click":
            return {"type": "double_click", "x": int(float(raw["x"])), "y": int(float(raw["y"]))}
        if act == "drag":
            out = {
                "type": "drag",
                "x": int(float(raw["x"])),
                "y": int(float(raw["y"])),
                "to_x": int(float(raw["to_x"])),
                "to_y": int(float(raw["to_y"])),
            }
            if raw.get("button"):
                out["button"] = str(raw["button"]).lower()
            return out
        if act == "type":
            return {"type": "type", "text": str(raw["text"])}
        if act == "key":
            return {"type": "key", "keys": _normalize_key_combo(list(raw["keys"]))}
        if act == "scroll":
            dy = max(-10, min(10, int(float(raw["dy"]))))
            return {"type": "scroll", "x": int(float(raw["x"])), "y": int(float(raw["y"])), "dy": dy}
        if act == "wait":
            secs = max(0.1, min(10.0, float(raw.get("seconds", 1.0))))
            return {"type": "wait", "seconds": secs}
        return {"type": act}

    async def _run_container_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        capture_screenshot: bool,
        timeout_sec: int,
    ) -> dict[str, Any]:
        if self._mode == "x11_99":
            py = self._build_x11_script(actions, capture_screenshot=capture_screenshot)
        else:
            py = self._build_http_script(actions, capture_screenshot=capture_screenshot)

        b64 = base64.b64encode(py.encode("utf-8")).decode("ascii")
        rc, out, err = await _exec_in_container(
            self._env,
            f"PYTHONIOENCODING=utf-8 python3 -c \"import base64; exec(base64.b64decode('{b64}').decode())\"",
            timeout_sec=timeout_sec,
        )
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        if lines:
            try:
                parsed = json.loads(lines[-1])
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
        if rc != 0:
            return {"error": (out or err or f"exit_code={rc}").strip()[:1200]}
        return {"error": "Không parse được phản hồi JSON từ container GUI."}

    def _build_http_script(self, actions: list[dict[str, Any]], *, capture_screenshot: bool) -> str:
        check_status_first = (
            capture_screenshot
            and not self._http_status_checked
            and not any(a.get("type") == "status" for a in actions)
        )
        return f"""
import base64, json, pathlib, time, urllib.error, urllib.request

tok = pathlib.Path('/app/.gui_token').read_text(encoding='utf-8').strip()
headers = {{'Authorization': f'Bearer {{tok}}'}}
actions = {actions!r}
capture_screenshot = {capture_screenshot!r}
check_status_first = {check_status_first!r}

def req(method, ep, body=None):
    url = 'http://gui.local:8000' + ep
    data = None
    h = dict(headers)
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        h['Content-Type'] = 'application/json'
    r = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(r, timeout=20) as resp:
        return resp.status, resp.headers.get('Content-Type', ''), resp.read()

def fetch_status():
    st, ct, raw = req('GET', '/v1/status')
    txt = raw.decode('utf-8', errors='replace')
    try:
        parsed = json.loads(txt)
    except Exception:
        parsed = {{'raw': txt[:400]}}
    return st, parsed

out = {{'results': []}}
try:
    if check_status_first:
        try:
            st, parsed = fetch_status()
            out['status_info'] = {{'http_status': st, 'body': parsed}}
        except urllib.error.HTTPError as she:
            if she.code not in (404, 405):
                raise
    for idx, act in enumerate(actions):
        if act.get('type') == 'status':
            st, parsed = fetch_status()
            out['status_info'] = {{'http_status': st, 'body': parsed}}
            out['results'].append({{'type': 'status', 'status': st}})
            continue
        st, ct, raw = req('POST', '/v1/action', act)
        out['results'].append({{'type': act.get('type'), 'status': st, 'resp': raw.decode('utf-8', errors='replace')[:200]}})
        if idx < len(actions) - 1:
            time.sleep(0.25)
    if capture_screenshot:
        if actions:
            time.sleep(0.45)
        st, ct, sraw = req('GET', '/v1/screenshot')
        if 'image/' in ct:
            out['image_b64'] = base64.b64encode(sraw).decode('ascii')
        else:
            out['error'] = f'Screenshot trả về {{ct}}: {{sraw[:200]!r}}'
except urllib.error.HTTPError as he:
    out['error'] = f'HTTP {{he.code}}: {{he.read().decode("utf-8", errors="replace")[:500]}}'
except Exception as e:
    out['error'] = str(e)
print(json.dumps(out, ensure_ascii=False))
"""

    def _build_x11_script(self, actions: list[dict[str, Any]], *, capture_screenshot: bool) -> str:
        return f"""
import base64, json, os, pathlib, shutil, subprocess, time

env = dict(os.environ)
env['DISPLAY'] = {self._display!r}
actions = {actions!r}
capture_screenshot = {capture_screenshot!r}

KEY_MAP = {{
    'ctrl': 'ctrl', 'alt': 'alt', 'shift': 'shift', 'super': 'Super_L', 'meta': 'Super_L',
    'enter': 'Return', 'return': 'Return', 'esc': 'Escape', 'escape': 'Escape',
    'tab': 'Tab', 'space': 'space', 'backspace': 'BackSpace', 'delete': 'Delete', 'del': 'Delete',
    'up': 'Up', 'down': 'Down', 'left': 'Left', 'right': 'Right',
    'home': 'Home', 'end': 'End', 'page_up': 'Page_Up', 'page_down': 'Page_Down',
    'pgup': 'Page_Up', 'pgdn': 'Page_Down',
}}
BTN_MAP = {{'left': '1', 'middle': '2', 'right': '3'}}

def run_cmd(cmd, input_bytes=None):
    r = subprocess.run(cmd, env=env, input=input_bytes, capture_output=True, timeout=15)
    if r.returncode != 0:
        raise RuntimeError(f"{{cmd[0]}} rc={{r.returncode}}: {{r.stderr.decode('utf-8', errors='replace')[:300]}}")
    return r

def get_window_meta():
    info = {{}}
    if not shutil.which('xdotool'):
        return info
    try:
        wr = subprocess.run(['xdotool', 'getactivewindow'], env=env, capture_output=True, timeout=5)
        wid = wr.stdout.decode('utf-8', errors='replace').strip() if wr.returncode == 0 else ''
        if wid:
            info['window_id'] = wid
            nr = subprocess.run(['xdotool', 'getwindowname', wid], env=env, capture_output=True, timeout=5)
            if nr.returncode == 0:
                info['window_title'] = nr.stdout.decode('utf-8', errors='replace').strip()[:200]
            gr = subprocess.run(['xdotool', 'getwindowgeometry', wid], env=env, capture_output=True, timeout=5)
            if gr.returncode == 0:
                geom_lines = [ln.strip() for ln in gr.stdout.decode('utf-8', errors='replace').splitlines() if ln.strip()]
                info['window_geometry'] = ' | '.join(geom_lines[1:3]) if len(geom_lines) > 1 else ' '.join(geom_lines)
    except Exception:
        pass
    return info

out = {{'results': []}}
try:
    for idx, act in enumerate(actions):
        t = act['type']
        if t == 'status':
            out['window_info'] = get_window_meta()
        elif t == 'maximize_window':
            wid_r = subprocess.run(['xdotool', 'getactivewindow'], env=env, capture_output=True, timeout=10)
            wid = wid_r.stdout.decode('utf-8', errors='replace').strip() if wid_r.returncode == 0 else ''
            moved = False
            if wid:
                mv = subprocess.run(
                    ['xdotool', 'windowmove', wid, '0', '0', 'windowsize', wid, '1280', '800'],
                    env=env, capture_output=True, timeout=10,
                )
                moved = (mv.returncode == 0)
            if not moved:
                run_cmd(['xdotool', 'key', '--clearmodifiers', 'alt+F10'])
        elif t == 'click':
            btn = BTN_MAP.get(act.get('button', 'left'), '1')
            run_cmd(['xdotool', 'mousemove', str(act['x']), str(act['y']), 'sleep', '0.05', 'click', btn])
        elif t == 'double_click':
            run_cmd(['xdotool', 'mousemove', str(act['x']), str(act['y']), 'sleep', '0.05', 'click', '--repeat', '2', '--delay', '80', '1'])
        elif t == 'drag':
            btn = BTN_MAP.get(act.get('button', 'left'), '1')
            run_cmd([
                'xdotool',
                'mousemove', str(act['x']), str(act['y']),
                'sleep', '0.05',
                'mousedown', btn,
                'sleep', '0.05',
                'mousemove', str(act['to_x']), str(act['to_y']),
                'sleep', '0.05',
                'mouseup', btn,
            ])
        elif t == 'type':
            txt = str(act['text'])
            if shutil.which('xclip'):
                p = subprocess.Popen(
                    ['xclip', '-selection', 'clipboard', '-i'],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                )
                p.communicate(txt.encode('utf-8'), timeout=5)
                time.sleep(0.05)
                run_cmd(['xdotool', 'key', '--clearmodifiers', 'ctrl+v'])
            elif shutil.which('xsel'):
                p = subprocess.Popen(
                    ['xsel', '--clipboard', '--input'],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                )
                p.communicate(txt.encode('utf-8'), timeout=5)
                time.sleep(0.05)
                run_cmd(['xdotool', 'key', '--clearmodifiers', 'ctrl+v'])
            else:
                run_cmd(['xdotool', 'type', '--clearmodifiers', '--delay', '20', txt])
        elif t == 'key':
            mapped = [KEY_MAP.get(k.lower(), k) for k in act['keys']]
            combo = '+'.join(mapped)
            run_cmd(['xdotool', 'key', '--clearmodifiers', combo])
        elif t == 'scroll':
            dy = int(act['dy'])
            btn = '5' if dy > 0 else '4'
            cnt = max(1, min(10, abs(dy)))
            run_cmd(['xdotool', 'mousemove', str(act['x']), str(act['y']), 'sleep', '0.05', 'click', '--repeat', str(cnt), '--delay', '40', btn])
        elif t == 'wait':
            time.sleep(float(act.get('seconds', 1.0)))
        out['results'].append({{'type': t, 'status': 200}})
        if idx < len(actions) - 1:
            time.sleep(0.25)

    if capture_screenshot:
        if actions:
            time.sleep(0.45)
        shot_path = pathlib.Path('/tmp/_vh_x11_shot.png')
        if shot_path.exists():
            shot_path.unlink()
        if shutil.which('scrot'):
            run_cmd(['scrot', '-o', str(shot_path)])
        elif shutil.which('import'):
            run_cmd(['import', '-window', 'root', str(shot_path)])
        elif shutil.which('xwd') and shutil.which('convert'):
            subprocess.run(f"DISPLAY={self._display} xwd -root -silent | convert xwd:- png:{{shot_path}}", shell=True, check=True, timeout=15)
        else:
            raise RuntimeError("Không tìm thấy scrot hoặc ImageMagick import để chụp màn hình X11.")
        out['image_b64'] = base64.b64encode(shot_path.read_bytes()).decode('ascii')
        win_meta = get_window_meta()
        if win_meta:
            out['window_info'] = win_meta
except Exception as e:
    out['error'] = str(e)
print(json.dumps(out, ensure_ascii=False))
"""


# Backward-compatible alias
RemoteGuiTool = RemoteUnifiedGuiTool


class RemoteVerifyArtifactTool(BaseTool):
    """Runs deterministic JSON/CSV/XLSX/UTF-8/mojibake/NaN checks inside the container."""

    def __init__(self, environment: Any) -> None:
        self._env = environment

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="verify_artifact",
            description=(
                "Kiểm chứng định dạng, kích thước > 0, mã hóa UTF-8 tiếng Việt, khóa JSON / tên cột CSV-XLSX "
                "của tệp đầu ra. XLSX kiểm tra lỗi công thức, dùng excel_checks để đối chiếu tổng vùng số liên tục "
                "với expected hoặc total_cell. Công thức chưa xác minh cần kiểm tra riêng."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Đường dẫn tệp đích trong container (VD: /app/output/ket_qua.csv)."},
                    "expected_keys": {"type": "array", "items": {"type": "string"}},
                    "expected_columns": {"type": "array", "items": {"type": "string"}},
                    "excel_checks": {"type": "array", "maxItems": 20, "items": {
                        "type": "object", "required": ["sheet", "range"],
                        "properties": {
                            "sheet": {"type": "string"}, "range": {"type": "string", "description": "C2:C8 hoặc C2"},
                            "expected": {"type": "number"}, "total_cell": {"type": "string"},
                            "require_formula": {"type": "boolean"},
                        },
                    }},
                },
                "required": ["path"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        path = str(args.get("path", "")).strip()
        exp_keys = args.get("expected_keys") or []
        exp_cols = args.get("expected_columns") or []
        checks = args.get("excel_checks") or []
        if checks and (not isinstance(checks, list) or len(checks) > 20 or not path.lower().endswith((".xlsx", ".xlsm"))):
            return ToolResult(content="excel_checks yêu cầu XLSX/XLSM và tối đa 20 phép đối chiếu.", is_error=True)
        py = f"""
import csv, json, math, pathlib
p = pathlib.Path({path!r})
if not p.is_file():
    print("[INVALID] Tệp không tồn tại:", p); raise SystemExit(2)
sz = p.stat().st_size
if sz == 0:
    print("[INVALID] Tệp rỗng 0 bytes:", p); raise SystemExit(2)
suf = p.suffix.lower()
issues = []
preview = ""
if suf == ".json":
    raw = p.read_text(encoding="utf-8")
    obj = json.loads(raw)
    exp_k = {exp_keys!r}
    if isinstance(obj, dict) and exp_k:
        miss = [k for k in exp_k if k not in obj]
        if miss: issues.append(f"Thiếu khóa JSON: {{miss}}")
    preview = json.dumps(obj, ensure_ascii=False, indent=2)[:800]
elif suf in (".csv", ".tsv"):
    raw = p.read_text(encoding="utf-8-sig")
    rows = list(csv.reader(raw.splitlines(), delimiter="\\t" if suf==".tsv" else ","))
    cols = {{len(r) for r in rows if any(c.strip() for c in r)}}
    if len(cols) > 1: issues.append(f"Số cột CSV không đồng nhất: {{sorted(cols)}}")
    exp_c = {exp_cols!r}
    if rows and exp_c:
        miss = [c for c in exp_c if c not in rows[0]]
        if miss: issues.append(f"Thiếu cột CSV: {{miss}} (header={{rows[0]}})")
    preview = "\\n".join(raw.splitlines()[:12])[:800]
elif suf in (".xlsx", ".xlsm"):
    import sys
    sys.path.insert(0, "/tmp")
    import vh_xlsx
    book = vh_xlsx.read_xlsx(p)
    audit = vh_xlsx.validate_xlsx(book, {exp_cols!r}, {checks!r})
    issues.extend(audit.pop("issues"))
    preview = json.dumps(audit, ensure_ascii=False) + "\\n" + vh_xlsx.format_xlsx_preview(
        p, book=book, max_rows_per_sheet=15, max_sheets=3)[:900]
    if audit["formulas_unverified"]:
        preview = "Chưa tính được một số công thức. Kiểm tra riêng trước khi chốt.\\n" + preview
else:
    raw = p.read_text(encoding="utf-8", errors="replace")
    preview = raw[:800]
status = "VALID" if not issues else "INVALID"
print(f"[{{status}}] {{p}} ({{sz}} bytes)")
for iss in issues: print(" -", iss)
print("Preview:\\n" + preview)
if issues: raise SystemExit(1)
"""
        b64 = base64.b64encode(py.encode("utf-8")).decode("ascii")
        rc, out, err = await _exec_in_container(
            self._env,
            f"PYTHONIOENCODING=utf-8 python3 -c \"import base64; exec(base64.b64decode('{b64}').decode())\"",
            timeout_sec=min(20, max(5, int(timeout_seconds))),
        )
        return ToolResult(content=(out or err).strip(), is_error=(rc != 0))
