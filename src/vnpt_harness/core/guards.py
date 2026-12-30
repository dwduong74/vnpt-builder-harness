"""Track 2 Guards: 10-minute TimeBudgetGuard, Semantic StuckLoopDetector, and legacy OutputVerifierGate."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_READ_ONLY_TOOLS = {
    "doc_index",
    "doc_search",
    "doc_preview",
    "doc_catalog",
    "doc_crop",
    "doc_table",
    "doc_ocr",
    "read_file",
    "glob_files",
    "grep_files",
    "inspect_document",
    "view_image",
    "verify_artifact",
    "update_task_plan",
}


class TimeBudgetGuard:
    """Enforces the 10-minute Track 2 wall-clock budget with soft warning and forced wrap-up."""

    def __init__(
        self,
        *,
        total_seconds: float = 600.0,
        warn_at_seconds: float = 450.0,
        wrapup_at_seconds: float = 525.0,
        clock: Any = time.monotonic,
        started: float | None = None,
    ) -> None:
        self._total = total_seconds
        self._warn_at = warn_at_seconds
        self._wrapup_at = wrapup_at_seconds
        self._clock = clock
        self._start = self._clock() if started is None else started
        self._warned = False
        self._wrapped = False
        self._latencies: list[float] = []

    def record_model_latency(self, milliseconds: float) -> None:
        self._latencies = [*self._latencies[-5:], max(0.0, milliseconds / 1000)]

    @property
    def finish_reserve(self) -> float:
        """Budget for saving, readback, final response and review. Ignore one isolated spike."""
        if len(self._latencies) < 2:
            return 150.0
        slow = sorted(self._latencies)[-2]
        return min(240.0, max(150.0, 4 * slow + 45))

    @property
    def elapsed(self) -> float:
        return max(0.0, float(self._clock() - self._start))

    @property
    def remaining(self) -> float:
        return max(0.0, self._total - self.elapsed)

    @property
    def deadline_monotonic(self) -> float:
        return self._start + self._total

    @property
    def is_expired(self) -> bool:
        return self.elapsed >= self._total - 5.0

    @property
    def in_wrapup(self) -> bool:
        return self.elapsed >= self._wrapup_at

    def clamp_tool_timeout(self, requested_seconds: float, safety_margin: float = 20.0) -> float:
        """Never allow a single command/tool to eat the remaining task budget."""
        allowed = max(5.0, self.remaining - safety_margin)
        return min(requested_seconds, allowed)

    def check_nudge(self) -> str | None:
        """Return a one-time Vietnamese prompt nudge when crossing warn or wrap-up thresholds."""
        elapsed = self.elapsed
        rem = int(self.remaining)
        if elapsed >= self._wrapup_at and not self._wrapped:
            self._wrapped = True
            self._warned = True
            return (
                f"[CẢNH BÁO THỜI GIAN KHẨN - CÒN {rem}s] "
                "Đã đến giai đoạn chốt bài (Wrap-up). DỪNG mọi khám phá phụ! "
                "Nếu còn thao tác ghi/duyệt bắt buộc trên Web/GUI hãy hoàn tất ngay + read-back, "
                "ghi đầy đủ kết quả vào /app/output/ và gọi `verify_artifact` rồi kết thúc."
            )
        if elapsed >= self._warn_at and not self._warned:
            self._warned = True
            return (
                f"[NHẮC THỜI GIAN - CÒN {rem}s] "
                "Hãy tập trung hoàn tất TẤT CẢ thao tác cập nhật/duyệt bắt buộc trên app/GUI rồi mới ghi đầu ra; "
                "KHÔNG bỏ dở thao tác trên phần mềm để vội ghi báo cáo!"
            )
        return None


@dataclass(slots=True)
class StuckSignal:
    is_stuck: bool
    reason: str = ""
    reflection_prompt: str = ""
    is_semantic_stall: bool = False


def _normalize_error_signature(output: str) -> str:
    """Extract a stable signature for recurring error types even when paths/line numbers shift."""
    if not output:
        return "empty_error"
    lines = [ln.strip() for ln in output.strip().splitlines() if ln.strip()]
    tail = lines[-1] if lines else output[:120]
    cleaned = re.sub(r"\d+", "#", tail)
    return cleaned[:120]


_OSCILLATION_TOOLS = {"desktop_gui", "biz_http"}
_OSCILLATION_RESET_TOOLS = {"write_file", "verify_artifact", "b2b_orders"}
_GUI_INTERACTIVE_ACTIONS = {"click", "double_click", "right_click", "type", "drag", "mouse_click"}
_GUI_NAV_ONLY_ACTIONS = {"scroll", "key", "wait", "screenshot", "status", "zoom_region"}
_GUI_ZOOM_RESET_TOOLS = {"write_file", "verify_artifact"}


def _desktop_gui_action_flags(args: dict[str, Any]) -> tuple[bool, bool]:
    """Return (is_zoom_only, is_interactive) for a desktop_gui call."""
    action = str(args.get("action") or "screenshot").strip().lower()
    if action == "zoom_region":
        return True, False
    if action in _GUI_INTERACTIVE_ACTIONS:
        return False, True
    if action == "batch" and isinstance(args.get("actions"), list):
        inner_actions = [
            str(a.get("action") or "").strip().lower()
            for a in args["actions"]
            if isinstance(a, dict)
        ]
        inner_actions = [a for a in inner_actions if a]
        has_interactive = any(a in _GUI_INTERACTIVE_ACTIONS for a in inner_actions)
        has_zoom = "zoom_region" in inner_actions
        return (has_zoom and not has_interactive), has_interactive
    return False, False


def _extract_ui_nav_key(tool_name: str, args: dict[str, Any]) -> str:
    """Extract normalized action or URL path key for UI/navigation oscillation detection."""
    if tool_name == "desktop_gui":
        action = str(args.get("action") or "screenshot").strip().lower()
        if action == "batch" and isinstance(args.get("actions"), list):
            inner_actions = [
                str(a.get("action") or "").strip().lower()
                for a in args["actions"]
                if isinstance(a, dict)
            ]
            inner_actions = [a for a in inner_actions if a]
            if inner_actions:
                if "zoom_region" in inner_actions and not any(a in _GUI_INTERACTIVE_ACTIONS for a in inner_actions):
                    return "batch_zoom_scroll"
                if all(a in _GUI_NAV_ONLY_ACTIONS for a in inner_actions):
                    return "batch_nav_only"
        return action
    raw_url = str(args.get("url") or "").strip()
    parsed = urlsplit(raw_url)
    if parsed.netloc:
        return f"{parsed.netloc.lower()}{parsed.path or '/'}"
    return parsed.path or raw_url


_GUI_READ_ONLY_ACTIONS = {"scroll", "zoom_region", "screenshot", "status", "inspect_panel", "wait"}
_GUI_NOTE_TOOLS = {"python_exec", "write_file", "update_task_plan"}


def _is_gui_read_only_call(args: dict[str, Any]) -> bool:
    action = str(args.get("action") or "screenshot").strip().lower()
    if action in _GUI_READ_ONLY_ACTIONS:
        return True
    if action == "batch" and isinstance(args.get("actions"), list):
        inner = [str(a.get("action") or a.get("type") or "").strip().lower() for a in args["actions"] if isinstance(a, dict)]
        return bool(inner) and all(a in _GUI_READ_ONLY_ACTIONS for a in inner)
    return False


class StuckLoopDetector:
    """Detects exact repeats, recurring error classes, read-only thrashing, and no-op UI/Web cycles."""

    def __init__(self, window_size: int = 8, max_readonly_streak: int = 6) -> None:
        self._recent_sigs: deque[str] = deque(maxlen=window_size)
        self._recent_err_sigs: deque[str] = deque(maxlen=4)
        self._recent_ui_nav: deque[tuple[str, str] | None] = deque(maxlen=window_size)
        self._last_ui_obs_hash: str | None = None
        self._same_ui_obs_streak: int = 0
        self._readonly_streak: int = 0
        self._max_readonly_streak = max_readonly_streak
        self._gui_zoom_streak: int = 0
        self._gui_nonprogress_read_streak: int = 0
        self._last_gui_read_sig: str | None = None
        self.gui_zoom_total: int = 0
        self.consecutive_errors: int = 0
        self.total_errors: int = 0
        self.semantic_stalls: int = 0

    def record(
        self,
        tool_name: str,
        args: dict[str, Any],
        is_error: bool,
        output_text: str = "",
    ) -> StuckSignal:
        lower_name = tool_name.lower()
        # Bookkeeping calls (like update_task_plan) are transparent so they don't mask real loops
        if lower_name == "update_task_plan":
            return StuckSignal(is_stuck=False)

        sig_payload = json.dumps(
            {"tool": tool_name, "args": args, "err": is_error},
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
        sig = hashlib.sha256(sig_payload.encode("utf-8")).hexdigest()[:16]
        repeat_count = sum(1 for s in self._recent_sigs if s == sig)
        self._recent_sigs.append(sig)

        if is_error:
            self.consecutive_errors += 1
            self.total_errors += 1
            if output_text.strip():
                err_sig = f"{tool_name}:{_normalize_error_signature(output_text)}"
                err_repeats = sum(1 for e in self._recent_err_sigs if e == err_sig)
                self._recent_err_sigs.append(err_sig)
            else:
                err_repeats = 0
        else:
            self.consecutive_errors = 0
            err_repeats = 0

        # Track read-only thrashing vs state-changing actions
        is_readonly = lower_name in _READ_ONLY_TOOLS
        if is_readonly and not is_error:
            self._readonly_streak += 1
        elif not is_readonly:
            self._readonly_streak = 0

        # Track No-Op UI / Web observation cycles (Agent S3 Case 1 reflection trigger)
        is_ui_tool = lower_name == "browser_exec" or lower_name.startswith("mcp__")
        if is_ui_tool and output_text and not is_error:
            obs_hash = hashlib.sha256(output_text[:1500].encode("utf-8")).hexdigest()[:16]
            if obs_hash == self._last_ui_obs_hash:
                self._same_ui_obs_streak += 1
            else:
                self._last_ui_obs_hash = obs_hash
                self._same_ui_obs_streak = 0

        # Track GUI zoom_region & non-progressing read-only streaks (NOT reset by note-taking tools!)
        is_gui_zoom = False
        is_gui_read_nonprogress = False
        if not is_error:
            if lower_name == "desktop_gui":
                is_gui_zoom, is_gui_interactive = _desktop_gui_action_flags(args)
                if is_gui_zoom:
                    self._gui_zoom_streak += 1
                    self.gui_zoom_total += 1
                elif is_gui_interactive:
                    self._gui_zoom_streak = 0
                    self._gui_nonprogress_read_streak = 0
                    self._last_gui_read_sig = None

                if _is_gui_read_only_call(args):
                    if "KHÔNG ĐỔI" in output_text:
                        self._gui_nonprogress_read_streak += 1
                        is_gui_read_nonprogress = True
                    elif "ĐÃ THAY ĐỔI" in output_text:
                        self._gui_nonprogress_read_streak = 0
                        self._last_gui_read_sig = None
                    else:
                        read_key = _extract_ui_nav_key("desktop_gui", args)
                        if read_key == self._last_gui_read_sig and read_key not in ("batch_zoom_scroll", "zoom_region"):
                            self._gui_nonprogress_read_streak += 1
                            is_gui_read_nonprogress = True
                        else:
                            self._gui_nonprogress_read_streak = 1
                        self._last_gui_read_sig = read_key
            elif lower_name == "write_file":
                wpath = str(args.get("path") or "").replace("\\", "/")
                if wpath.startswith(("/app/output/", "output/")) or "/output/" in wpath:
                    self._gui_zoom_streak = 0
                    self._gui_nonprogress_read_streak = 0
                    self._last_gui_read_sig = None
            elif lower_name == "verify_artifact":
                self._gui_zoom_streak = 0
                self._gui_nonprogress_read_streak = 0
                self._last_gui_read_sig = None

        # Track UI/navigation oscillation on desktop_gui & biz_http without intervening mutations
        nav_oscillation_key: tuple[str, str] | None = None
        nav_oscillation_count = 0
        if lower_name in _OSCILLATION_RESET_TOOLS and not is_error:
            self._recent_ui_nav.clear()
        elif lower_name in _OSCILLATION_TOOLS:
            nav_oscillation_key = (lower_name, _extract_ui_nav_key(lower_name, args))
            self._recent_ui_nav.append(nav_oscillation_key)
            nav_oscillation_count = sum(1 for item in self._recent_ui_nav if item == nav_oscillation_key)
        else:
            self._recent_ui_nav.append(None)

        # 1. Exact duplicate call (allow GUI actions whose screen actually changed)
        gui_screen_changed = (
            tool_name.lower() == "desktop_gui"
            and not is_error
            and "ĐÃ THAY ĐỔI" in output_text
        )
        if repeat_count >= 1 and not gui_screen_changed:
            return StuckSignal(
                is_stuck=True,
                reason=f"Repeated identical call to {tool_name}",
                reflection_prompt=(
                    f"[PHÁT HIỆN LẶP - CASE 1] Bạn vừa lặp lại đúng lệnh `{tool_name}` với tham số giống hệt trước đó. "
                    "Hãy dừng cách làm cũ, phân tích nguyên nhân gốc rễ và đổi sang công cụ/chiến thuật khác "
                    "(ưu tiên `python_exec` để xử lý trực tiếp bằng code)."
                ),
            )

        # 2. Three consecutive errors OR same error class repeated twice
        if self.consecutive_errors >= 3 or (is_error and err_repeats >= 1 and self.consecutive_errors >= 2):
            return StuckSignal(
                is_stuck=True,
                reason=f"{self.consecutive_errors} consecutive tool errors",
                reflection_prompt=(
                    f"[CẢNH BÁO LỖI LẶP ({self.consecutive_errors} lần)] "
                    "Cách tiếp cận hiện tại đang gặp cùng một rào cản kỹ thuật. Hãy kiểm tra lại đường dẫn/dữ liệu thực tế, "
                    "viết script `python_exec` tự chẩn đoán ngắn gọn và chọn lộ trình chắc chắn hơn."
                ),
            )

        # 3. No-op UI/Browser cycle (screen/DOM unchanged across 2 consecutive interactions)
        if is_ui_tool and self._same_ui_obs_streak >= 1:
            self._same_ui_obs_streak = 0
            self.semantic_stalls += 1
            return StuckSignal(
                is_stuck=True,
                is_semantic_stall=True,
                reason=f"UI/Web state unchanged after {tool_name}",
                reflection_prompt=(
                    f"[KẸT GIAO DIỆN - CASE 1] Thao tác `{tool_name}` vừa chạy KHÔNG làm thay đổi trạng thái trang/màn hình. "
                    "Đừng tiếp tục click/gõ lặp lại vào phần tử cũ! Hãy kiểm tra lại selector/snapshot mới, dùng JavaScript (`js(...)`), "
                    "phím tắt (`press`), hoặc xử lý trực tiếp qua backend/file nếu có thể."
                ),
            )

        # 4. Read-only thrashing (too many consecutive reads without taking action)
        if self._readonly_streak >= self._max_readonly_streak:
            self._readonly_streak = 0
            self.semantic_stalls += 1
            return StuckSignal(
                is_stuck=True,
                is_semantic_stall=True,
                reason=f"{self._max_readonly_streak} consecutive read-only calls without action",
                reflection_prompt=(
                    f"[CẢNH BÁO ĐỌC QUÁ NHIỀU ({self._max_readonly_streak} lượt chỉ đọc)] "
                    "Bạn đã thu thập đủ dữ liệu đầu vào. Hãy chuyển ngay sang bước THỰC THI (`python_exec` hoặc `write_file`) "
                    "để tạo và kiểm chứng kết quả đầu ra."
                ),
            )

        # 4b. Excessive GUI zoom_region loop OR >2 non-progressing GUI read retries (even with interleaved notes)
        if is_gui_read_nonprogress and self._gui_nonprogress_read_streak >= 3:
            self._gui_nonprogress_read_streak = 0
            self.semantic_stalls += 1
            return StuckSignal(
                is_stuck=True,
                is_semantic_stall=True,
                reason="Repeated non-progressing GUI read-only observation (>2 retries)",
                reflection_prompt=(
                    "[CẢNH BÁO ĐỌC GUI KHÔNG TIẾN TRIỂN] Bạn đã lặp thao tác đọc GUI không tạo tiến triển quá 2 lần "
                    "(kể cả xen ghi chú). DỪNG cách đọc hiện tại! Hãy đổi cách quan sát (`observation='full'`, lọc đúng "
                    "phòng/kỳ/trạng thái chờ trước), rồi chốt và lưu từng bản ghi đã đủ chứng cứ."
                ),
            )

        if is_gui_zoom and self._gui_zoom_streak >= 4 and (self._gui_zoom_streak - 4) % 3 == 0:
            self._recent_ui_nav.clear()
            self.semantic_stalls += 1
            return StuckSignal(
                is_stuck=True,
                is_semantic_stall=True,
                reason=f"Excessive GUI zoom_region loop ({self._gui_zoom_streak} consecutive zooms without action)",
                reflection_prompt=(
                    "[CẢNH BÁO PHÓNG TO LẶP] Bạn đã dùng zoom_region quá nhiều lượt liên tiếp khi cuộn đọc. "
                    "DỪNG ngay zoom_region! Hãy dùng desktop_gui(action='screenshot', observation='full') kết hợp "
                    "Page_Down để đọc nhanh phần còn thiếu (nếu còn), rồi CHUYỂN NGAY sang tab nghiệp vụ "
                    "(Đơn hàng / Khách hàng / Phiếu chi) để thực hiện Duyệt/Từ chối và lưu kết quả."
                ),
            )

        # 5. Semantic UI/navigation oscillation (same desktop_gui action or biz_http URL path 4+ times without mutation)
        if nav_oscillation_key is not None and nav_oscillation_count >= 4:
            self._recent_ui_nav.clear()
            self.semantic_stalls += 1
            return StuckSignal(
                is_stuck=True,
                is_semantic_stall=True,
                reason=f"Semantic oscillation: {nav_oscillation_key[0]}({nav_oscillation_key[1]}) repeated {nav_oscillation_count} times without mutation",
                reflection_prompt=(
                    f"[PHÁT HIỆN DAO ĐỘNG NGỮ NGHĨA] Công cụ `{nav_oscillation_key[0]}` đã lặp cùng đích "
                    f"`{nav_oscillation_key[1]}` {nav_oscillation_count} lần liên tiếp mà chưa có bước ghi/xác minh đầu ra. "
                    "Hãy dừng vòng lặp điều hướng, tổng hợp dữ liệu đã có và chuyển sang bước thực thi/ghi (`write_file`, "
                    "`python_exec`, `b2b_orders`) hoặc đổi chiến thuật."
                ),
            )

        return StuckSignal(is_stuck=False)


class OutputVerifierGate:
    """Lightweight backward-compatible single-stage output check (superseded by TwoStageVerifier)."""

    def __init__(self, cwd: Path, task_text: str) -> None:
        self._cwd = cwd
        self._task_text = task_text
        self._verified_once = False
        self._wrote_artifact = False
        self._checked_after_last_write = False

    def note_tool_call(self, tool_name: str, args: dict[str, Any], is_error: bool) -> None:
        if is_error:
            return
        lower_name = tool_name.lower()
        cmd = str(args.get("command", "")) + str(args.get("code", ""))
        path = str(args.get("path", ""))

        is_write = (
            lower_name in {"write_file", "edit_file"}
            or ("/app/output" in path or "output" in path.lower())
            or (
                lower_name in {"bash", "python_exec"}
                and any(tok in cmd for tok in (">", "tee ", "cp ", "mv ", "output", ".to_csv", ".to_excel", "json.dump", "write_text"))
            )
        )
        if is_write:
            self._wrote_artifact = True
            self._checked_after_last_write = False
            return

        is_check = (
            lower_name in {"read_file", "inspect_document", "view_image", "verify_artifact"}
            or (lower_name in {"bash", "python_exec"} and any(tok in cmd for tok in ("ls ", "cat ", "head ", "stat ", "python", "jq ", "wc ", "json.load")))
            or lower_name.startswith("browser_")
            or lower_name.startswith("mcp__")
        )
        if is_check and self._wrote_artifact:
            self._checked_after_last_write = True

    def check_before_finish(self) -> str | None:
        if self._verified_once:
            return None
        self._verified_once = True

        mentions_output_dir = "/app/output" in self._task_text or "output" in self._task_text.lower()
        output_dir = Path("/app/output") if Path("/app/output").exists() else (self._cwd / "output")

        if mentions_output_dir and output_dir.exists():
            files = [p.name for p in output_dir.iterdir()] if output_dir.is_dir() else []
            if not files:
                return (
                    f"[KIỂM CHỨNG ĐẦU RA THẤT BẠI] Thư mục `{output_dir}` hiện đang TRỐNG. "
                    "Bộ chấm điểm chỉ chấm tệp/trạng thái thực tế, không chấm câu trả lời văn bản. "
                    "Hãy ghi kết quả đúng định dạng vào thư mục đích rồi kiểm tra lại nội dung tệp."
                )

        if not self._checked_after_last_write:
            return (
                "[KIỂM CHỨNG CUỐI CÙNG BẮT BUỘC] Trước khi kết thúc, hãy tự xác minh kết quả thực tế "
                "trong môi trường (dùng `verify_artifact` hoặc `read_file` kiểm tra tệp đầu ra tồn tại, không rỗng, "
                "đúng tên, đúng encoding UTF-8 / schema JSON / CSV / số liệu tiếng Việt). "
                "Nếu mọi thứ đã chính xác, hãy kết thúc ngay."
            )

        return None
