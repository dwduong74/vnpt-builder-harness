"""Bounded per-task result cache for document tools. No persistent file cache."""
from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict
from copy import deepcopy

from vnpt_harness.tools.registry import BaseTool
from vnpt_harness.types import ToolResult


def complete(name, result):
    if result.is_error or not result.content.strip() or result.metadata.get("partial"):
        return False
    if name == "batch_vision_read" or "[COVERAGE REPORT]" in result.content:
        try:
            report = json.loads(result.content.split("[COVERAGE REPORT]\n", 1)[1].splitlines()[0])
        except (ValueError, IndexError):
            return False
        if not isinstance(report, dict) or any(report.get(k) for k in ("decode_errors", "missing", "truncated_count", "truncated_pages")):
            return False
        if name == "batch_vision_read":
            return bool(report.get("items_read")) and report["items_read"] == report.get("total_items_rendered")
        if report.get("pages_unread"):
            return False
    return True


class DocumentCache:
    def __init__(self, worker, limit=12 * 1024 * 1024, state=None):
        self.worker = worker
        self.state = state
        self.crop = None
        self.limit = limit
        self.bytes = 0
        self.entries = OrderedDict()

    async def stamp(self, name, args):
        paths = args.get("paths") or ([i.get("path") for i in args["items"]] if "items" in args else [args.get("path")])
        if not isinstance(paths, list) or not all(isinstance(p, str) and p.startswith("/") for p in paths):
            return None, []
        if any(any(c in p for c in "*?[") for p in paths):
            return None, []
        payload = await self.worker.run({"mode": "stamp", "paths": paths, "reader": name}, 3)
        return (payload.get("stamp") if isinstance(payload.get("stamp"), str) else None, payload.get("stats", []))

    async def from_memory(self, name, args, stats, timeout):
        if not self.state or not stats:
            return None
        memory = self.state.memory
        if name not in ("inspect_document", "doc_search", "view_image"):
            return None
        if name == "doc_search" and (len(stats) > 32 or args.get("offset")):
            return None
        sources = []
        for path, stamp in stats:
            row = memory.db.execute("SELECT stamp,kind FROM source WHERE path=?", (path,)).fetchone()
            if row and json.loads(row[0]) != stamp:
                memory.db.execute("DELETE FROM source WHERE path=?", (path,))
                row = None
            if not row:
                if name != "view_image" or not path.lower().endswith(".pdf"):
                    return None
                row = (None, "pdf")
            sources.append((path, row[1]))
        if name == "doc_search":
            records = []
            for path, kind in sources:
                data = memory.find(path, args.get("terms", []))
                if data is None:
                    return None
                records.append({**data, "type": kind})
            payload = json.dumps({"documents": records, "total": len(records), "next_offset": None,
                                  "errors": []}, ensure_ascii=False)
            if len(payload) <= 7000:
                return ToolResult("[Tìm trong lớp chữ, không phải bằng chứng đã đọc đủ]\n" + payload,
                                  metadata={"memory_hit": True})
        if len(sources) != 1 or args.get("path") != sources[0][0]:
            return None
        path, kind = sources[0]
        if name == "inspect_document":
            text = memory.text_result(path, args.get("page_range") or "")
            if text:
                return ToolResult(text, metadata={"memory_hit": True})
        if name == "view_image" and kind == "pdf" and self.crop:
            result = await self.crop.execute({"path": path, "page": 1, "box": [0, 0, 1000, 1000]},
                                             timeout_seconds=timeout)
            result.content = ("PDF hiển thị toàn trang 1. Dùng doc_crop với box 0–1000 cho vùng cụ thể, "
                              "inspect_document cho các trang khác.\n" + result.content)
            result.metadata["recovered"] = not result.is_error
            return result
        return None

    def put(self, key, result):
        size = len(result.content.encode()) + sum(len(img.data_b64) for img in result.images)
        if size > self.limit:
            return
        if key in self.entries:
            self.bytes -= self.entries.pop(key)[0]
        while self.entries and (self.bytes + size > self.limit or len(self.entries) >= 40):
            self.bytes -= self.entries.popitem(last=False)[1][0]
        self.entries[key] = (size, deepcopy(result))
        self.bytes += size


class CachedRead(BaseTool):
    def __init__(self, tool, cache):
        self.tool = tool
        self.cache = cache
        self.lock = asyncio.Lock()

    @property
    def spec(self):
        return self.tool.spec

    async def execute(self, args, *, timeout_seconds=45):
        async with self.lock:
            start = time.monotonic()
            try:
                stamp, stats = await self.cache.stamp(self.spec.name, args) if timeout_seconds > 4 else (None, [])
            except Exception:
                # Losing the optional change detector must not disable the original tool.
                stamp, stats = None, []
            key = (self.spec.name, json.dumps(args, sort_keys=True), stamp)
            if stamp and key in self.cache.entries:
                self.cache.entries.move_to_end(key)
                result = deepcopy(self.cache.entries[key][1])
                result.metadata["cache_hit"] = True
                return result
            remaining = max(1, timeout_seconds - (time.monotonic() - start))
            result = await self.cache.from_memory(self.spec.name, args, stats, remaining)
            if result is None:
                result = await self.tool.execute(args, timeout_seconds=remaining)
            if stamp and complete(self.spec.name, result):
                self.cache.put(key, result)
            return result

    async def close(self):
        await self.tool.close()
