import json
import time

from vnpt_harness.core.task_state import TaskState
from vnpt_harness.tools.mailbox_inventory import MailboxInventory
from vnpt_harness.tools.mailbox_scan import mailbox_seeds, scan

ROOT = "http://shop.local:8080"


def test_mailbox_seed_comes_from_task_and_visible_routes():
    task = f"Đọc hộp thư bên trong ứng dụng {ROOT}/admin."
    routes = [ROOT + "/mail", "http://erp.local:8080/mail", ROOT + "/admin/orders"]
    assert mailbox_seeds(task, routes) == [ROOT + "/mail", ROOT + "/admin"]
    assert mailbox_seeds(task.replace("hộp thư", "bảng giá"), routes) == []


def test_scan_preserves_message_and_file_provenance(tmp_path):
    pages = {
        "/mail": '''<a href="/mail?id=001">Đơn trước</a><a href="/mail?page=2" rel="next">Trang sau</a>
                    <a href="/mail?delete=1&id=001">Xóa</a>''',
        "/mail?page=2": '<a href="/mail/002">Đơn mới</a><a href="http://other.local/mail/003">Ngoài app</a>',
        "/mail?id=001": '<h1>Đơn trước</h1><p>Thân thư</p><a href="/attachments/one">PL-001.csv</a>',
        "/mail/002": '''<p>Nhận ngày 16/08</p><script>window.private = true;</script>
                        <a href="/attachments/one">PL-001.csv</a><a href="/download/bad.pdf">bad.pdf</a>''',
        "/attachments/one": b"sku,qty\nA,2\n",
        "/download/bad.pdf": b"<html>not a pdf</html>",
    }
    fetched = []

    def fetch(url, limit, deadline):
        path = url.removeprefix(ROOT)
        fetched.append(path)
        body = pages[path]
        return url, "text/html" if isinstance(body, str) else "application/octet-stream", (
            body.encode() if isinstance(body, str) else body
        )

    result = scan([ROOT + "/mail"], fetch, tmp_path, 10)
    assert result["listing_seen"] and result["pending_pages"] == 0
    assert [m["url"] for m in result["mail"]] == [ROOT + "/mail?id=001", ROOT + "/mail/002"]
    assert fetched == ["/mail", "/mail?id=001", "/attachments/one", "/mail?page=2", "/mail/002", "/download/bad.pdf"]
    first, last = result["mail"]
    assert "private" not in last["body"] and "Thân thư" in first["body"]
    assert result["files"] == result["attachment_errors"] == 1
    assert last["attachments"][1]["error"] == "unexpected_content"
    assert first["attachments"][0] == last["attachments"][0]
    assert list(tmp_path.glob("*/PL-001.csv"))[0].read_bytes() == b"sku,qty\nA,2\n"
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest == result and manifest["mail"][0]["attachments"][0]["path"].endswith("PL-001.csv")


async def test_inventory_paginates_and_marks_partial_text():
    class FakeWeb:
        async def collect_mailbox(self, seeds, timeout_seconds):
            messages = [{"url": ROOT + f"/mail/{i}", "body": "x" * 1800, "subject": str(i), "body_clipped": False}
                        for i in range(5)]
            return {"mail": messages, "pages": 7, "listing_seen": True, "files": 3,
                    "pending_pages": 0, "attachment_errors": 1, "errors": []}

    state = TaskState(time.monotonic() + 45)
    tool = MailboxInventory(FakeWeb(), [ROOT + "/mail"], state)
    assert "manifest_path" in await tool.prime(2)
    index = json.loads((await tool.execute({})).content.splitlines()[-1])
    assert len(index["index"]) == 5 and "mail" not in index
    payload = json.loads((await tool.execute({"offset": 0})).content.splitlines()[-1])
    assert len(payload["mail"]) == payload["next_offset"] == 4
    assert payload["mail"][0]["body_clipped"]
    detail = json.loads((await tool.execute({"message_url": ROOT + "/mail/0"})).content.splitlines()[-1])
    assert len(detail["mail"][0]["body"]) == 1800 and not detail["mail"][0]["body_clipped"]
    assert state.counters["mail_prefetch_messages"] == 5
    assert state.counters["mail_prefetch_files"] == 3
    assert state.counters["mail_inventory_calls"] == 3
