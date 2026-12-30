import base64
import io
import re
import time
import zlib
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.task_state import TaskState
from vnpt_harness.core.verifier import TwoStageVerifier
from vnpt_harness.tools.gui_ledger import GuiLedger
from vnpt_harness.tools.gui_panel import classic_scrollbar
from vnpt_harness.tools.mailbox_scan import fold
from vnpt_harness.tools.period_ledger import reconcile
from vnpt_harness.tools.period_scan import audit, profile
from vnpt_harness.tools.remote_tools import RemoteBizHttpTool, RemoteUnifiedGuiTool


def test_full_journal_includes_late_prior_adjustment_and_excludes_future_month():
    orders = [
        {"id": "a", "date": "2026-08-21", "group": "x"},
        {"id": "b", "date": "2026-09-10", "group": "y", "gross": 1000},
        {"id": "c", "eligible": False},
    ]
    ledger = [
        {"id": "1", "order_id": "a", "posted_at": "2026-09-06T08:00:00", "amount": 100},
        {"id": "2", "order_id": "b", "posted_at": "2026-10-05T23:59:00", "amount": 120},
        {"id": "3", "order_id": "b", "posted_at": "2026-10-06", "amount": 10},
        {"id": "4", "order_id": "c", "posted_at": "2026-09-03", "amount": 50},
    ]
    result = reconcile(orders, ledger, "2026-09", 5, expected_adjustments=4)
    assert result["net"] == 780
    assert result["carry_in"] == ["1"] and result["carry_out"] == ["3"]
    assert result["groups"] == {"x": -100, "y": 880}
    assert result["ineligible_adjustments"] == 1
    with pytest.raises(ValueError, match="source count"):
        reconcile(orders, ledger[1:], "2026-09", 5, expected_adjustments=4)
    with pytest.raises(ValueError, match="missing order"):
        reconcile(orders[1:], ledger, "2026-09", 5)


def test_period_audit_follows_visible_links_and_handles_incoming_prior_period_refund():
    base = "http://shop.local:8080"
    task = f"Tra cứu {base}/admin. (\x60net\x60) Doanh số thuần tháng 09/2026?"
    doc = ("Ngày giao. Đã giao. Tiền hàng không gồm phí vận chuyển. "
           "Khóa sổ hết ngày 05 của tháng kế tiếp. Phiếu hoàn lập sau ngày khóa sổ trừ vào tháng chứa ngày lập phiếu.")
    assert profile(task, [doc, doc.replace("05","06")], ["/app/output/result.json"], fold) is None
    spec = profile(task, [doc], ["/app/output/result.json"], fold)
    assert spec["field"] == "net" and spec["period"] == "2026-09"
    pages = {
        "/admin": SimpleNamespace(links=[("Đơn hàng", "/orders"), ("Phiếu hoàn tiền", "/refunds")], tables=[]),
        "/orders": SimpleNamespace(links=[("A","/orders/A"),("B","/orders/B")], tables=[
            [["Mã đơn","Mã khách","Trạng thái","Ngày giao"],
             ["A","X","Đã giao","2026-08-21"], ["B","Y","Đã giao","2026-09-05"]],
        ]),
        "/refunds": SimpleNamespace(links=[], tables=[
            [["Mã phiếu","Đơn","Số tiền","Tạo lúc"],["R-A","A","100 đ","2026-09-09"]],
        ]),
        "/orders/B": SimpleNamespace(links=[], tables=[[["SKU","Đơn giá","SL"],["ITEM", "1.000 ₫", "3"]]]),
    }
    calls = []

    def read(url):
        calls.append(url.removeprefix(base))
        return pages[calls[-1]], url

    value = audit(spec, read, fold, reconcile)
    assert value["net"] == 2900 and value["carry_in"] == ["R-A"]
    assert calls == ["/admin", "/orders", "/refunds", "/orders/B"]
    pages["/refunds"].links.append(("Trang sau", "/refunds?page=2"))
    with pytest.raises(ValueError, match="pagination"):
        audit(spec, read, fold, reconcile)


async def test_period_collector_fits_windows_docker_argument_limit():
    class Environment:
        async def exec(self, *, command, timeout_sec):
            assert len(command) < 20_000
            encoded = re.search(r"b64decode\('([^']+)", command)[1]
            source = zlib.decompress(base64.b64decode(encoded))
            compile(source, "period-audit", "exec")
            return SimpleNamespace(return_code=0, stdout='{"net":42}', stderr="")

    tool = RemoteBizHttpTool(Environment())
    result = await tool.collect_period({"url":"http://shop.local:8080/admin"}, timeout_seconds=23)
    assert result == {"net":42}


def test_classic_scrollbar_prefers_bevel_and_thumb_to_window_edge():
    img = Image.new("RGB", (500, 500), "#eeeeee")
    draw = ImageDraw.Draw(img)
    box = (120, 50, 460, 451)
    for y in (438, 450):
        draw.line((120, y, 459, y), fill="#818181", width=1)
        draw.line((120, y+1, 459, y+1), fill="#ffffff", width=1)
    draw.rectangle((120, 440, 459, 449), fill="#b2b2b2")
    draw.rectangle((151, 440, 320, 449), fill="#d9d9d9")
    draw.rectangle((0, 460, 499, 499), fill="#000000")
    bar = classic_scrollbar(img, box, "x")
    assert bar and bar.fixed == 444 and 231 < bar.thumb < 244
    assert bar.drag(True)["to_y"] == 444
    assert classic_scrollbar(img, (0, 0, 100, 300), "x") is None


async def test_gui_scope_requires_readback_for_every_id_and_sums_evidence(tmp_path):
    gui = SimpleNamespace(visible_full_id=1)
    state = TaskState(deadline=time.monotonic() + 120)
    ledger = GuiLedger(gui, state.counters)
    verifier = TwoStageVerifier(cwd=tmp_path, task_text="", contract=TaskContract(), gui_record_issue=ledger.issue)
    scope = {"action":"start", "frame_id":1, "rows":[{"id":"A1","amount":5},{"id":"B2","amount":7}]}
    assert not (await ledger.execute(scope)).is_error
    approved = {"id":"A1","amount":5,"status":"approved"}
    rejected = {"id":"B2","amount":7,"status":"rejected","reason":"LIMIT"}
    assert (await ledger.execute({"action":"verify","frame_id":1,"rows":[approved]})).is_error
    gui.visible_full_id = 2
    assert not (await ledger.execute({"action":"verify","frame_id":2,"rows":[approved]})).is_error
    assert any("B2" in issue for issue in verifier.pending_evidence_issues())
    wrong = {**rejected,"amount":8}
    assert (await ledger.execute({"action":"verify","frame_id":2,"rows":[wrong]})).is_error
    assert not (await ledger.execute({"action":"verify","frame_id":2,"rows":[rejected]})).is_error
    assert not verifier.pending_evidence_issues()
    assert ledger.summary()["approved_amount"] == 5 and ledger.summary()["rejected_count"] == 1


async def test_panel_collection_only_selects_explicit_rows_inside_list():
    buf = io.BytesIO()
    Image.new("RGB", (1280,800), "#e0e0e0").save(buf, format="PNG")
    png = base64.b64encode(buf.getvalue()).decode()
    executed = []

    class FakeGui(RemoteUnifiedGuiTool):
        async def _run_container_actions(self, actions, *, capture_screenshot, timeout_sec):
            assert capture_screenshot
            executed.extend(actions)
            return {"image_b64":png}

    tool = FakeGui(None, mode="x11_99")
    args = {"action":"inspect_panel", "region":[500,30,900,710],
            "list_region":[10,35,450,350], "targets":[[150,80],[150,104]]}
    result = await tool.execute(args)
    assert [a["type"] for a in executed] == ["click", "click"]
    assert len(result.images) == 2 and tool.visible_full_id is None
    assert (await tool.execute({**args, "targets":[[505,80]]})).is_error
    assert len(executed) == 2


async def test_batch_zoom_uses_capture_after_actions_and_never_runs_invalid_batch():
    buf = io.BytesIO()
    Image.new("RGB", (1280,800), "white").save(buf, format="PNG")
    png = base64.b64encode(buf.getvalue()).decode()
    observed = []

    class FakeGui(RemoteUnifiedGuiTool):
        async def _run_container_actions(self, actions, *, capture_screenshot, timeout_sec):
            observed.append((actions, capture_screenshot))
            return {"image_b64": png}

    gui = FakeGui(None, mode="x11_99")
    click = {"action":"click","x":150,"y":220}
    zoom = {"action":"zoom_region","x1":500,"y1":250,"x2":620,"y2":350}
    invalid = await gui.execute({"action":"batch", "actions":[zoom,click]})
    assert invalid.is_error and not observed
    batch = await gui.execute({"action":"batch", "actions":[click,zoom], "screenshot_after":False})
    assert not batch.is_error and batch.metadata["gui_view"] == "zoom"
    assert batch.images[0].width == 180 and batch.images[0].height == 150
    assert len(observed) == 1 and observed[0][0][0]["type"] == "click" and observed[0][1]
    assert gui.visible_full_id is None
