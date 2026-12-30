"""Record-level GUI readback tied to full frames from the task's desktop driver."""
from __future__ import annotations

import json
import re
from collections import Counter

from vnpt_harness.tools.registry import BaseTool
from vnpt_harness.types import ToolResult, ToolSpec


class GuiLedger(BaseTool):
    def __init__(self, gui, counters: Counter, *, required: bool = True) -> None:
        self.gui = gui
        self.counters = counters
        self.required = required
        self.scope: dict[str, int] = {}
        self.scope_depts: dict[str, str] = {}
        self.expected_dept: str = ""
        self.readback: dict[str, dict] = {}
        self.states: dict[str, str] = {}
        self.decisions: dict[str, dict] = {}
        self.scope_frame = 0
        self.active_record_id: str = ""
        self.active_record_frame: int = 0

    @property
    def spec(self):
        return ToolSpec(
            name="gui_ledger",
            description=(
                "Sổ đối chiếu theo mã bản ghi GUI (lọc đúng phòng/kỳ/trạng thái chờ trước khi mở chi tiết). "
                "start(frame_id, rows=[{id,amount,evidence?}]) lập phạm vi từ toàn cảnh trước khi ghi. "
                "mark_requested(rows=[{id,amount,decision?,evidence?}]) hoặc mark_uncertain(...) đánh dấu mục đã bấm gửi "
                "nhưng chưa rõ kết quả (CHỈ đọc lại trạng thái màn hình, CẤM bấm gửi lần hai khi chưa rõ). "
                "verify(frame_id, rows=[{id,amount,status,reason?,evidence?}]) xác nhận trạng thái VỪA đọc trên toàn cảnh mới sau ghi. "
                "status=approved|rejected; reason bắt buộc khi từ chối. summary trả mục thiếu, mục chưa rõ và tổng CHỈ tính phần đã xác nhận."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["start", "mark_requested", "mark_uncertain", "verify", "summary"]},
                    "frame_id": {"type": "integer"},
                    "rows": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "amount": {"type": "integer"},
                                "status": {"type": "string"},
                                "decision": {"type": "string"},
                                "reason": {"type": "string"},
                                "evidence": {"type": "string"},
                            },
                            "required": ["id", "amount"],
                        },
                    },
                },
                "required": ["action"],
            },
        )

    def confirm_active_target(self, record_id: str, frame_id: int) -> tuple[bool, str]:
        """Verify that `record_id` is in scope and currently visible on the latest full frame (A5 5.2)."""
        rid = str(record_id or "").strip()
        if not rid or rid not in self.scope:
            return False, f"OUT_OF_SCOPE: mã `{rid}` không nằm trong phạm vi đã chốt."
        accepted_frames = {
            fid for fid in (self.gui.visible_full_id, getattr(self.gui, "last_full_id", None))
            if type(fid) is int
        }
        if type(frame_id) is not int or frame_id not in accepted_frames:
            return False, "READBACK_REQUIRED: frame_id cũ hoặc không khớp ảnh toàn cảnh hiện tại; hãy chụp lại trước khi thao tác."
        if self.states.get(rid) in ("requested", "uncertain"):
            return False, f"READBACK_REQUIRED: mã `{rid}` đang ở trạng thái chưa rõ sau thao tác trước; đọc lại trước khi bấm tiếp."
        if self.states.get(rid) == "confirmed":
            return False, f"ALREADY_CONFIRMED: mã `{rid}` đã được xác nhận lưu; không bấm lặp."
        self.active_record_id = rid
        self.active_record_frame = frame_id
        return True, ""

    def export_confirmed_summary(self) -> dict:
        """Export ONLY confirmed decisions (never unconfirmed/requested/uncertain rows) before timeout."""
        approved = sorted(k for k, v in self.readback.items() if v.get("status") == "approved")
        rejected = {k: v.get("reason", "") for k, v in sorted(self.readback.items()) if v.get("status") == "rejected"}
        return {
            "scoped": len(self.scope),
            "confirmed_count": len(self.readback),
            "missing": sorted(k for k in self.scope if k not in self.readback),
            "approved_ids": approved,
            "rejected_map": rejected,
            "approved_amount": sum(row["amount"] for row in self.readback.values() if row["status"] == "approved"),
            "rejected_count": len(rejected),
            "complete": self.issue() is None,
        }

    def issue(self) -> str | None:
        if not self.scope:
            if not self.required:
                return None
            return "Chưa lập danh sách mã cần xử lý bằng gui_ledger từ ảnh toàn cảnh."
        uncertain = sorted(k for k, st in self.states.items() if st == "uncertain" and k not in self.readback)
        if uncertain:
            return (
                "Có mã trạng thái chưa rõ sau thao tác ghi: " + ", ".join(uncertain[:16])
                + ". KHÔNG gửi/bấm lần hai! Hãy chụp toàn cảnh mới (observation='full') để kiểm tra trạng thái thực tế trước."
            )
        missing = self.scope.keys() - self.readback.keys()
        if missing:
            return ("Còn mã chưa đối chiếu trạng thái sau ghi: " + ", ".join(sorted(missing)[:16]) +
                    ". Dùng desktop_gui(action='screenshot', observation='full'), đọc cột trạng thái, rồi gọi "
                    "gui_ledger(action='verify', frame_id, rows) trong lượt tiếp theo.")
        return None

    def summary(self):
        requested_ids = [k for k in self.scope if self.states.get(k) == "requested" and k not in self.readback]
        uncertain_ids = [k for k in self.scope if self.states.get(k) == "uncertain" and k not in self.readback]
        result = {
            "scoped": len(self.scope),
            "read_back": len(self.readback),
            "missing": [k for k in self.scope if k not in self.readback],
            "requested_ids": requested_ids,
            "uncertain_ids": uncertain_ids,
            "approved_amount": sum(row["amount"] for row in self.readback.values() if row["status"] == "approved"),
            "rejected_count": sum(row["status"] == "rejected" for row in self.readback.values()),
            "complete": self.issue() is None,
        }
        if uncertain_ids or requested_ids:
            result["next_action_hint"] = (
                "CHỈ chụp/đọc lại trạng thái thực tế trên màn hình cho các mã chưa xác nhận; KHÔNG bấm gửi lần hai."
            )
        return result

    @staticmethod
    def _rows(rows):
        if not isinstance(rows, list) or not 1 <= len(rows) <= 150:
            raise ValueError("Cần danh sách từ 1 đến 150 mã bản ghi.")
        keyed = {}
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Mỗi mục phải có mã và số tiền.")
            key, amount = row.get("id"), row.get("amount")
            if not isinstance(key, str) or not re.fullmatch(r"[\w.-]{1,64}", key) or type(amount) is not int or amount < 0:
                raise ValueError("Mã hoặc số tiền không hợp lệ.")
            if key in keyed:
                raise ValueError("Trùng mã trong cùng một lượt.")
            keyed[key] = row
        return keyed

    async def execute(self, args: dict, *, timeout_seconds: float = 45.0):
        action = args.get("action")
        try:
            if action in ("start", "verify"):
                frame_id = args.get("frame_id")
                accepted_frames = {
                    fid for fid in (self.gui.visible_full_id, getattr(self.gui, "last_full_id", None))
                    if type(fid) is int
                }
                if type(frame_id) is not int or frame_id not in accepted_frames:
                    raise ValueError("Chụp toàn cảnh mới và dùng frame_id của đúng màn hình vừa đọc.")
                rows = self._rows(args.get("rows"))
                if action == "start":
                    scope = {key: row["amount"] for key, row in rows.items()}
                    conflicts = [k for k, amt in scope.items() if k in self.scope and self.scope[k] != amt]
                    if conflicts:
                        raise ValueError("Danh sách phạm vi đã chốt; kiểm tra lại mã trước khi tiếp tục.")
                    if not self.scope:
                        self.scope, self.scope_frame = scope, frame_id
                    else:
                        self.scope.update(scope)
                        self.scope_frame = max(self.scope_frame, frame_id)
                    req_dept = str(args.get("department") or "").strip()
                    if req_dept and not self.expected_dept:
                        self.expected_dept = req_dept
                    for key, row in rows.items():
                        row_dept = str(row.get("dept") or row.get("department") or "").strip()
                        if self.expected_dept and row_dept and row_dept.lower() != self.expected_dept.lower():
                            raise ValueError(f"OUT_OF_SCOPE: mã {key} thuộc phòng `{row_dept}`, không phải `{self.expected_dept}`.")
                        if row_dept:
                            self.scope_depts[key] = row_dept
                        self.states.setdefault(key, "unwritten")
                        if row.get("evidence"):
                            self.decisions.setdefault(key, {})["evidence"] = str(row["evidence"])[:200]
                    self.counters["gui_ledger_scope"] = len(self.scope)
                else:
                    if not self.scope or frame_id <= self.scope_frame:
                        raise ValueError("Cần ảnh mới sau khi đã chốt phạm vi và thực hiện thao tác.")
                    pending = {}
                    for key, row in rows.items():
                        status, reason = row.get("status"), row.get("reason", "")
                        if key not in self.scope or self.scope[key] != row["amount"]:
                            raise ValueError(f"Mã hoặc số tiền khác với phạm vi ban đầu: {key}.")
                        if status not in ("approved", "rejected") or not isinstance(reason, str) or len(reason) > 80:
                            raise ValueError("Trạng thái đọc lại hoặc lý do không hợp lệ.")
                        if (status == "rejected" and not reason.strip()) or (status == "approved" and reason):
                            raise ValueError("Chỉ mục từ chối cần lý do.")
                        record = {"id": key, "amount": row["amount"], "status": status, "reason": reason}
                        if key in self.readback and any(self.readback[key][f] != v for f, v in record.items()):
                            raise ValueError(f"Bằng chứng mới mâu thuẫn với lần đọc trước: {key}.")
                        entry = {**record, "frame_id": frame_id, "state": "confirmed"}
                        if row.get("evidence"):
                            entry["evidence"] = str(row["evidence"])[:200]
                        pending[key] = entry
                    self.readback.update(pending)
                    for key in pending:
                        self.states[key] = "confirmed"
                    self.counters["gui_ledger_verified"] = len(self.readback)
            elif action in ("mark_requested", "mark_uncertain"):
                if not self.scope:
                    raise ValueError("Cần lập phạm vi bằng start trước khi đánh dấu thao tác ghi.")
                rows = self._rows(args.get("rows"))
                target_state = "requested" if action == "mark_requested" else "uncertain"
                for key, row in rows.items():
                    if key not in self.scope or self.scope[key] != row["amount"]:
                        raise ValueError(f"Mã hoặc số tiền khác với phạm vi ban đầu: {key}.")
                    if key not in self.readback:
                        self.states[key] = target_state
                    meta = self.decisions.setdefault(key, {})
                    if row.get("decision"):
                        meta["decision"] = str(row["decision"])[:40]
                    if row.get("evidence"):
                        meta["evidence"] = str(row["evidence"])[:200]
            elif action != "summary":
                raise ValueError("Hành động sổ GUI không hợp lệ.")
        except ValueError as exc:
            return ToolResult(str(exc), is_error=True)
        value = self.summary()
        value["records"] = list(self.readback.values())[-12:]
        return ToolResult("Đối chiếu từ mã và trạng thái model đọc trên ảnh. " + json.dumps(value, ensure_ascii=False))
