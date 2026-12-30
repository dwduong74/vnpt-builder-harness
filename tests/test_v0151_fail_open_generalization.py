"""Tests for v0.15.1 Round 2 Fail-Open Generalization & Verifier Robustness."""

from __future__ import annotations

import importlib
import sys
import time
import types
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.task_state import TaskState
from vnpt_harness.core.verifier import (
    TwoStageVerifier,
    instruction_forbids_input_edits,
    instruction_requires_policy_read,
)
from vnpt_harness.llm.router import CriticVerdict
from vnpt_harness.tools.gui_ledger import GuiLedger
from vnpt_harness.tools.mailbox_scan import fold
from vnpt_harness.types import ImageAttachment


def _load_harbor_agent_module(monkeypatch: pytest.MonkeyPatch):
    """Import vnpt_harness.harbor_agent cleanly even when optional `harbor` isn't installed."""
    try:
        return importlib.import_module("vnpt_harness.harbor_agent")
    except ModuleNotFoundError as exc:
        if exc.name and not exc.name.startswith("harbor"):
            raise

    harbor_pkg = types.ModuleType("harbor")
    agents_pkg = types.ModuleType("harbor.agents")
    agents_base = types.ModuleType("harbor.agents.base")
    t2_pkg = types.ModuleType("harbor.agents.terminus_2")
    t2_mod = types.ModuleType("harbor.agents.terminus_2.terminus_2")
    env_pkg = types.ModuleType("harbor.environments")
    env_base = types.ModuleType("harbor.environments.base")
    models_pkg = types.ModuleType("harbor.models")
    models_agent = types.ModuleType("harbor.models.agent")
    models_ctx = types.ModuleType("harbor.models.agent.context")

    class _AgentCapabilities:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class _BaseAgent:
        def __init__(self, *args, **kwargs):
            pass

    class _Terminus2:
        MODEL_CONNECTION = object()

    class _BaseEnvironment:
        pass

    class _AgentContext:
        pass

    agents_base.AgentCapabilities = _AgentCapabilities
    agents_base.BaseAgent = _BaseAgent
    t2_mod.Terminus2 = _Terminus2
    env_base.BaseEnvironment = _BaseEnvironment
    models_ctx.AgentContext = _AgentContext

    for name, mod in (
        ("harbor", harbor_pkg),
        ("harbor.agents", agents_pkg),
        ("harbor.agents.base", agents_base),
        ("harbor.agents.terminus_2", t2_pkg),
        ("harbor.agents.terminus_2.terminus_2", t2_mod),
        ("harbor.environments", env_pkg),
        ("harbor.environments.base", env_base),
        ("harbor.models", models_pkg),
        ("harbor.models.agent", models_agent),
        ("harbor.models.agent.context", models_ctx),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "vnpt_harness.harbor_agent", raising=False)
    return importlib.import_module("vnpt_harness.harbor_agent")


class _PassCriticRouter:
    def __init__(self) -> None:
        self.critic_calls = 0

    async def run_critic(self, **_kwargs: Any) -> CriticVerdict:
        self.critic_calls += 1
        return CriticVerdict(passed=True, verdict="PASS")


# ---------------------------------------------------------------------------
# 1. Policy-read recognition across /app/... subfolders & tools
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("Áp dụng quy chế tại /app/tai_lieu/quy_che.pdf.", True),
        ("Đối chiếu quy trình tại /app/quy_dinh/sop.docx.", True),
        ("Xem policy trong /app/docs/rules.md trước khi duyệt.", True),
        ("Quy chế phê duyệt nằm ở /app/chia_se/noi_quy.html.", True),
        ("Quy chế nghỉ phép được lưu trữ trong hệ thống.", False),
    ],
)
def test_instruction_requires_policy_read_any_app_subfolder(prompt: str, expected: bool) -> None:
    assert instruction_requires_policy_read(prompt) is expected


@pytest.mark.parametrize(
    ("tool_name", "args", "output"),
    [
        ("doc_ocr", {"path": "/app/tai_lieu/quy_che.pdf", "pages": [1, 2]}, "Điều 1: Hạn mức chi 5 triệu"),
        ("doc_table", {"path": "/app/quy_dinh/bang_han_muc.pdf", "page": 1}, "R1 C1: Hạn mức"),
        (
            "python_exec",
            {"code": "import pypdf; r = pypdf.PdfReader('/app/tai_lieu/quy_che.pdf'); print(r.pages[0].extract_text())"},
            "Quy chế chi tiêu nội bộ",
        ),
        (
            "python_exec",
            {"code": "from pathlib import Path; print(Path('/app/docs/policy.md').read_text())"},
            "# Policy",
        ),
        (
            "python_exec",
            {"code": "import urllib.request; print(urllib.request.urlopen('http://erp.local:8080/chinh-sach').read())"},
            "<html>Chính sách đổi trả</html>",
        ),
        (
            "biz_http",
            {"method": "GET", "url": "http://erp.local:8080/policy"},
            "<html><h1>Quy trình phê duyệt</h1></html>",
        ),
        (
            "bash",
            {"command": "pdftotext /app/chia_se/quy_trinh.pdf -"},
            "Quy trình xử lý chứng từ",
        ),
        ("read_file", {"path": "/app/docs/procedure.txt"}, "Step 1: Verify ID"),
        ("inspect_document", {"path": "/app/quy_dinh/noi_quy.pdf"}, "Nội quy công ty"),
        ("batch_vision_read", {"paths": ["/app/tai_lieu/quy_che.pdf"], "question": "Đọc điều khoản"}, "Điều 1..."),
    ],
)
def test_policy_read_recognized_across_full_read_tools(
    tmp_path: Path,
    tool_name: str,
    args: dict[str, Any],
    output: str,
) -> None:
    v = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Đọc quy chế tại /app/tai_lieu/quy_che.pdf rồi ghi /app/output/answer.json.",
        contract=TaskContract(),
    )
    assert any("quy chế/quy trình" in iss for iss in v.pending_evidence_issues())
    v.note_tool_execution(tool_name, args, output, is_error=False)
    assert not any("quy chế/quy trình" in iss for iss in v.pending_evidence_issues())


def test_policy_read_recognizes_task_referenced_non_standard_filename(tmp_path: Path) -> None:
    v = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Đọc quy chế tại /app/tai_lieu/hd_2026.pdf rồi xử lý.",
        contract=TaskContract(),
    )
    v.note_tool_execution("doc_ocr", {"path": "/app/tai_lieu/hd_2026.pdf", "pages": [1]}, "Điều 1: Hạn mức 10 triệu", False)
    assert not any("quy chế/quy trình" in iss for iss in v.pending_evidence_issues())


@pytest.mark.parametrize(
    ("tool_name", "args", "output"),
    [
        ("doc_index", {"paths": ["/app/tai_lieu"]}, '{"documents": [{"path": "/app/tai_lieu/quy_che.pdf"}]}'),
        ("doc_search", {"paths": ["/app/tai_lieu"], "terms": ["quy chế"]}, "hit: quy_che.pdf"),
        ("doc_catalog", {"paths": ["/app/tai_lieu"]}, "slot 1: /app/tai_lieu/quy_che.pdf"),
        ("doc_preview", {"path": "/app/tai_lieu/quy_che.pdf", "pages": [1]}, "preview of quy_che.pdf"),
        ("doc_crop", {"path": "/app/tai_lieu/quy_che.pdf", "page": 1, "box": [0, 0, 500, 500]}, "crop"),
        ("python_exec", {"code": "import os; print(os.listdir('/app/tai_lieu'))"}, "['quy_che.pdf']"),
        ("bash", {"command": "ls -la /app/tai_lieu"}, "quy_che.pdf"),
    ],
)
def test_policy_preview_index_and_listing_still_rejected(
    tmp_path: Path,
    tool_name: str,
    args: dict[str, Any],
    output: str,
) -> None:
    v = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Đọc quy chế tại /app/tai_lieu/quy_che.pdf rồi ghi /app/output/answer.json.",
        contract=TaskContract(),
    )
    v.note_tool_execution(tool_name, args, output, is_error=False)
    assert any("quy chế/quy trình" in iss for iss in v.pending_evidence_issues())


# ---------------------------------------------------------------------------
# 2. Mutation + Read-Back classification (b0005 s0101 regression & strict POST-only)
# ---------------------------------------------------------------------------


def test_python_exec_batch_post_plus_get_same_script_satisfies_readback(tmp_path: Path) -> None:
    # Pattern 1: Generic helper `req(method, path, data=None)` doing POST loop then GET read-back
    code_req_helper = """
import urllib.request
BASE = "http://erp.local:8080"
def req(method, path, data=None):
    r = urllib.request.Request(BASE + path, data=data, method=method, headers={"Cookie": "sid=1"})
    with urllib.request.urlopen(r) as resp:
        return resp.read().decode()

for sku, price in [("SP1", 100), ("SP2", 200)]:
    req("POST", f"/products/{sku}", data=f"price={price}".encode())

after_html = req("GET", "/products")
print("GET after readback verified:", len(after_html))
"""
    mut, rb = TwoStageVerifier._classify_python_http(code_req_helper, "GET after readback verified: 1200")
    assert mut is True and rb is True

    # Pattern 2: Generic helper `fetch(url, payload=None)` where payload defaults to None
    code_fetch_helper = """
import json, urllib.request
def fetch(url, payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    r = urllib.request.Request(url, data=body, headers={"Cookie": "sid=1"})
    return urllib.request.urlopen(r).read().decode()

for p in [{"id": 1, "price": 500}]:
    fetch("http://erp.local:8080/save", p)
print("verified:", fetch("http://erp.local:8080/list")[:100])
"""
    mut2, rb2 = TwoStageVerifier._classify_python_http(code_fetch_helper, "verified: OK")
    assert mut2 is True and rb2 is True

    # Pattern 3: Reused `req = urllib.request.Request(...)` variable for POST then GET
    code_reused_var = """
import urllib.request
for item in ["A", "B"]:
    req = urllib.request.Request(f"http://erp.local:8080/edit/{item}", data=b"p=10", method="POST")
    urllib.request.urlopen(req).read()
req = urllib.request.Request("http://erp.local:8080/products", headers={"Cookie": "sid=1"})
print(urllib.request.urlopen(req).read().decode())
"""
    mut3, rb3 = TwoStageVerifier._classify_python_http(code_reused_var)
    assert mut3 is True and rb3 is True

    # Pattern 4: Everything wrapped inside `def main(): ...; main()`
    code_main_fn = """
import urllib.request
def main():
    for x in [1, 2]:
        urllib.request.urlopen(urllib.request.Request(f"http://erp.local:8080/p/{x}", data=b"a=1"))
    print(urllib.request.urlopen("http://erp.local:8080/p").read())
main()
"""
    mut4, rb4 = TwoStageVerifier._classify_python_http(code_main_fn)
    assert mut4 is True and rb4 is True

    # Pattern 5: End-to-end verifier clears pending_channels on single batch script
    v = TwoStageVerifier(cwd=tmp_path, task_text="Cập nhật giá trên erp.local.", contract=TaskContract())
    v.note_tool_execution("python_exec", {"code": code_req_helper}, "GET after readback verified: 1200", False)
    assert v.mutation_count == 1
    assert v.readback_count == 1
    assert v.post_mutation_readback_verified is True
    assert v.pending_evidence_issues() == []


def test_python_exec_post_only_still_fails_and_subsequent_get_script_clears(tmp_path: Path) -> None:
    post_only_helper = """
import urllib.request
def req(method, path, data=None):
    r = urllib.request.Request("http://erp.local:8080" + path, data=data, method=method)
    return urllib.request.urlopen(r).read().decode()

for sku in ["SP1", "SP2"]:
    req("POST", f"/products/{sku}", data=b"price=100")
"""
    get_before_post_only = """
import urllib.request
def req(method, path, data=None):
    r = urllib.request.Request("http://erp.local:8080" + path, data=data, method=method)
    return urllib.request.urlopen(r).read().decode()

before = req("GET", "/products")
req("POST", "/products/SP1", data=b"price=100")
print("verified")  # Fake print with NO GET after POST must still fail!
"""
    subsequent_get_helper = """
import urllib.request
def req(method, path, data=None):
    r = urllib.request.Request("http://erp.local:8080" + path, data=data, method=method)
    return urllib.request.urlopen(r).read().decode()

print(req("GET", "/products"))
"""
    assert TwoStageVerifier._classify_python_http(post_only_helper) == (True, False)
    assert TwoStageVerifier._classify_python_http(get_before_post_only, "verified") == (True, False)
    assert TwoStageVerifier._classify_python_http(subsequent_get_helper) == (False, True)

    v = TwoStageVerifier(cwd=tmp_path, task_text="Cập nhật giá trên erp.local.", contract=TaskContract())
    v.note_tool_execution("python_exec", {"code": post_only_helper}, "updated 2", False)
    assert v.post_mutation_readback_verified is False
    assert any("đọc lại" in iss for iss in v.pending_evidence_issues())

    v.note_tool_execution("python_exec", {"code": subsequent_get_helper}, "SP1=100 SP2=100", False)
    assert v.post_mutation_readback_verified is True
    assert v.pending_evidence_issues() == []


def test_bash_chained_curl_and_heredoc_python_readback_ordering() -> None:
    assert TwoStageVerifier._classify_mutation_readback(
        "bash",
        {"command": "curl -sX POST http://erp.local:8080/save -d 'a=1' && curl -s http://erp.local:8080/list"},
        "OK",
    ) == (True, True)
    assert TwoStageVerifier._classify_mutation_readback(
        "bash",
        {"command": "curl -s http://erp.local:8080/list && curl -sX POST http://erp.local:8080/save -d 'a=1'"},
        "OK",
    ) == (True, False)
    heredoc_cmd = (
        "python3 - << 'EOF'\n"
        "import urllib.request\n"
        "urllib.request.urlopen(urllib.request.Request('http://erp.local:8080/save', data=b'a=1'))\n"
        "print(urllib.request.urlopen('http://erp.local:8080/list').read())\n"
        "EOF"
    )
    assert TwoStageVerifier._classify_mutation_readback("bash", {"command": heredoc_cmd}, "OK") == (True, True)


# ---------------------------------------------------------------------------
# 3. Generalized `instruction_forbids_input_edits`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Không sửa, xóa tệp trong /app/files/.", True),
        ("Không chỉnh sửa tệp trong /app/ho_so/.", True),
        ("Không sửa/xóa dữ liệu gốc trong thư mục /app/tai_lieu.", True),
        ("Lưu ý không chỉnh sửa tệp đầu vào khi xử lý.", True),
        ("Hãy giữ nguyên tệp nguồn và ghi kết quả ra /app/output/answer.json.", True),
        ("Không sửa dữ liệu đầu vào.", True),
        ("Do not modify original input files.", True),
        ("Keep source files intact.", True),
        ("Ghi kết quả vào /app/output/answer.json, giữ nguyên định dạng cột.", False),
        ("Không xóa tệp trong /app/output/.", False),
    ],
)
def test_instruction_forbids_input_edits_generalized(text: str, expected: bool) -> None:
    assert instruction_forbids_input_edits(text) is expected


# ---------------------------------------------------------------------------
# 4. Optional Domain Helpers Fail-Open Safety (`harbor_agent.py` + `GuiLedger`)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_harbor_domain_helpers_fail_open_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    ha = _load_harbor_agent_module(monkeypatch)

    # 1. b2b_configuration raising unexpected error -> fails open (None)
    monkeypatch.setattr(ha, "b2b_configuration", lambda _instr: (_ for _ in ()).throw(RuntimeError("unexpected format")))
    assert ha._safe_b2b_configuration("any private prompt") is None

    # 2. b2b_configuration returning partial dict -> fails open (None)
    monkeypatch.setattr(ha, "b2b_configuration", lambda _instr: {"day": "2026-09-01"})
    assert ha._safe_b2b_configuration("partial b2b") is None

    # 3. required_label raising -> fails open (None)
    monkeypatch.setattr(ha, "required_label", lambda _instr: (_ for _ in ()).throw(ValueError("bad regex")))
    assert ha._safe_required_label("any prompt") is None

    # 4. period_scan.profile raising -> _safe_period_audit fails open without crashing
    state = TaskState(deadline=time.monotonic() + 120)
    state.requirements = {"outputs": ["/app/output/answer.json"]}

    class _DummyBiz:
        async def collect_period(self, _spec, *, timeout_seconds):
            raise RuntimeError("unseen table layout")

    monkeypatch.setattr(ha.period_scan, "profile", lambda *_a: (_ for _ in ()).throw(KeyError("boom")))
    assert await ha._safe_period_audit("doanh so thuan", state, _DummyBiz()) is None
    assert state.counters["period_audit_unavailable"] == 1

    # 5. period_scan.profile returning partial spec -> fails open without KeyError
    monkeypatch.setattr(ha.period_scan, "profile", lambda *_a: {"file": "/app/output/answer.json"})
    assert await ha._safe_period_audit("doanh so thuan", state, _DummyBiz()) is None
    assert state.counters["period_audit_unavailable"] == 2

    # 6. biz.collect_period raising RuntimeError -> fails open cleanly
    monkeypatch.setattr(
        ha.period_scan,
        "profile",
        lambda *_a: {"file": "/app/output/answer.json", "field": "net", "period": "2026-09", "url": "http://shop.local:8080"},
    )
    assert await ha._safe_period_audit("doanh so thuan", state, _DummyBiz()) is None
    assert state.counters["period_audit_unavailable"] == 3


def test_configure_gui_ledger_distinguishes_monetary_vs_generic_private_x11(monkeypatch: pytest.MonkeyPatch) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    gui = SimpleNamespace(visible_full_id=1)

    state_money = TaskState(deadline=time.monotonic() + 120)
    state_money.requirements = {"outputs": ["/app/output/answer.json"]}
    ledger_money = ha._configure_gui_ledger(
        gui,
        state_money,
        fold("Duyệt hoặc từ chối tất cả phiếu chi trong kỳ theo hạn mức số tiền và ghi /app/output/answer.json."),
        gui_mode="x11_99",
        gui_local_only=False,
    )
    assert ledger_money is not None and ledger_money.required is True

    # Unseen Private X11 task with "duyệt", "từ chối", "tất cả" but NO monetary amounts -> optional opt-in!
    state_non_money = TaskState(deadline=time.monotonic() + 120)
    state_non_money.requirements = {"outputs": ["/app/output/answer.json"]}
    ledger_non_money = ha._configure_gui_ledger(
        gui,
        state_non_money,
        fold("Duyệt hoặc từ chối tất cả đơn xin nghỉ phép của nhân viên rồi ghi /app/output/answer.json."),
        gui_mode="x11_99",
        gui_local_only=False,
    )
    assert ledger_non_money is not None and ledger_non_money.required is False
    assert ledger_non_money.issue() is None


@pytest.mark.asyncio
async def test_gui_ledger_verifier_fails_open_when_unscoped_in_wrapup_but_enforces_tracked_rows(tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "answer.json").write_text('{"approved": ["A1"], "rejected": ["B2"]}', encoding="utf-8")

    # Case A: Unscoped GuiLedger(required=True) still nudges on first Stage A pass,
    # then fails open cleanly when output + GUI readback are valid (in wrapup or after retry).
    gui = SimpleNamespace(visible_full_id=1)
    ledger_unscoped = GuiLedger(gui, Counter(), required=True)
    router = _PassCriticRouter()
    v = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Duyệt tất cả đơn trên GUI và ghi /app/output/answer.json.",
        contract=TaskContract(),
        router=router,  # type: ignore[arg-type]
        gui_record_issue=ledger_unscoped.issue,
    )
    img = ImageAttachment(data_b64="shot", width=1280, height=800)
    v.note_tool_execution("desktop_gui", {"action": "click", "x": 100, "y": 200}, "clicked", False, [img])

    # First check outside wrap-up: still nudges agent to use gui_ledger
    first = await v.verify_before_finish(in_wrapup=False, current_turn=10, deadline_monotonic=time.monotonic() + 120)
    assert not first.passed and first.stage == "stage_a"
    assert any("gui_ledger" in d for d in first.defects)
    assert router.critic_calls == 0

    # Retry with valid output + valid GUI readback (or in_wrapup=True): fails open to Critic!
    second = await v.verify_before_finish(in_wrapup=False, current_turn=11, deadline_monotonic=time.monotonic() + 120)
    assert second.passed and second.stage == "stage_b"
    assert router.critic_calls == 1

    # Case B: Once rows ARE scoped in GuiLedger, missing row verification MUST NEVER fail open (even in wrap-up)!
    ledger_scoped = GuiLedger(gui, Counter(), required=True)
    assert not (
        await ledger_scoped.execute({"action": "start", "frame_id": 1, "rows": [{"id": "A1", "amount": 500}, {"id": "B2", "amount": 700}]})
    ).is_error
    gui.visible_full_id = 2
    assert not (
        await ledger_scoped.execute({"action": "verify", "frame_id": 2, "rows": [{"id": "A1", "amount": 500, "status": "approved"}]})
    ).is_error

    router2 = _PassCriticRouter()
    v2 = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Duyệt tất cả phiếu chi và ghi /app/output/answer.json.",
        contract=TaskContract(),
        router=router2,  # type: ignore[arg-type]
        gui_record_issue=ledger_scoped.issue,
    )
    v2.note_tool_execution("desktop_gui", {"action": "screenshot"}, "full shot", False, [img])

    blocked = await v2.verify_before_finish(in_wrapup=True, current_turn=30, deadline_monotonic=time.monotonic() + 60)
    assert not blocked.passed
    assert any("B2" in d for d in blocked.defects)
    assert router2.critic_calls == 0
