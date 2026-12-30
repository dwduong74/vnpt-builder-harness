from __future__ import annotations

import io

import pytest
from PIL import Image

from vnpt_harness.tools.b2b_ledger import price_order, remaining
from vnpt_harness.tools.b2b_orders import inquiry_only, matches_answer, revision_attachments
from vnpt_harness.tools.document_grid import group_short_pdf_pages
from vnpt_harness.tools.image_utils import encode_image_bytes


def test_warehouse_revisions_and_received_are_scoped():
    def event(sku, warehouse, revision, status, quantity, date="2026-11-04"):
        return {"sku": sku, "kho": warehouse, "lan": revision, "duyet": status,
                "so_luong_chot": quantity, "hieu_luc": date}

    def delivery(order, sku, warehouse, status, quantity):
        return {"don goc": order, "ma hang": sku, "kho": warehouse, "trang thai": status,
                "ngay": "2026-11-04", "so luong": quantity}

    baseline = {"A": 12, "B": 5, "C": 10}
    revisions = [
        event("A", "hub", 1, "DA_CHOT", 17),
        event("A", "hub", 2, "DA_CHOT", 25),
        event("A", "hub", 3, "HUY_DIEU_CHINH", 0),
        event("A", "hub", 4, "DA_CHOT", 99, "2026-11-05"),
        event("A", "branch", 1, "DA_CHOT", 8),
        event("A", "branch", 2, "DU_THAO", 99),
        event("B", "branch", 1, "DA_CHOT", 30),
        event("B", "branch", 2, "DA_CHOT", 0),
        event("C", "branch", 1, "DA_CHOT", 6),
    ]
    deliveries = [
        delivery("ref", "A", "hub", "DA_NHAN", 3),
        delivery("ref", "A", "branch", "DANG_GIAO", 7),
        delivery("old", "A", "branch", "DA_NHAN", 6),
        delivery("ref", "B", "branch", "DA_NHAN", 5),
        delivery("ref", "C", "hub", "DA_NHAN", 16),
    ]
    assert remaining(baseline, revisions[::-1], deliveries, reference="ref", base_warehouse="hub",
                     cutoff="2026-11-04") == {"A": 22, "B": 5, "C": 6}


def test_order_prices_use_effective_group_and_availability():
    products = {
        "A": {"prices": {"dai ly": 1000}, "available": True},
        "B": {"prices": {"dai ly": 2000}, "available": True},
    }
    lines = [{"sku": "A", "qty": 3, "quoted_price": 1100}, {"sku": "B", "qty": 2}]
    items, mismatch, refused = price_order(lines, {"A": 8, "B": 2}, products, "dai ly", {"B": False})
    assert items == [{"sku": "A", "qty": 8, "price": 1000}]
    assert mismatch == ["A"] and refused == ["B"]
    _, mismatch, refused = price_order(lines, {"A": 3, "B": 2}, products, "dai ly", {"B": False}, quote_only=True)
    assert mismatch == refused == []


def test_short_pdf_sheet_preserves_page_labels_and_keeps_other_documents_separate():
    stream = io.BytesIO()
    Image.new("RGB", (600, 180), "white").save(stream, format="PNG")
    attachment = encode_image_bytes(stream.getvalue(), prefer_png=True)
    labels = ["a.pdf#page1", "a.pdf#page2", "a.pdf#page3", "b.pdf#page1", "b.pdf#page3", "x.png"]
    grouped = group_short_pdf_pages([(name, attachment) for name in labels], 1280)
    assert [ref for refs, _ in grouped for ref in refs] == labels
    assert [len(refs) for refs, _ in grouped] == [3, 1, 1, 1]
    assert grouped[0][1].height == 606


def test_latest_amendment_is_kept_when_model_points_to_original_order():
    amendment = {"label": "PL-new.csv", "path": "/tmp/new.csv"}
    messages = {
        "original": {"customer": "buyer", "attachments": [{"label": "order.pdf"}]},
        "followup": {"customer": "buyer", "attachments": [amendment]},
    }
    assert revision_attachments({"message": "followup", "revision_message": "original"}, messages) == [amendment]


def test_price_only_inquiry_and_checked_artifact_are_protected():
    message = {"subject": "Hỏi giá", "body": "Báo giá giúp, bên tôi chưa đặt hàng ngay.", "attachments": []}
    assert inquiry_only(message)
    assert not inquiry_only({**message, "body": message["body"] + " Xin báo tổng tiền cho 10 bộ."})
    expected = {"gia_lech": ["A"], "khong_nhan": []}
    assert matches_answer('{"khong_nhan":[],"gia_lech":["A"]}', expected)
    assert not matches_answer('{"khong_nhan":["B"],"gia_lech":["A"]}', expected)



@pytest.mark.asyncio
async def test_shop_orders_read_only_get_retry_and_no_false_write_lock() -> None:
    import time

    from vnpt_harness.tools.b2b_app import Progress, ShopOrders
    from vnpt_harness.types import ToolResult

    calls: list[dict] = []

    class FlakyGetBiz:
        async def execute(self, args, *, timeout_seconds=45.0, _same_origin=False):
            calls.append({"args": dict(args), "timeout": timeout_seconds})
            if len(calls) == 1:
                return ToolResult(content="timeout", is_error=True)
            return ToolResult(
                content="HTTP 200 | GET http://shop.local:8080/admin/orders | Content-Type: text/html\n<html><body>ok</body></html>",
                is_error=False,
            )

    app = ShopOrders(FlakyGetBiz(), "http://shop.local:8080")
    # Empty Progress entry created before any POST must NOT lock replanning
    app.progress["KH-201"] = Progress()
    assert app.has_attempted_writes() is False

    # Read-only GET retries once on transient failure and uses up to 20s timeout
    page = await app._page("http://shop.local:8080/admin/orders", time.monotonic() + 30.0)
    assert len(calls) == 2
    assert calls[0]["timeout"] == 20
    assert page.url == "http://shop.local:8080/admin/orders"

    # Once any write is attempted (before_orders / order_url / attempted_lines / reply_attempted), lock engages
    app.progress["KH-201"].before_orders = {"DH-1"}
    assert app.has_attempted_writes() is True
