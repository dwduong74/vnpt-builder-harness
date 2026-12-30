from __future__ import annotations

import io
import json
import time
import zipfile
from types import SimpleNamespace

import pytest
from PIL import Image

from vnpt_harness.core.progress_guard import ProgressGuard
from vnpt_harness.core.task_state import TaskState
from vnpt_harness.core.workflow_executor import LocalWorkflow, transaction_verify
from vnpt_harness.memory.document_memory import DocumentMemory
from vnpt_harness.tools import local_data as data
from vnpt_harness.tools import offline_worker as worker
from vnpt_harness.tools.document_cache import DocumentCache
from vnpt_harness.tools.local_sources import archive_inspect, email_extract
from vnpt_harness.tools.visual_extract import layout
from vnpt_harness.types import ToolResult


@pytest.mark.parametrize("seconds", [30, 60, 100, 150])
def test_slow_models_keep_reserve(seconds):
    guard = ProgressGuard()
    guard.record(seconds)
    assert 120 <= guard.reserve <= 150 and guard.forecast == seconds
    assert guard.request_budget(250) <= 250-guard.reserve
    assert guard.request_budget(140) <= 80
    assert guard.request_budget(11) == 0
    assert guard.phase(29) == "final"


def test_document_scope_citation_and_invalidation(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "ROOTS", (tmp_path,))
    p = tmp_path / "a.txt"
    p.write_text("Tối đa 500.000 đồng CT02\nGiao 12/12/2026", encoding="utf8")
    q = tmp_path / "b.txt"
    q.write_bytes(p.read_bytes())
    mem = DocumentMemory()
    snap = worker.snapshot({"paths": [str(tmp_path)]})
    assert len(snap["blobs"]) == 1
    mem.ingest(snap)
    assert mem.find(str(p), ["toi da"])["matches"] == 1
    assert mem.find(str(q), ["12/12/2026"])["matches"] == 1
    assert mem.summary()[1]["duplicate_of"] == str(p)
    mem.record_fields(str(p), "p1", {"total": 99})
    assert mem.facts(str(q), "p1")["total"] == 99
    assert not DocumentMemory().facts(str(q), "p1")
    rule = {"page": "text", "line": 1, "quote": "Tối đa 500.000 đồng", "decision": "review",
            "op": ">", "field": "tong", "value": 500000}
    assert data.policy_extract(mem, str(p))["clauses"][0]["codes"] == ["CT02"]
    assert data.apply_policy([{"tong": 600000}, {}], [rule], mem, str(p))["unresolved"] == [1]
    p.write_text("Other", encoding="utf8")
    mem.ingest(worker.snapshot({"paths": [str(tmp_path)]}))
    assert not mem.facts(str(p), "p1")
    with pytest.raises(ValueError):
        data.apply_policy([], [rule], mem, str(p))


def test_table_and_money():
    rows = [{"sku": "A", "n": 2, "date": "2026-02-02"}, {"sku": "A", "n": 3, "date": "2026-03-03"}]
    assert data.table_reconcile(rows, ["sku"], "sum", value="n")["rows"][0]["n"] == "5"
    assert data.table_reconcile(rows, ["sku"], "latest", effective="date", cutoff="2026-02-26")["rows"] == rows[:1]
    assert data.table_reconcile(rows, ["sku"], "join", right=rows)["unresolved"]
    assert data.table_reconcile(rows, ["sku"], "anti", right=rows) == {"rows": [], "unresolved": []}
    assert data.number("1.200.500,60 đ", ",") == data.number("1200500.60")
    assert data.financial_check(rows, [{"op": "multiply", "a": "$n", "b": 2, "out": "gross"},
                                      {"op": "multiply", "a": "$gross", "b": "0.875", "out": "net"},
                                      {"op": "round", "a": "$net", "mode": "half_up", "places": 0, "out": "final"}],
                                expected=9)["total"] == "9"
    with pytest.raises(ValueError):
        data.number("10,10,10")


def test_ledger_never_asserts_unobserved_transactions():
    before = [{"id": 1, "status": "pending"}, {"id": 2}]
    target = [{"id": 1, "status": "paid"}]
    ledger = {}
    assert transaction_verify(ledger, before, target, before)["unresolved"]
    assert transaction_verify(ledger, before, target, target)["unresolved"]
    assert not ledger
    post = target + before[1:]
    assert not transaction_verify(ledger, before, target, post)["unresolved"]
    assert transaction_verify(ledger, before, target, post)["records"][0]["already_done"]


def test_archive_and_mail():
    def archive(name):
        f = io.BytesIO()
        with zipfile.ZipFile(f, "w") as z:
            z.writestr(name, "x")
            z.writestr("b.txt", "x")
        return f.getvalue()
    assert archive_inspect(archive("a.txt"))["entries"]["b.txt"]["duplicate_of"] == "a.txt"
    for name in ("../file", "C:/bad.txt", "auth.json"):
        with pytest.raises(ValueError):
            archive_inspect(archive(name))
    assert email_extract(b"Subject: PO-123\n\nHello")["codes"] == ["PO-123"]
    assert email_extract(b"<script>x</script><p>Test</p>", ".html")["body"] == "Test"


def test_image_changes():
    def raw(rgb):
        f = io.BytesIO()
        Image.new("RGB", (60, 50), rgb).save(f, "PNG")
        return f.getvalue()
    assert layout(raw("white"), raw("white"))[1]["changed_bbox"] is None
    assert layout(raw("black"), raw("white"))[1]["changed_bbox"] == (0, 0, 60, 50)


async def test_workflow_stops_before_uncertain_or_duplicate_writes():
    state = TaskState(time.monotonic()+585, requirements={"outputs": ["/app/output/out.json"]})
    calls = []

    class Registry:
        async def execute(self, name, args, **kwargs):
            calls.append(name)
            return ToolResult(content="OK")

    tool = LocalWorkflow(state, Registry(), None)
    steps = [{"id": "s1", "tool": "table_reconcile", "args": {"rows": [{"sku": "SP1", "n": 2}],
              "keys": ["sku"], "op": "sum", "value": "n"}},
             {"id": "s2", "tool": "financial_check", "args": {"rows": {"ref": "s1.rows"},
              "operations": [{"op": "multiply", "a": "$n", "b": 500, "out": "total"}], "expected": 900}},
             {"id": "s3", "tool": "write_file", "args": {"path": "/app/output/out.json", "content": {"ref": "s2.rows"}}}]
    assert (await tool.execute({"steps": steps})).is_error and not calls
    steps[1]["args"]["expected"] = 1000
    assert not (await tool.execute({"steps": steps})).is_error
    assert (await tool.execute({"steps": steps})).is_error
    assert calls == ["write_file", "verify_artifact"]
    assert (await tool.execute({"steps": [{"tool": "bash", "id": "x"}]})).is_error


async def test_fallback_and_memory_read():
    state = TaskState(time.monotonic()+585)
    path = "/app/files/a.pdf"
    state.memory.ingest({"documents": [{"path": path, "digest": "abc", "stamp": [1], "type": "pdf"}],
                         "blobs": {"abc": [["p1", "X"*100, False], ["p2", "", False]]}})
    cache = DocumentCache(None, state=state)
    for question in ("A", "B"):
        answer = await cache.from_memory("inspect_document", {"path": path, "page_range": "1", "question": question},
                                         [(path, [1])], 5)
        assert json.loads(answer.content.splitlines()[-1])["pages_unread"] == [2]
    assert not state.memory.text_result(path)
    async def crop(args, timeout_seconds):
        return ToolResult(content="page")
    cache.crop = SimpleNamespace(execute=crop)
    result = await cache.from_memory("view_image", {"path": path}, [(path, [1])], 5)
    assert result.metadata["recovered"]
    assert await cache.from_memory("inspect_document", {"path": path}, [(path, [2])], 5) is None
    assert not state.memory.units(path)


@pytest.mark.parametrize("failure", ["timeout", "429"])
async def test_attempt_counters_and_in_task_retries(monkeypatch, failure):
    import httpx
    from openai import RateLimitError

    from vnpt_harness.llm.gateway import OpenAIGatewayProvider
    from vnpt_harness.types import ModelTier, TokenUsage

    gateway = OpenAIGatewayProvider(base_url="http://mock", api_key="test", client=object(),
                                    max_retries=2, min_call_interval_sec=0, cooldown_interval_sec=0)
    async def call(**kwargs):
        if not gateway.telemetry.retries:
            if failure == "timeout":
                raise TimeoutError("test")
            response = httpx.Response(429, request=httpx.Request("POST", "http://mock"), headers={"Retry-After": "1"})
            raise RateLimitError("rate limit", response=response, body=None)
        return SimpleNamespace(usage=TokenUsage(10, 10))
    monkeypatch.setattr(gateway, "_call_streaming", call)
    monkeypatch.setattr(gateway, "_call_non_streaming", call)
    tier = ModelTier.SWIFT if failure == "timeout" else ModelTier.PRO
    await gateway.complete(model="mock", tier=tier, messages=[], system_prompt="", max_tokens=80)
    metrics = gateway.telemetry.summary()
    assert metrics["requests"] == 2 and metrics["retries"] == 1 and metrics["backoff_s"] >= 0.99
    assert metrics["timeouts"] == int(failure == "timeout") and metrics["rate_limits"] == int(failure == "429")


async def test_duplicate_batch_with_identical_bytes_uses_one_image():
    import base64

    from vnpt_harness.tools.remote_tools import RemoteBatchVisionTool

    buf = io.BytesIO()
    Image.new("RGB", (30, 30), "red").save(buf, format="PNG")
    items = [{"label": f"{n}.png", "b64": base64.b64encode(buf.getvalue()).decode()} for n in range(4)]
    async def run(**kwargs):
        return SimpleNamespace(stdout=json.dumps({"items": items}), return_code=0)
    reads = []
    async def flash(**kwargs):
        reads.append(len(kwargs["images"]))
        return "OK"
    tool = RemoteBatchVisionTool(SimpleNamespace(exec=run), router=SimpleNamespace(offload_flash=flash),
                                 state=TaskState(time.monotonic()+580))
    for _ in range(2):
        result = await tool.execute({"paths": ["/app/files"], "question": "qty"})
        assert "Coverage: 4/4" in result.content
    assert reads == [1]


def test_timeout_streak_and_report_reserve():
    guard = ProgressGuard()
    assert guard.retry_decision(240, 80)
    assert guard.retry_decision(155, 80)
    guard.consecutive_timeouts = 0
    assert guard.retry_decision(81, 50)
    assert not guard.retry_decision(15, 50)


async def test_mail_label_before_send():
    from vnpt_harness.tools.mail_contract import check_reply, required_label
    from vnpt_harness.tools.remote_tools import RemoteBizHttpTool

    label = required_label("Trả lời có dòng nhãn:\n  `Ngày hẹn: DD/MM/YYYY`.")
    assert label == "Ngày hẹn"
    check_reply({"body": "Kính gửi\nNgày hẹn: 20/03/2027", "in_reply_to": "m1"}, label)
    tool = RemoteBizHttpTool(None, reply_label=label)
    for body in ("Ngày hẹn:", "**Ngày hẹn:** 20/03", "Ngày hẹn: x\nNgày hẹn: y"):
        result = await tool.execute({"url": "http://mail.local", "method": "POST",
                                    "form_data": {"in_reply_to": "m1", "body": body}})
        assert result.is_error and "Chưa gửi" in result.content
