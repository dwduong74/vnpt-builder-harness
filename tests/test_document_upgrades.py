from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from vnpt_harness.tools import legacy_ocr
from vnpt_harness.tools import offline_worker as worker
from vnpt_harness.tools import xlsx_stdlib as excel
from vnpt_harness.tools.document_cache import CachedRead, DocumentCache, complete
from vnpt_harness.types import ToolResult


def test_cache_fingerprint_changes_on_edit_and_add(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "ROOTS", (tmp_path,))
    req = {"paths": [str(tmp_path)]}
    p = tmp_path / "sample.txt"
    p.write_text("123")
    before = worker.fingerprint(req)
    assert before["stamp"] and before == worker.fingerprint(req)
    p.write_text("12345")
    after = worker.fingerprint(req)
    assert before != after
    (tmp_path / "B.txt").write_text("abc")
    assert after != worker.fingerprint(req)


async def test_cached_read_is_scoped_and_uses_arguments():
    class Worker:
        stamp = "before"

        async def run(self, request, timeout):
            return {"stamp": self.stamp}

    class Tool:
        spec = SimpleNamespace(name="doc_search")
        calls = 0

        async def execute(self, args, *, timeout_seconds):
            self.calls += 1
            return ToolResult(content=str(self.calls))

    original = Tool()
    worker = Worker()
    tool = CachedRead(original, DocumentCache(worker))
    args = {"paths": ["/app/files"], "terms": ["a"]}
    one, two = await asyncio.gather(tool.execute(args), tool.execute(args))
    assert one.content == two.content == "1" and two.metadata["cache_hit"]
    two.content = "external edit"
    assert (await tool.execute(args)).content == "1"
    assert (await tool.execute({**args, "terms": ["b"]})).content == "2"
    worker.stamp = "changed"
    assert (await tool.execute(args)).content == "3"
    other_task = CachedRead(original, DocumentCache(worker))
    assert (await other_task.execute(args)).content == "4"


def test_cache_refuses_failures_and_partial_vision():
    assert not complete("doc_search", ToolResult("empty", is_error=True))
    assert not complete("doc_preview", ToolResult("some", metadata={"partial": True}))
    assert not complete("inspect_document", ToolResult('[COVERAGE REPORT]\n{"pages_unread":[2]}'))
    assert not complete("batch_vision_read", ToolResult('[COVERAGE REPORT]\n{"items_read":2,"total_items_rendered":3}'))
    assert complete("batch_vision_read", ToolResult('[COVERAGE REPORT]\n{"items_read":3,"total_items_rendered":3}'))
    cache = DocumentCache(None, limit=3)
    cache.put("a", ToolResult("ab"))
    cache.put("b", ToolResult("cd"))
    cache.put("c", ToolResult("abcd"))
    assert list(cache.entries) == ["b"] and cache.bytes == 2


@pytest.mark.parametrize("box", [[0, 0, 0, 500], [100, 0, 1, 5], [-1, 0, 10, 5], [0, 0, 1001, 10], [0, 0, 1.0, 4]])
def test_crop_rejects_bad_coords(tmp_path, monkeypatch, box):
    monkeypatch.setattr(worker, "ROOTS", (tmp_path,))
    path = tmp_path / "a.jpg"
    path.write_bytes(b"\xff\xd8\xff")
    with pytest.raises(ValueError, match="invalid_box"):
        worker.raster({"mode": "doc_crop", "path": str(path), "box": box})


def test_legacy_fails_closed_with_unrecognized_data(tmp_path):
    (tmp_path / "vie.traineddata").write_bytes(b"unknown")
    with pytest.raises(ValueError, match="legacy-only"):
        legacy_ocr.recognize(tmp_path, b"", "auto")


def test_excel_independent_total_and_required_formula(tmp_path):
    p = tmp_path / "amounts.xlsx"
    excel.write_new_xlsx(p, {"Hàng": [["SL", "Giá", "Tiền"], [2, 0.1, "=A2*B2"],
                                      [1, 0.1, "=A3*B3"], ["Tổng", None, "=SUM($C$2:C3)"]]})
    book = excel.read_xlsx(p)
    check = {"sheet": "Hàng", "range": "C2:C3", "total_cell": "C4", "expected": 0.3, "require_formula": True}
    audit = excel.validate_xlsx(book, ["Giá", "Tiền"], [check])
    assert not audit["issues"] and audit["formulas_checked"] == 3
    assert excel.validate_xlsx(book, ["Mã"])["issues"]
    assert excel.validate_xlsx(book, checks=[{**check, "expected": 4}])["issues"]
    book["Hàng"]["cells"]["C4"] = 0.4
    assert "giá trị lưu" in excel.validate_xlsx(book)["issues"][0]
    del book["Hàng"]["formulas"]["C4"]
    assert excel.validate_xlsx(book, checks=[check])["issue_count"] == 2


def test_excel_reports_invalid_ranges_and_unsupported_functions(tmp_path):
    p = tmp_path / "invalid.xlsx"
    excel.write_new_xlsx(p, {"S": [["=1/0", "=B1", "=#REF!+3", "=VLOOKUP(A1,B1:C1,2)", "100"]]})
    book = excel.read_xlsx(p)
    audit = excel.validate_xlsx(book)
    assert audit["issue_count"] == 3 and audit["formulas_unverified"] == 1
    for span in ("D1", "E1", "F1", "A3:A2", "A1:XFD999999"):
        assert excel.validate_xlsx(book, checks=[{"sheet": "S", "range": span, "expected": 100}])["issue_count"] == 4
