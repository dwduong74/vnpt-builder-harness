from __future__ import annotations

import base64
import io
import json
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from PIL import Image, ImageDraw

from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.verifier import TwoStageVerifier
from vnpt_harness.tools import offline_worker as worker
from vnpt_harness.tools.offline_documents import contact_sheet, register_offline_tools
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.tools.remote_tools import RemoteBatchVisionTool, RemoteInspectDocumentTool


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "ROOTS", (tmp_path,))
    return tmp_path


def test_search_vietnamese_duplicate_and_bad_file(inputs):
    for name in ("a.txt", "b.txt"):
        (inputs / name).write_text("Đối chiếu\nĐiện lạnh AB-01\n", encoding="utf-8")
    (inputs / "bad.png").write_text("<html>not an image</html>")
    (inputs / "secret.txt").touch()
    data = worker.scan({"mode": "doc_search", "paths": [str(inputs)], "terms": ["dien lanh"]})
    assert data["total"] == 3
    doc, dup, broken = data["documents"]
    assert doc["hits"] == [["text", 2, "Điện lạnh AB-01"]]
    assert dup["duplicate_of"] == doc["path"]
    assert broken["error"] == "invalid_signature"


def test_office_text_and_extension_mismatch(inputs):
    path = inputs / "sample.jpg"
    with ZipFile(path, "w") as z:
        z.writestr("word/document.xml", '<w:document xmlns:w="test"><w:p><w:t>Phiếu </w:t>'
                   '<w:t>giao hàng</w:t></w:p></w:document>')
    data = worker.scan({"mode": "doc_search", "paths": [str(path)], "terms": ["PHIEU GIAO"]})
    doc, = data["documents"]
    assert doc["type"] == "docx" and doc["wrong_extension"]
    assert doc["matches"] == 1


def test_file_bounds_and_no_external_reads(inputs):
    for name in ("../outside.txt", ".env", "credentials.csv", "api-keys.txt", "sub/.private/a.pdf"):
        with pytest.raises(ValueError):
            worker.safe_path(str(inputs / name))
    with pytest.raises(ValueError):
        worker.safe_path(str(inputs.parent / "unrelated.pdf"))
    for n in range(34):
        (inputs / f"file-{n:02}.txt").write_text(str(n))
    req = {"mode": "doc_index", "paths": [str(inputs)]}
    page = worker.scan(req)
    assert 1 <= page["next_offset"] <= 32
    next_page = worker.scan({**req, "offset": page["next_offset"]})
    assert len(page["documents"]) + len(next_page["documents"]) == 34


def test_pdf_page_ids_and_short_pages(inputs, monkeypatch):
    path = inputs / "sample.pdf"
    path.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(worker, "run_cpu", lambda cmd: b"Pages: 3" if cmd[0] == "pdfinfo" else
                        ("a" * 70 + "\f\f" + "b" * 50 + " Đơn số 123\f").encode())
    result = worker.scan({"mode": "doc_search", "paths": [str(path)], "terms": ["don so"]})
    doc, = result["documents"]
    assert doc["pages"] == 3 and doc["check_visual"] == ["p2"]
    assert doc["hits"][0][:2] == ["p3", 1]


def test_catalog_preserves_pdf_slot_order_and_is_partial_on_corrupt_pdf(inputs, monkeypatch):
    for name in ("01.pdf", "03.pdf"):
        (inputs / name).write_bytes(b"%PDF-1.4")
    (inputs / "02.pdf").write_bytes(b"invalid")
    buf = io.BytesIO()
    Image.new("RGB", (640, 104), "white").save(buf, format="JPEG")

    def render(cmd):
        assert cmd[0] == "pdftoppm" and "-singlefile" in cmd
        return buf.getvalue()

    monkeypatch.setattr(worker, "run_cpu", render)
    items = worker.catalog({"paths": [str(inputs)]})["items"]
    assert [r["slot"] for r in items] == [1, 2, 3]
    assert "error" in items[1] and items[2]["path"].endswith("03.pdf")
    image, = contact_sheet(items, catalog=True)
    assert image.width == 1364 and image.height == 220
    assert not any("jpeg" in r for r in items)


async def test_harbor_worker_lazy_upload_and_partial_coverage(tmp_path):
    class Env:
        uploads = 0

        async def upload_file(self, source_path, target_path):
            assert source_path.name == "offline_worker.py"
            self.uploads += 1

        async def exec(self, command, timeout_sec):
            if "vh_offline_docs.py" in command:
                req = json.loads(base64.b64decode(command.split()[-1]))
                assert req["mode"] in ("doc_search", "doc_index", "stamp")
                payload = {"documents": [{"path": "quy_trinh.pdf"}]}
            else:
                payload = {"total_pages": 3, "selected_pages": [2], "scan_pages": [],
                           "text": "page two", "images": []}
            return SimpleNamespace(return_code=0, stdout=json.dumps(payload))

    env = Env()
    registry = ToolRegistry()
    register_offline_tools(registry, env)
    assert env.uploads == 0
    assert {s.name for s in registry.list_specs()} == {
        "doc_index", "doc_search", "doc_preview", "doc_catalog", "doc_crop", "doc_table",
    }
    v = TwoStageVerifier(cwd=tmp_path, task_text="Đọc quy trình.", contract=TaskContract())
    for name in ("doc_index", "doc_search"):
        args = {"paths": ["/app/files"], "terms": ["quy trình"]}
        res = await registry.execute(name, args)
        assert not res.is_error
        v.note_tool_execution(name, args, res.content, False)
    assert env.uploads == 1
    assert v.pending_evidence_issues()  # previews cannot satisfy the policy gate
    result = await RemoteInspectDocumentTool(env).execute({"path": "test.pdf", "page_range": "2"})
    assert '"pages_read": [2]' in result.content and '"pages_unread": [1, 3]' in result.content
    for page in (2, 1, 3):
        v._update_pending_coverage("inspect_document", {"path": "test.pdf"}, {
            "pages_read": [page], "pages_unread": sorted({1, 2, 3} - {page}),
        })
        if page == 1:
            assert v._pending_coverage["test.pdf"]["pages_unread"] == [3]
    assert not v._pending_coverage


async def test_doc_table_crop_pagination_and_missing_grid():
    image = Image.new("RGB", (350, 350), "white")
    draw = ImageDraw.Draw(image)
    for y in range(10, 311, 30):
        draw.line((10, y, 300, y), fill="black")
    for x in (10, 100, 200, 300):
        draw.line((x, 10, x, 310), fill="black")
    draw.rectangle((247, 15, 266, 34), outline="black", width=2)
    draw.line([(252, 25), (255, 28), (262, 20)], fill="black", width=2)
    draw.point((279, 30), fill="black")
    draw.rectangle((247, 45, 266, 64), outline="black", width=2)
    draw.line([(252, 50), (261, 59)], fill="black", width=2)
    draw.line([(252, 59), (261, 50)], fill="black", width=2)
    src_size = [700, 700]

    class Env:
        async def upload_file(self, source_path, target_path):
            assert source_path.name == "offline_worker.py"

        async def exec(self, command, timeout_sec):
            args = json.loads(base64.b64decode(command.split()[-1]))
            if args["mode"] == "stamp":
                payload = {"stamp": "changed" if self.blank else "grid"}
            else:
                assert args["mode"] == "doc_table"
                payload = {"path": args["path"], "page": 1, "source_size": src_size,
                           "source_region": [175, 175, 525, 525]}
                raw = io.BytesIO()
                (Image.new("RGB", image.size, "white") if self.blank else image).save(raw, format="PNG")
                payload["png"] = base64.b64encode(raw.getvalue()).decode()
            return SimpleNamespace(return_code=0, stdout=json.dumps(payload))

        blank = False

    env = Env()
    registry = ToolRegistry()
    register_offline_tools(registry, env)
    args = {"path": "/app/files/ruled.png", "box": [250, 250, 750, 750],
            "columns": [1, 3], "checkbox_columns": [3]}
    first = await registry.execute("doc_table", args)
    assert not first.is_error and first.metadata["partial"] and len(first.images) == 1
    data = json.loads(first.content.split("\n", 1)[1])
    assert data["total_rows"] == 10 and data["total_columns"] == 3 and data["next_row_offset"] == 8
    left, right = data["rows"][0]["cells"]
    assert left["column"] == 1 and right["column"] == 3 and right["mark"] == "tick"
    assert data["rows"][1]["cells"][1]["mark"] == "cross"
    assert data["rows"][2]["cells"][1]["mark"] is None
    assert left["pixels"] == [12, 12, 99, 39] and left["box"] == [267, 267, 392, 306]
    last = await registry.execute("doc_table", {**args, "row_offset": 8})
    assert not last.is_error and not last.metadata["partial"]
    assert [r["row"] for r in json.loads(last.content.split("\n", 1)[1])["rows"]] == [9, 10]
    cached = await registry.execute("doc_table", {**args, "row_offset": 8})
    assert cached.metadata["cache_hit"]
    env.blank = True
    missing = await registry.execute("doc_table", {**args, "row_offset": 8})
    assert missing.is_error and "Không tìm được bảng kẻ liền" in missing.content
    await registry.close_all()


async def test_batch_vision_prepares_ruled_cells_and_keeps_source_fallback():
    plain = Image.new("RGB", (360, 480), "white")
    ruled = plain.copy()
    draw = ImageDraw.Draw(ruled)
    for y in (120, 165, 200, 235):
        draw.line((30, y, 320, y), fill="black")
    for x in (30, 120, 220, 320):
        draw.line((x, 120, x, 235), fill="black")
    items = []
    for name, image in (("table.png", ruled), ("plain.png", plain)):
        stream = io.BytesIO()
        image.save(stream, format="PNG")
        items.append({"label": name, "b64": base64.b64encode(stream.getvalue()).decode()})

    async def render(**kwargs):
        return SimpleNamespace(return_code=0, stdout=json.dumps({"items": items}), stderr="")

    calls = []

    async def flash(**kwargs):
        calls.append(kwargs)
        return "read"

    tool = RemoteBatchVisionTool(
        SimpleNamespace(exec=render), router=SimpleNamespace(offload_flash=flash), table_preview=True,
    )
    args = {"paths": ["/app/files"], "question": "Đọc mã hàng."}
    for mode, expected in (("auto", 1), ("full", 0)):
        result = await tool.execute({**args, "table_layout": mode})
        coverage = json.loads(result.content.split("[COVERAGE REPORT]\n", 1)[1].splitlines()[0])
        assert coverage["items_read"] == 2 and coverage["table_cells_prepared"] == expected
        assert len(calls[-1]["images"]) == 2
    assert [i.mime_type for i in calls[0]["images"]] == ["image/png", "image/jpeg"]
    assert "nguyên trang bên trái" in calls[0]["instruction"]
    assert [i.mime_type for i in calls[1]["images"]] == ["image/jpeg", "image/jpeg"]
