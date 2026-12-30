"""Tests for v0.16.0 P0 T08, T09, T10: HTML price evidence, negative HTML guards, baseline/readback, keyed idempotency."""

from __future__ import annotations

import json
from pathlib import Path

from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.verifier import TwoStageVerifier
from vnpt_harness.tools.batch_http import KeyedWriteLedger, capture_baseline
from vnpt_harness.tools.verifier_probe import (
    _read_price_ledger,
    _reconcile_price_report_with_ledger,
    extract_html_price_rows,
    record_price_evidence,
)


def test_t08_html_three_layouts_and_json_api_record_before_after(tmp_path: Path):
    ledger = tmp_path / "ledger.jsonl"

    # Layout 1: ERP HTML table with reordered columns (Giá bán BEFORE Giá nhập, Vietnamese formatting)
    erp_html_before = """
    <html><body>
      <table>
        <tr><th>Tên hàng</th><th>Giá bán</th><th>Mã VT</th><th>Giá nhập</th></tr>
        <tr><td>Sản phẩm A</td><td>120.000 đ</td><td>SP1001</td><td>80.000</td></tr>
        <tr><td>Sản phẩm B</td><td>250.000 đ</td><td>SP1002</td><td>190.000</td></tr>
      </table>
    </body></html>
    """
    erp_html_after = """
    <html><body>
      <table>
        <tr><th>Tên hàng</th><th>Giá bán</th><th>Mã VT</th><th>Giá nhập</th></tr>
        <tr><td>Sản phẩm A</td><td>135.000 đ</td><td>SP1001</td><td>90.000</td></tr>
        <tr><td>Sản phẩm B</td><td>250.000 đ</td><td>SP1002</td><td>200.000</td></tr>
      </table>
    </body></html>
    """
    record_price_evidence("GET", "http://shop.local:8080/erp?m=hang-hoa", html_text=erp_html_before, ledger_file=str(ledger))
    record_price_evidence("POST", "http://shop.local:8080/erp?m=hang-hoa&id=SP1001", form_data=b"gia_nhap=90000&gia_ban=135000", ledger_file=str(ledger))
    record_price_evidence("POST", "http://shop.local:8080/erp?m=hang-hoa&id=SP1002", form_data=b"gia_nhap=200000&gia_ban=250000", ledger_file=str(ledger))
    record_price_evidence("GET", "http://shop.local:8080/erp?m=hang-hoa", html_text=erp_html_after, ledger_file=str(ledger))

    # Layout 2: Product management HTML detail edit form (SKU in query ?ma=...)
    form_before = """
    <html><body>
      <form method="POST" action="/quan-ly/hang-hoa/xem?ma=SP2001">
        <label>Giá nhập</label><input name="gia_nhap" value="50.000" />
        <label>Giá bán</label><input name="gia_ban" value="75.000" />
      </form>
    </body></html>
    """
    form_after = """
    <html><body>
      <form method="POST" action="/quan-ly/hang-hoa/xem?ma=SP2001">
        <label>Giá nhập</label><input name="gia_nhap" value="55.000" />
        <label>Giá bán</label><input name="gia_ban" value="85.000" />
      </form>
    </body></html>
    """
    record_price_evidence("GET", "http://shop.local:8080/quan-ly/hang-hoa/xem?ma=SP2001", html_text=form_before, ledger_file=str(ledger))
    record_price_evidence("POST", "http://shop.local:8080/quan-ly/hang-hoa/xem?ma=SP2001", form_data="gia_nhap=55000&gia_ban=85000", ledger_file=str(ledger))
    record_price_evidence("GET", "http://shop.local:8080/quan-ly/hang-hoa/xem?ma=SP2001", html_text=form_after, ledger_file=str(ledger))

    # Layout 3: JSON API flow (/api/v1/products/...)
    record_price_evidence("GET", "http://shop.local:8080/api/v1/products/SP3001", payload={"sku": "SP3001", "cost": 10000, "price": 15000}, ledger_file=str(ledger))
    record_price_evidence("POST", "http://shop.local:8080/api/v1/products/SP3001/price", ledger_file=str(ledger))
    record_price_evidence("GET", "http://shop.local:8080/api/v1/products/SP3001", payload={"sku": "SP3001", "cost": 12000, "price": 18000}, ledger_file=str(ledger))

    # Layout 4: ERP editable HTML table where price cells are <input name="GN[SKU]" value="..."> inside <td>
    erp_input_before = """
    <html><body><table>
      <tr><th>Mã VT</th><th>Tên</th><th>Giá nhập</th><th>Giá bán</th></tr>
      <tr><td>SP576752</td><td>Sữa tắm</td><td><input name="GN[SP576752]" value="85600" /></td><td><input name="GB[SP576752]" value="107000" /></td></tr>
    </table></body></html>
    """
    erp_input_after = """
    <html><body><table>
      <tr><th>Mã VT</th><th>Tên</th><th>Giá nhập</th><th>Giá bán</th></tr>
      <tr><td>SP576752</td><td>Sữa tắm</td><td><input name="GN[SP576752]" value="95000" /></td><td><input name="GB[SP576752]" value="118000" /></td></tr>
    </table></body></html>
    """
    record_price_evidence("GET", "http://shop.local:8080/erp?m=hang-hoa&loc=SP576752", html_text=erp_input_before, ledger_file=str(ledger))
    record_price_evidence("POST", "http://shop.local:8080/erp", form_data=b"m=hang-hoa&loc=SP576752&GN%5BSP576752%5D=95000&GB%5BSP576752%5D=118000", ledger_file=str(ledger))
    record_price_evidence("GET", "http://shop.local:8080/erp?m=hang-hoa&loc=SP576752", html_text=erp_input_after, ledger_file=str(ledger))

    state = _read_price_ledger(ledger)
    assert set(state.keys()) == {"SP1001", "SP1002", "SP2001", "SP3001", "SP576752"}
    assert state["SP576752"] == ({"sku": "SP576752", "price": 107000, "cost": 85600}, {"sku": "SP576752", "price": 118000, "cost": 95000})
    assert state["SP1001"] == ({"sku": "SP1001", "price": 120000, "cost": 80000}, {"sku": "SP1001", "price": 135000, "cost": 90000})
    assert state["SP2001"] == ({"sku": "SP2001", "price": 75000, "cost": 50000}, {"sku": "SP2001", "price": 85000, "cost": 55000})
    assert state["SP3001"] == ({"sku": "SP3001", "price": 15000, "cost": 10000}, {"sku": "SP3001", "price": 18000, "cost": 12000})

    # Reconcile exact report -> 0 issues!
    good_report = {
        "da_doi_gia_ban": ["SP1001", "SP2001", "SP3001", "SP576752"],
        "giu_gia_ban": [{"ma_hang": "SP1002", "ma_ly_do": "KHONG_GIAM_GIA_BAN"}],
    }
    assert _reconcile_price_report_with_ledger(good_report, state, "answer.json") == []

    # Catch 1 wrong SKU / swapped group even when total lengths match!
    bad_report = {
        "da_doi_gia_ban": ["SP1001", "SP1002", "SP3001", "SP576752"],
        "giu_gia_ban": [{"ma_hang": "SP2001", "ma_ly_do": "KHONG_GIAM_GIA_BAN"}],
    }
    issues = _reconcile_price_report_with_ledger(bad_report, state, "answer.json")
    assert len(issues) >= 2


def test_t08_html_negative_guards_reject_login_missing_cols_duplicates_and_arbitrary():
    # 1. Login page with password field
    login_html = """
    <html><body>
      <form method="POST" action="/login">
        <input name="username" value="SP1001" />
        <input type="password" name="password" value="123456" />
        <input name="gia_ban" value="100000" /><input name="gia_nhap" value="50000" />
      </form>
    </body></html>
    """
    assert extract_html_price_rows(login_html, url="http://shop.local:8080/erp?id=SP1001") == []

    # 2. Supplier table (missing price & cost columns)
    supplier_html = "<table><tr><th>Mã</th><th>Tên nhà cung cấp</th></tr><tr><td>NCC-1</td><td>ABC</td></tr></table>"
    assert extract_html_price_rows(supplier_html, url="http://shop.local:8080/erp?m=ncc") == []

    # 3. Duplicate conflicting SKU on same page -> reject entire ambiguous response!
    dup_conflict_html = """
    <table>
      <tr><th>Mã VT</th><th>Giá nhập</th><th>Giá bán</th></tr>
      <tr><td>SP9999</td><td>10000</td><td>20000</td></tr>
      <tr><td>SP9999</td><td>10000</td><td>25000</td></tr>
    </table>
    """
    assert extract_html_price_rows(dup_conflict_html, url="http://shop.local:8080/erp?m=hang-hoa") == []

    # 4. Arbitrary non-product HTML
    assert extract_html_price_rows("<html><body><h1>Hello</h1><p>100000</p></body></html>") == []


def test_t09_t10_baseline_immutability_and_keyed_write_ledger_prevents_duplicates(tmp_path: Path):
    base_file = tmp_path / "base.json"
    b1 = capture_baseline([{"sku": "SP1", "price": 100}], save_path=base_file)
    # Second call with mutated price MUST NOT overwrite original pre-write baseline
    b2 = capture_baseline([{"sku": "SP1", "price": 200}], save_path=base_file)
    assert b1 == b2 == {"SP1": {"sku": "SP1", "price": 100}}

    # KeyedWriteLedger prevents duplicate inventory vouchers / warranty replies after timeout
    kw = KeyedWriteLedger(tmp_path / "kw.json")
    kw.register_scope({
        "TICKET-1": {"action": "close_and_reply", "recipient": "a@example.com"},
        "TICKET-2": {"action": "reply_only", "recipient": "b@example.com"},
    })
    assert kw.can_submit("TICKET-1") is True

    # Mid-run timeout -> mark_submitted(outcome="uncertain") -> can_submit MUST be False until readback!
    kw.mark_submitted("TICKET-1", outcome="uncertain", recipient="a@example.com", source_message_id="MSG-10", error="ReadTimeout")
    assert kw.can_submit("TICKET-1") is False
    assert kw.summary()["uncertain"] == ["TICKET-1"]
    assert kw.summary()["can_finalize"] is False

    # Reload from disk simulates retry/compaction recovery -> still blocked!
    kw_reloaded = KeyedWriteLedger(tmp_path / "kw.json")
    assert kw_reloaded.can_submit("TICKET-1") is False

    # Readback outbox confirms TICKET-1 was actually sent -> transitions to confirmed without resending!
    kw_reloaded.mark_readback("TICKET-1", exists=True, observed={"recipient": "a@example.com", "reply_to": "MSG-10"}, matches_expected=True)
    assert kw_reloaded.can_submit("TICKET-1") is False
    assert kw_reloaded.summary()["confirmed"] == ["TICKET-1"]

    # If TICKET-2 readback shows NOT applied after uncertain error, only then can it be submitted
    kw_reloaded.mark_submitted("TICKET-2", outcome="uncertain", error="ConnectionReset")
    assert kw_reloaded.can_submit("TICKET-2") is False
    kw_reloaded.mark_readback("TICKET-2", exists=False)
    assert kw_reloaded.can_submit("TICKET-2") is True
    kw_reloaded.mark_submitted("TICKET-2", outcome="confirmed", record_id="OUT-2")
    assert kw_reloaded.summary()["can_finalize"] is True


async def test_t09_verifier_separates_missing_evidence_forbidding_resend_from_contradiction(tmp_path: Path):
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "answer.json").write_text(json.dumps({"da_doi_gia_ban": ["SP1"], "giu_gia_ban": []}), encoding="utf-8")

    async def remote_missing():
        return {
            "issues": ["`answer.json`: 1 mã thiếu GET trước ghi hoặc GET đọc lại sau lần ghi cuối: ['SP1']."],
            "evidence_blocks": [],
        }

    v = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Cập nhật giá và ghi /app/output/answer.json",
        contract=TaskContract(deliverables=["/app/output/answer.json"]),
        router=None,
        enable_critic=False,
        remote_stage_a_checker=remote_missing,
    )
    res = await v.verify_before_finish(in_wrapup=False, current_turn=5)
    assert res.passed is False
    assert res.verification_status == "missing_evidence"
    assert "TUYỆT ĐỐI KHÔNG gửi lại lệnh ghi" in res.feedback_prompt

    async def remote_contradiction():
        return {
            "issues": ["`answer.json`: 1 mã đã đổi giá nhưng thiếu trong `da_doi_gia_ban`: ['SP2']."],
            "evidence_blocks": [],
        }

    v2 = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Cập nhật giá và ghi /app/output/answer.json",
        contract=TaskContract(deliverables=["/app/output/answer.json"]),
        router=None,
        enable_critic=False,
        remote_stage_a_checker=remote_contradiction,
    )
    res2 = await v2.verify_before_finish(in_wrapup=False, current_turn=5)
    assert res2.passed is False
    assert res2.verification_status == "failed"
    assert "mâu thuẫn" in res2.feedback_prompt
