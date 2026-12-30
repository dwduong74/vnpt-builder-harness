"""Tests for v0.16.0 P1 T11-T16: content-hash cache, doc_table deskew/no-loop, receipt amount-vs-words, B2B effective date/provenance, zero-refund & xlsx formula checks."""

from __future__ import annotations

import base64
import io
import json
import zipfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw

from vnpt_harness.tools.b2b_orders import B2BOrders, _updates_with_provenance
from vnpt_harness.tools.cpu_ocr import (
    parse_vietnamese_amount_words,
    reconcile_receipt_amount,
    validate_receipt_rows,
)
from vnpt_harness.tools.document_grid import read_grid
from vnpt_harness.tools.offline_documents import OfflineDocuments
from vnpt_harness.tools.offline_worker import fingerprint
from vnpt_harness.tools.verifier_probe import (
    _analyze_db_diff_jsonl,
    audit_xlsx_formula_values,
    check_zero_value_refund_vouchers,
)


def test_t11_content_hash_fingerprint_distinguishes_same_name_same_size_different_content(tmp_path: Path, monkeypatch):
    # Monkeypatch safe_path to allow tmp_path
    import vnpt_harness.tools.offline_worker as ow

    monkeypatch.setattr(ow, "safe_path", lambda p: Path(p))
    f = tmp_path / "doc.txt"
    f.write_bytes(b"ABCD1234")
    st1 = fingerprint({"paths": [str(f)]})
    orig_stat = f.stat()

    # Overwrite with SAME size and restore SAME mtime -> content hash MUST still change stamp!
    f.write_bytes(b"WXYZ9876")
    import os

    os.utime(f, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
    st2 = fingerprint({"paths": [str(f)]})
    assert st1["stamp"] != st2["stamp"]


async def test_t12_doc_table_stops_repeating_failed_page_and_handles_skewed_grid():
    # 1. Slightly tilted ruled table (1.5 deg) should still be detected by read_grid deskew fallback
    img = Image.new("RGB", (420, 260), "white")
    draw = ImageDraw.Draw(img)
    for y in (40, 90, 140, 190):
        draw.line((40, y, 360, y), fill="black", width=2)
    for x in (40, 140, 250, 360):
        draw.line((x, 40, x, 190), fill="black", width=2)
    skewed = img.rotate(1.5, resample=Image.Resampling.BICUBIC, expand=False, fillcolor="white")
    buf = io.BytesIO()
    skewed.save(buf, format="PNG")
    raster = {"path": "/app/files/skewed.pdf", "page": 1, "source_region": [0, 0, 420, 260], "source_size": [420, 260]}
    payload, _att = read_grid(buf.getvalue(), raster, {}, ocr_dir=None)
    assert payload["total_rows"] == 3
    assert payload["total_columns"] == 3

    # 2. Repeated doc_table call on a borderless page MUST NOT re-invoke worker a second time
    blank = Image.new("RGB", (200, 120), "white")
    bbuf = io.BytesIO()
    blank.save(bbuf, format="PNG")
    b64 = base64.b64encode(bbuf.getvalue()).decode("ascii")

    calls = 0

    class FakeWorker:
        async def run(self, req, timeout):
            nonlocal calls
            calls += 1
            return {"png": b64, "source_region": [0, 0, 200, 120], "source_size": [200, 120]}

    tool = OfflineDocuments(FakeWorker(), "doc_table")
    r1 = await tool.execute({"path": "/app/files/no_grid.pdf", "page": 2})
    assert r1.is_error is True
    assert calls == 1
    r2 = await tool.execute({"path": "/app/files/no_grid.pdf", "page": 2})
    assert r2.is_error is True
    assert "DỪNG gọi lại doc_table" in r2.content
    assert calls == 1  # Zero redundant worker calls!


def test_t13_vietnamese_amount_words_and_receipt_reconciliation():
    assert parse_vietnamese_amount_words("Một triệu chín trăm bảy mươi nghìn đồng") == 1_970_000
    assert parse_vietnamese_amount_words("Hai mươi ba triệu bốn trăm năm mươi nghìn đồng") == 23_450_000
    assert parse_vietnamese_amount_words("Một trăm mười nghìn đồng") == 110_000
    assert parse_vietnamese_amount_words("Hai trăm năm mươi nghìn đồng chẵn") == 250_000
    assert parse_vietnamese_amount_words("Ba mươi triệu sáu trăm năm mươi nghìn đồng") == 30_650_000

    # Disagreement: numeric misread as 5.970.000 vs words "Một triệu chín trăm bảy mươi nghìn đồng"
    rec = reconcile_receipt_amount("5.970.000", "Một triệu chín trăm bảy mươi nghìn đồng", prefer_words=True)
    assert rec["conflict"] is True
    assert rec["chosen_amount"] == 1_970_000
    assert rec["chosen_source"] == "words"
    assert rec["needs_targeted_crop"] is True

    # Leading-zero and duplicate receipt ID checks
    errs = validate_receipt_rows([
        {"so_phieu": "0480", "so_tien": 110000},
        {"so_phieu": "0480", "so_tien": 1970000},
        {"so_phieu": 481, "so_tien": 1970000},
    ])
    assert any("trùng số phiếu" in e for e in errs)
    assert any("không mất số 0 đầu" in e for e in errs)


async def test_t14_b2b_updates_effective_date_and_brief_preserves_internal_attachment_bodies():
    messages = {
        "m1": {"message": "m1", "customer": None, "timestamp": "2026-05-10 08:00", "subject": "Đổi nhóm giá", "body": "KH-204 sang Dự án", "attachments": [{"label": "tb.pdf", "path": "/tmp/tb.pdf"}]},
        "m2": {"message": "m2", "customer": None, "timestamp": "2026-05-10 09:00", "subject": "Đổi nhóm giá ngày mai", "body": "KH-204 sang Lẻ từ 2026-05-11", "attachments": []},
    }
    buyers = {"KH-204": {"name": "Cong ty X", "email": "x@ex.com", "group": "dai ly"}}

    # Effective date > cutoff_day is ignored instead of overriding active group!
    eff, prov, ignored = _updates_with_provenance(
        [
            {"message": "m1", "customer": "KH-204", "value": "du an", "effective_date": "2026-05-10"},
            {"message": "m2", "customer": "KH-204", "value": "le", "effective_date": "2026-05-11"},
        ],
        messages,
        buyers,
        "customer",
        {"le", "dai ly", "du an"},
        cutoff_day="2026-05-10",
    )
    assert eff == {"KH-204": "du an"}
    assert prov["KH-204"]["message"] == "m1"
    assert len(ignored) == 1 and ignored[0]["message"] == "m2"

    # _brief() MUST retain body for non-customer emails even when they carry attachments
    fake_b2b = B2BOrders(
        cfg={"day": "2026-05-10", "entry": "http://shop.local:8080", "workbook": "/app/files/bang_gia.xlsx", "send_replies": True},
        mailbox=SimpleNamespace(snapshot={}),
        state=SimpleNamespace(counters=Counter(), remaining=300.0),
        biz=object(),
        writer=object(),
    )
    fake_b2b.sources = ({"products": {}, "customers": buyers, "deliveries": [], "has_delivery_ledger": False}, messages, {})
    brief = await fake_b2b._brief()
    m1_brief = next(m for m in brief["messages"] if m["message"] == "m1")
    assert "KH-204 sang Dự án" in m1_brief["body"]


def test_t15_t16_zero_value_refund_voucher_and_missing_xlsx_formula_cache(tmp_path: Path):
    # T15: Detect 0-value refund vouchers in db_diff
    db_raw = "\n".join([
        json.dumps({"table": "refunds", "op": "insert", "row": {"id": "RF-1", "amount": 500000}}),
        json.dumps({"table": "refunds", "op": "insert", "row": {"id": "RF-2", "amount": 0}}),
    ])
    analysis = _analyze_db_diff_jsonl(db_raw)
    refund_issues = check_zero_value_refund_vouchers(analysis)
    assert len(refund_issues) == 1
    assert "RF-2" in refund_issues[0]

    # T16: Detect formula cell with missing cached <v> in XLSX (never silently treat as 0)
    xlsx_path = tmp_path / "payroll.xlsx"
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        '<row r="2"><c r="B2"><f>SUM(C2:E2)</f><v>15000000</v></c>'
        '<c r="F2"><f>B2*0.1</f></c></row>'
        '</sheetData></worksheet>'
    )
    with zipfile.ZipFile(xlsx_path, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    xlsx_issues = audit_xlsx_formula_values(xlsx_path)
    assert len(xlsx_issues) == 1
    assert "sheet1!F2" in xlsx_issues[0]
