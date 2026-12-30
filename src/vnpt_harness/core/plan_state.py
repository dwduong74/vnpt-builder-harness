"""Pinned TaskContract & Working Plan state (inspired by harness-antigravity scope-establishment).

Keeps a compact, pinned structured contract (~150-250 tokens) of:
- exact deliverables (output files / web mutations)
- schema & format rules (JSON keys, CSV headers, rounding, sorting, UTF-8 diacritics)
- edge cases & ordered checklist steps
Never lost during 64K context compaction, and replaced in-place when updated so history doesn't bloat.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from vnpt_harness.tools.registry import BaseTool
from vnpt_harness.types import ToolResult, ToolSpec


@dataclass(slots=True)
class PlanStep:
    title: str
    status: str = "pending"  # pending | in_progress | done


@dataclass
class TaskContract:
    """Mutable task contract shared between UpdateTaskPlanTool, BuilderAgentLoop, and TwoStageVerifier."""

    goal_summary: str = ""
    deliverables: list[str] = field(default_factory=list)
    format_constraints: list[str] = field(default_factory=list)
    edge_cases: list[str] = field(default_factory=list)
    steps: list[PlanStep] = field(default_factory=list)
    verification_checks: list[str] = field(default_factory=list)
    updated_count: int = 0

    @property
    def is_populated(self) -> bool:
        return bool(self.goal_summary or self.deliverables or self.steps)

    def update_from_args(self, args: dict[str, Any]) -> None:
        if "goal_summary" in args and args["goal_summary"]:
            self.goal_summary = str(args["goal_summary"]).strip()
        if isinstance(args.get("deliverables"), list):
            self.deliverables = [str(x).strip() for x in args["deliverables"] if str(x).strip()]
        if isinstance(args.get("format_constraints"), list):
            self.format_constraints = [str(x).strip() for x in args["format_constraints"] if str(x).strip()]
        if isinstance(args.get("edge_cases"), list):
            self.edge_cases = [str(x).strip() for x in args["edge_cases"] if str(x).strip()]
        if isinstance(args.get("verification_checks"), list):
            self.verification_checks = [str(x).strip() for x in args["verification_checks"] if str(x).strip()]
        if isinstance(args.get("steps"), list):
            parsed_steps: list[PlanStep] = []
            for item in args["steps"]:
                if isinstance(item, dict) and item.get("title"):
                    st = str(item.get("status", "pending")).lower()
                    if st not in {"pending", "in_progress", "done"}:
                        st = "pending"
                    parsed_steps.append(PlanStep(title=str(item["title"]).strip(), status=st))
                elif isinstance(item, str) and item.strip():
                    parsed_steps.append(PlanStep(title=item.strip(), status="pending"))
            self.steps = parsed_steps
        self.updated_count += 1

    def to_pinned_block(self) -> str:
        """Render a compact Markdown block (~150-250 tokens) to inject into pinned context."""
        if not self.is_populated:
            return ""
        lines = ["[HỢP ĐỒNG NHIỆM VỤ & KẾ HOẠCH HIỆN TẠI (PINNED)]"]
        if self.goal_summary:
            lines.append(f"- Mục tiêu: {self.goal_summary}")
        if self.deliverables:
            lines.append(f"- Đầu ra bắt buộc: {', '.join(self.deliverables)}")
        if self.format_constraints:
            lines.append("- Ràng buộc định dạng/schema: " + " | ".join(self.format_constraints))
        if self.edge_cases:
            lines.append("- Lưu ý bẫy/ngoại lệ: " + " | ".join(self.edge_cases))
        if self.steps:
            step_strs = []
            for idx, s in enumerate(self.steps, 1):
                mark = "x" if s.status == "done" else (">" if s.status == "in_progress" else " ")
                step_strs.append(f"[{mark}] {idx}. {s.title}")
            lines.append("- Tiến độ: " + " ; ".join(step_strs))
        if self.verification_checks:
            lines.append("- Kiểm chứng trước khi dừng: " + " | ".join(self.verification_checks))
        return "\n".join(lines)


class UpdateTaskPlanTool(BaseTool):
    """Tool for locking in deliverables, format constraints, edge cases, and step progress."""

    def __init__(self, contract: TaskContract) -> None:
        self._contract = contract

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="update_task_plan",
            description=(
                "Ghim hoặc cập nhật Hợp đồng nhiệm vụ (deliverables, schema/format, edge cases, các bước thực hiện) "
                "để không bị quên yêu cầu nhỏ khi làm bài phức tạp. Có thể gọi song song cùng tool đọc đầu tiên ở Turn 1."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "goal_summary": {"type": "string", "description": "Tóm tắt 1 câu mục tiêu cốt lõi."},
                    "deliverables": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Danh sách đường dẫn tệp đầu ra chính xác (VD: ['output/bao_cao.json']) hoặc trạng thái web.",
                    },
                    "format_constraints": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Tên khóa JSON, tên cột CSV, kiểu số/chuỗi, làm tròn, sắp xếp, UTF-8 tiếng Việt.",
                    },
                    "edge_cases": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Các điều kiện lọc, xử lý null/đơn hủy/định dạng tiền tệ tiếng Việt...",
                    },
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "status": {"type": "string", "enum": ["pending", "in_progress", "done"]},
                            },
                            "required": ["title", "status"],
                        },
                        "description": "Danh sách 2-5 bước ngắn gọn.",
                    },
                    "verification_checks": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Các kiểm tra bắt buộc phải thỏa mãn trước khi kết thúc.",
                    },
                },
                "required": ["deliverables", "format_constraints"],
            },
        )

    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        self._contract.update_from_args(args)
        return ToolResult(content=f"Đã ghim Hợp đồng nhiệm vụ:\n{self._contract.to_pinned_block()}")
