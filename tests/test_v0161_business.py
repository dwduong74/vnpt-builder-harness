"""Tests for A4: Business checks (policy codes, doc codes, notes filtering, stock cutoff, B2B threads)."""

from __future__ import annotations

from vnpt_harness.tools.business_checks import (
    check_doc_type_list,
    classify_b2b_customer_threads,
    extract_policy_reason_codes,
    filter_active_notes_orders,
    reconcile_stock_cutoff,
)


def test_extract_policy_reason_codes_from_regulation_and_missing_returns_empty() -> None:
    """A4 4.5 / K08: Extracts real policy codes without inventing any; returns empty when absent."""
    policy = """
    Thể lệ khuyến mãi:
    - Nếu mã chưa đến ngày hiệu lực: từ chối với mã lý do `CHUA_HIEU_LUC`.
    - Nếu không được cộng dồn với ưu đãi khác: từ chối với mã lý do `KHONG_CONG_DON`.
    - Nếu hết hạn: từ chối `HET_HAN`.
    """
    res = extract_policy_reason_codes(policy)
    assert res["source_found"] is True
    assert set(res["codes"]) >= {"CHUA_HIEU_LUC", "KHONG_CONG_DON", "HET_HAN"}
    assert "CHUA_DEN_HAN" not in res["codes"]

    empty = extract_policy_reason_codes("Văn bản chung không liệt kê mã lý do nào.")
    assert empty["source_found"] is False and empty["codes"] == []


def test_doc_type_code_vs_filename_stem_k09() -> None:
    """A4 4.1 / K09: Flags raw filename stems like tl_104_05 when document type codes are expected."""
    bad = check_doc_type_list(["tl_104_05", "tl_104_06", "GPKD"], allowed_codes=["GPKD", "BCTC", "HDTT"])
    assert len(bad) == 2
    assert check_doc_type_list(["GPKD", "BCTC", "HDTT"], allowed_codes=["GPKD", "BCTC", "HDTT"]) == []


def test_filter_active_notes_orders_preserves_zero_and_drops_negated_k07() -> None:
    """A4 4.4 / K07: Drops 'không chốt được' / cancelled orders, keeps active 0-value rows, flags dup IDs."""
    rows = [
        {"nv": "NV01", "so_don": "810", "gia_tri": 100000, "ghi_chu": "Đã giao"},
        {"nv": "NV02", "so_don": "820", "gia_tri": 0, "ghi_chu": "Hàng mẫu xác nhận"},
        {"nv": "NV03", "so_don": "830", "gia_tri": 500000, "ghi_chu": "Khách hẹn lại nhưng không chốt được"},
        {"nv": "NV04", "so_don": "840", "gia_tri": 200000, "ghi_chu": "Đã hủy đơn"},
        {"nv": "NV01", "so_don": "810", "gia_tri": 100000, "ghi_chu": ""},
    ]
    res = filter_active_notes_orders(rows)
    kept_ids = [r["so_don"] for r in res["kept"]]
    assert "830" not in kept_ids and "840" not in kept_ids
    assert "820" in kept_ids  # 0-valued active row preserved
    assert res["duplicate_ids"] == ["810"]
    assert len(res["excluded"]) == 2


def test_reconcile_stock_cutoff_k06_k12() -> None:
    """A4 4.2 / K06: Properly subtracts post-cutoff inbound/outbound movements to recover cutoff book qty."""
    # Current book = 120, but after cutoff there was +25 inbound and -5 outbound (net +20).
    # So book at cutoff was 100. Counted = 97 -> signed adjustment = -3.
    r = reconcile_stock_cutoff(
        book_qty=120,
        counted_qty=97,
        post_cutoff_movements=[{"signed_delta": 25}, {"signed_delta": -5}],
        unit_cost=50000,
    )
    assert r["cutoff_book_qty"] == 100
    assert r["adjustment"] == -3
    assert r["value_delta"] == -150000
    assert r["needs_adjustment"] is True


def test_classify_b2b_customer_threads_separates_price_inquiry_from_orders_k10_k11() -> None:
    msgs = [
        {"id": "M-1", "customer_id": "CUST-A", "date": "2026-08-15", "subject": "Đặt hàng đợt 1", "body": "Xin đặt 10 chiếc"},
        {"id": "M-2", "customer_id": "CUST-A", "date": "2026-08-16", "subject": "Chốt đơn bổ sung", "body": "Cập nhật số lượng"},
        {"id": "M-3", "customer_id": "CUST-B", "date": "2026-08-16", "subject": "Xin báo giá tham khảo", "body": "Chúng tôi chỉ hỏi giá sản phẩm"},
    ]
    res = classify_b2b_customer_threads(msgs)
    assert len(res["orders_to_reply"]) == 1
    assert res["orders_to_reply"][0]["customer"] == "cust-a"
    assert res["orders_to_reply"][0]["latest_id"] == "M-2"
    assert len(res["inquiries_skipped"]) == 1
    assert res["inquiries_skipped"][0]["customer"] == "cust-b"
