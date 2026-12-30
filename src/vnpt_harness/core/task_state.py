"""Private to one Harbor trial. The trace only receives bounded counters."""
from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field

from vnpt_harness.core.progress_guard import ProgressGuard
from vnpt_harness.memory.document_memory import DocumentMemory


@dataclass
class TaskState:
    deadline: float
    memory: DocumentMemory = field(default_factory=DocumentMemory)
    guard: ProgressGuard = field(default_factory=ProgressGuard)
    requirements: dict = field(default_factory=dict)
    counters: Counter = field(default_factory=Counter)
    transactions: dict = field(default_factory=dict)
    checked: set = field(default_factory=set)
    seen: set = field(default_factory=set)
    workflow_results: dict = field(default_factory=dict)
    prep_s: float = 0
    inventory: str = ""
    started_cpu: float = field(default_factory=time.process_time)
    telemetry: object = None
    gui_ledger: object = None
    b2b_answer: dict | None = None

    @property
    def remaining(self):
        return max(0, self.deadline - time.monotonic())

    def observe(self, tool, args, result):
        hit = bool(result.metadata.get("cache_hit"))
        self.counters["cache_hits"] += int(hit)
        self.counters["recovered"] += int(bool(result.metadata.get("recovered")))
        self.counters["tool_errors"] += int(result.is_error)
        if tool == "desktop_gui" and (view := result.metadata.get("gui_view")):
            self.counters["gui_" + view] += 1
            self.counters["gui_pixels"] += result.metadata.get("gui_pixels", 0)
            self.counters["gui_source_pixels"] += result.metadata.get("gui_source_pixels", 0)
        if tool == "python_exec" and not result.is_error and result.content.startswith("PERIOD_LEDGER"):
            self.counters["period_ledger_reports"] += 1
        path = args.get("path", "")
        if tool in ("write_file", "python_exec", "bash", "desktop_gui", "biz_http"):
            self.checked.clear()
        if tool == "verify_artifact" and not result.is_error and isinstance(path, str):
            self.checked.add(path)
        key = (tool, str(args)[:500], hash(result.content), tuple(hash(i.data_b64) for i in result.images))
        if hit or result.is_error or key in self.seen:
            self.guard.stalled += 1
        else:
            self.guard.stalled = 0
        self.seen.add(key)

    def hint(self):
        phase = self.guard.phase(self.remaining)
        todo = sorted(set(self.requirements["outputs"]) - self.checked)
        msg = f"\nCòn {int(self.remaining)}s, pha {phase}. Tệp cần xác minh: {todo}."
        if self.guard.stalled >= 2:
            msg += " Hai lượt công cụ thiếu tiến triển. Đổi cách làm, không lặp thao tác đã lưu."
        if self.gui_ledger and (defect := self.gui_ledger.issue()):
            msg += " " + defect
        if phase in ("execute", "verify", "final") or self.guard.forecast > 40:
            msg += " Gộp tính toán, ghi kết quả đủ căn cứ và đọc lại ngay. Không quét thêm cả thư mục."
        return msg

    def metrics(self):
        return {"profile": self.requirements.get("capabilities", {}), "preparation_s": round(self.prep_s, 2),
                "host_cpu_s": round(time.process_time()-self.started_cpu, 3),
                "documents_extracted": self.memory.indexed, "memory_hits": self.memory.hits,
                "validated_files": len(self.checked), "progress": self.guard.summary(),
                "gateway": self.telemetry.summary() if self.telemetry else {}, "counters": dict(self.counters)}
