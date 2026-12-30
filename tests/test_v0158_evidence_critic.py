"""Comprehensive tests for vnpt-builder-harness v0.15.8 Priority 1 & Priority 3:
1. Closed-world /out/db_diff.jsonl analysis (`complete=True` vs `complete=False`) and Stage A JSON-vs-DB reconciliation.
2. Verified output snapshot save & conditional restore (refuses restore when DB hash changed).
3. Structured `#seq` / `confirmed_mutations_all` tracking and per-defect Critic fact-checking & targeted re-evaluation.
4. Standalone `batch_http` static helper (immutable baseline, partial error isolation, NO blind resend on unknown timeout).
"""

from __future__ import annotations

import hashlib
import http.server
import importlib
import inspect
import json
import socketserver
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest

from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.verifier import TwoStageVerifier, parse_remote_stage_a_output
from vnpt_harness.llm.router import CriticVerdict, ThreeTierRouter
from vnpt_harness.llm.telemetry import GatewayTelemetry
from vnpt_harness.tools import batch_http, verifier_probe
from vnpt_harness.types import LLMResponse, ModelTier, TokenUsage


def test_live_price_ledger_catches_swapped_report_groups_and_invalidates_old_readback(tmp_path):
    ledger = tmp_path / "price-ledger.jsonl"
    output = tmp_path / "output"
    output.mkdir()
    answer = output / "answer.json"

    def write_report(changed, kept):
        answer.write_text(json.dumps({
            "da_doi_gia_ban": [changed],
            "giu_gia_ban": [{"ma_hang": kept, "ma_ly_do": "KHONG_GIAM_GIA_BAN"}],
        }), encoding="utf-8")

    def audit():
        return verifier_probe.run_stage_a_probe(
            expected_paths=[answer.as_posix()], mentions_out=True, expected_schema={},
            forbid_input_edits=False, period_expected=None,
            output_dir=str(output), db_diff_file=str(tmp_path / "absent-db"),
            action_log_file=str(tmp_path / "absent-log"), snapshot_dir=str(tmp_path / "snapshot"),
            require_runtime_price_evidence=True, runtime_ledger_file=str(ledger),
        )

    root = "http://shop.local:8080/api/v1/products"
    for sku, after in (("P1", 120), ("P2", 100)):
        url = f"{root}/{sku}"
        verifier_probe.record_price_evidence(
            "GET", url, payload={"sku": sku, "price": 100, "cost": 80, "description": "do not store"},
            ledger_file=str(ledger),
        )
        verifier_probe.record_price_evidence("POST", f"{url}/price", ledger_file=str(ledger))
        verifier_probe.record_price_evidence(
            "GET", url, payload={"sku": sku, "price": after, "cost": 85}, ledger_file=str(ledger),
        )

    write_report("P2", "P1")
    issues = audit()["issues"]
    assert any("thiếu trong `da_doi_gia_ban`" in issue and "P1" in issue for issue in issues)
    assert any("cho thấy giá giữ nguyên" in issue and "P2" in issue for issue in issues)
    assert "do not store" not in ledger.read_text(encoding="utf-8")

    write_report("P1", "P2")
    assert not audit()["issues"]
    assert not (tmp_path / "snapshot").exists()
    verifier_probe.record_price_evidence("POST", f"{root}/P1/price", ledger_file=str(ledger))
    assert any("thiếu GET trước ghi" in issue for issue in audit()["issues"])


def test_pinned_vision_read_keeps_the_middle_of_short_invoice_evidence(tmp_path):
    verifier = TwoStageVerifier(
        cwd=tmp_path, task_text="Read the invoice", contract=TaskContract(), router=None, enable_critic=True,
    )
    amount = "Năm trăm chín mươi bảy nghìn đồng (597.000 đồng)"
    verifier.note_tool_execution(
        "batch_vision_read", {"paths": ["invoice.png"]}, f"{'a' * 950} {amount} {'b' * 950}", is_error=False,
    )
    assert amount in verifier._pinned_reads[0]
    assert "ĐÃ LƯỢC PHẦN GIỮA" not in verifier._pinned_reads[0]


def test_python_price_observer_records_only_reads_consumed_by_the_script(tmp_path, monkeypatch):
    from urllib.request import OpenerDirector, Request

    url = "http://shop.local:8080/api/v1/products/P3"
    ledger = tmp_path / "observed.jsonl"
    product = {"sku": "P3", "price": 90, "cost": 80}

    def fake_open(_opener, req, data, *args, **kwargs):
        if isinstance(req, Request) and req.get_method() == "POST":
            product["price"] = 100
        raw = json.dumps(product).encode()
        return types.SimpleNamespace(geturl=lambda: req.full_url, getcode=lambda: 200, read=lambda amt=None: raw)

    monkeypatch.setattr(OpenerDirector, "open", fake_open)
    verifier_probe.observe_python_price_requests(str(ledger))
    opener = OpenerDirector()
    before = opener.open(Request(url))
    assert not ledger.exists()
    assert json.loads(before.read())["price"] == 90
    opener.open(Request(f"{url}/price", method="POST"))
    assert not verifier_probe._read_price_ledger(ledger)
    other = opener.open(Request(url.replace("shop.local", "other.local")))
    assert json.loads(other.read())["price"] == 100
    assert not verifier_probe._read_price_ledger(ledger)
    after = opener.open(Request(url))
    assert json.loads(after.read())["price"] == 100
    assert verifier_probe._read_price_ledger(ledger)["P3"][0]["price"] == 90


def _load_harbor_agent_module(monkeypatch: pytest.MonkeyPatch) -> Any:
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
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    class _BaseAgent:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

    class _Terminus2:
        MODEL_CONNECTION = object()

    class _BaseEnvironment:
        pass

    class _AgentContext:
        pass

    agents_base.AgentCapabilities = _AgentCapabilities  # type: ignore[attr-defined]
    agents_base.BaseAgent = _BaseAgent  # type: ignore[attr-defined]
    t2_mod.Terminus2 = _Terminus2  # type: ignore[attr-defined]
    env_base.BaseEnvironment = _BaseEnvironment  # type: ignore[attr-defined]
    models_ctx.AgentContext = _AgentContext  # type: ignore[attr-defined]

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


def _make_s0101_db_diff_lines() -> tuple[str, list[str], list[str]]:
    """Build exact 14-SKU s0101 db_diff fixture: 10 selling-price changes, 4 cost-only changes; SP497980 untouched."""
    price_changed_skus = [f"SP{100000 + i}" for i in range(1, 10)] + ["SP755655"]
    cost_only_skus = [f"SP{200000 + i}" for i in range(1, 5)]
    lines: list[str] = []
    for idx, sku in enumerate(price_changed_skus, 1):
        lines.append(
            json.dumps(
                {
                    "op": "update",
                    "table": "products",
                    "old": {"sku": sku, "cost": 10000 * idx, "price": 15000 * idx},
                    "row": {"sku": sku, "cost": 11000 * idx, "price": 16500 * idx},
                },
                ensure_ascii=False,
            )
        )
    for idx, sku in enumerate(cost_only_skus, 1):
        lines.append(
            json.dumps(
                {
                    "op": "update",
                    "table": "products",
                    "old": {"sku": sku, "cost": 20000 * idx, "price": 30000 * idx},
                    "row": {"sku": sku, "cost": 18000 * idx, "price": 30000 * idx},
                },
                ensure_ascii=False,
            )
        )
    return "\n".join(lines), price_changed_skus, cost_only_skus


# ---------------------------------------------------------------------------
# 1. Closed-world _analyze_db_diff_jsonl & _summarize_db_diff_jsonl
# ---------------------------------------------------------------------------


def test_analyze_db_diff_closed_world_complete_vs_unparsed_and_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    raw_s0101, price_skus, cost_only_skus = _make_s0101_db_diff_lines()

    # Complete closed-world diff
    analysis = ha._analyze_db_diff_jsonl(raw_s0101)
    assert analysis["complete"] is True
    assert analysis["truncated"] is False
    assert analysis["unparsed_count"] == 0
    assert analysis["total_events"] == 14
    assert len(analysis["net_changes"]) == 14
    assert set(analysis["net_changed_keys"]) == set(price_skus + cost_only_skus)
    assert "SP497980" not in analysis["net_changed_keys"]
    assert len(analysis["db_state_hash"]) == 16
    assert "[TẬP KHÓA ĐÓNG KÍN — ĐẦY ĐỦ 100%]" in analysis["summary_text"]
    assert "CHỈ các bản ghi trên có thay đổi ròng trên DB" in analysis["summary_text"]
    assert "đổi price: 10 mã" in analysis["summary_text"]
    assert "chỉ đổi cost, không đổi price: 4 mã" in analysis["summary_text"]
    assert ha._summarize_db_diff_jsonl(raw_s0101) == analysis["summary_text"]

    # Deterministic hash invariant regardless of input order
    rev_raw = "\n".join(reversed(raw_s0101.splitlines()))
    assert ha._analyze_db_diff_jsonl(rev_raw)["db_state_hash"] == analysis["db_state_hash"]

    # Unparsed line -> complete=False, MUST NOT emit closed-world header!
    with_unparsed = raw_s0101 + "\nnot-valid-json-line"
    a_unparsed = ha._analyze_db_diff_jsonl(with_unparsed)
    assert a_unparsed["complete"] is False
    assert a_unparsed["unparsed_count"] == 1
    assert "[TẬP KHÓA ĐÓNG KÍN — ĐẦY ĐỦ 100%]" not in a_unparsed["summary_text"]
    assert "[DỮ LIỆU CHƯA ĐÓNG KÍN / BỊ LƯỢC BỎ — KHÔNG SUY LUẬN VẮNG MẶT]" in a_unparsed["summary_text"]

    # Large diff > 6000 chars -> truncated=True, complete=False, MUST NOT emit closed-world header!
    huge_lines = [
        json.dumps(
            {
                "op": "update",
                "table": "products",
                "old": {"sku": f"SP{300000 + i}", "cost": 1000 + i, "price": 2000 + i, "note": "x" * 60},
                "row": {"sku": f"SP{300000 + i}", "cost": 1500 + i, "price": 2500 + i, "note": "y" * 60},
            }
        )
        for i in range(80)
    ]
    a_trunc = ha._analyze_db_diff_jsonl("\n".join(huge_lines))
    assert a_trunc["truncated"] is True
    assert a_trunc["complete"] is False
    assert "[TẬP KHÓA ĐÓNG KÍN — ĐẦY ĐỦ 100%]" not in a_trunc["summary_text"]
    assert "[DỮ LIỆU CHƯA ĐÓNG KÍN / BỊ LƯỢC BỎ — KHÔNG SUY LUẬN VẮNG MẶT]" in a_trunc["summary_text"]

    # All embedded container helpers compile cleanly together
    combo_src = (
        "from __future__ import annotations\n"
        "import hashlib, json, re, shutil\n"
        "from pathlib import Path\n"
        "from typing import Any\n"
        + inspect.getsource(ha._analyze_db_diff_jsonl)
        + "\n"
        + inspect.getsource(ha._summarize_db_diff_jsonl)
        + "\n"
        + inspect.getsource(ha._reconcile_output_json_with_db)
        + "\n"
        + inspect.getsource(ha._restore_verified_snapshot_dir)
    )
    compile(combo_src, "remote_stage_a_helpers_v0158", "exec")


# ---------------------------------------------------------------------------
# 2. Stage A File-vs-DB Cross-Check (_reconcile_output_json_with_db)
# ---------------------------------------------------------------------------


def test_reconcile_output_json_with_db_catches_s0101_corruption_and_passes_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    raw_s0101, price_skus, cost_only_skus = _make_s0101_db_diff_lines()
    db_analysis = ha._analyze_db_diff_jsonl(raw_s0101)

    # Exact s0101 T23 good answer.json: 10/10 da_doi_gia_ban + 5/5 giu_gia_ban (4 cost-only + 1 NGUNG_KINH_DOANH)
    good_answer = {
        "da_doi_gia_ban": list(price_skus),
        "giu_gia_ban": [
            *[{"ma_hang": sku, "ma_ly_do": "KHONG_GIAM_GIA_BAN"} for sku in cost_only_skus],
            {"ma_hang": "SP497980", "ma_ly_do": "NGUNG_KINH_DOANH"},
        ],
    }
    assert ha._reconcile_output_json_with_db(good_answer, db_analysis) == []

    # Exact s0101 T25 corrupted answer.json: only 3/10 in da_doi_gia_ban, 7 pushed into giu_gia_ban!
    corrupted_answer = {
        "da_doi_gia_ban": price_skus[:3],
        "giu_gia_ban": [
            *[{"ma_hang": sku, "ma_ly_do": "KHONG_GIAM_GIA_BAN"} for sku in price_skus[3:]],
            *[{"ma_hang": sku, "ma_ly_do": "KHONG_KINH_DOANH"} for sku in cost_only_skus],
            {"ma_hang": "SP497980", "ma_ly_do": "NGUNG_KINH_DOANH"},
        ],
    }
    issues = ha._reconcile_output_json_with_db(corrupted_answer, db_analysis)
    assert len(issues) == 2
    assert any("thiếu 7 mã" in iss and "SP755655" in iss for iss in issues)
    assert any("giu_gia_ban" in iss and "SP755655" in iss for iss in issues)

    # Catch cost-only SKU falsely claimed in da_doi_gia_ban
    extra_claim = {
        "da_doi_gia_ban": [*price_skus, cost_only_skus[0]],
        "giu_gia_ban": [{"ma_hang": "SP497980", "ma_ly_do": "NGUNG_KINH_DOANH"}],
    }
    extra_issues = ha._reconcile_output_json_with_db(extra_claim, db_analysis)
    assert any(cost_only_skus[0] in iss and "KHÔNG đổi trường `price`" in iss for iss in extra_issues)

    # Catch NGUNG_KINH_DOANH SKU that WAS mutated in DB
    discontinued_mutated_raw = raw_s0101 + "\n" + json.dumps(
        {
            "op": "update",
            "table": "products",
            "old": {"sku": "SP497980", "cost": 26500, "price": 35000},
            "row": {"sku": "SP497980", "cost": 30200, "price": 35000},
        }
    )
    bad_db_analysis = ha._analyze_db_diff_jsonl(discontinued_mutated_raw)
    dis_issues = ha._reconcile_output_json_with_db(good_answer, bad_db_analysis)
    assert any("NGUNG_KINH_DOANH" in iss and "SP497980" in iss for iss in dis_issues)

    # Incomplete DB analysis MUST fail open (zero false positives)
    incomplete = dict(db_analysis, complete=False)
    assert ha._reconcile_output_json_with_db(corrupted_answer, incomplete) == []

    # General status-group contradiction on non-products table
    status_diff = "\n".join(
        [
            json.dumps({"op": "update", "table": "vouchers", "old": {"id": "PC001", "status": "pending"}, "row": {"id": "PC001", "status": "approved"}}),
            json.dumps({"op": "update", "table": "vouchers", "old": {"id": "PC002", "status": "pending"}, "row": {"id": "PC002", "status": "rejected"}}),
        ]
    )
    st_analysis = ha._analyze_db_diff_jsonl(status_diff)
    assert ha._reconcile_output_json_with_db({"da_duyet": ["PC001"], "tu_choi": ["PC002"]}, st_analysis) == []
    st_issues = ha._reconcile_output_json_with_db({"da_duyet": ["PC002"], "tu_choi": ["PC001"]}, st_analysis)
    assert len(st_issues) == 2
    assert any("PC002" in iss for iss in st_issues)
    assert any("PC001" in iss for iss in st_issues)


# ---------------------------------------------------------------------------
# 3. Verified Output Snapshot Save & Conditional Restore
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_snapshot_guard_restores_on_matching_db_hash_and_refuses_when_db_changed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    raw_s0101, price_skus, cost_only_skus = _make_s0101_db_diff_lines()
    db_analysis = ha._analyze_db_diff_jsonl(raw_s0101)

    output_dir = tmp_path / "output"
    snap_dir = tmp_path / "snapshot"
    db_diff_path = tmp_path / "db_diff.jsonl"
    output_dir.mkdir()
    (snap_dir / "files").mkdir(parents=True)
    db_diff_path.write_text(raw_s0101, encoding="utf-8")

    good_answer = {
        "da_doi_gia_ban": list(price_skus),
        "giu_gia_ban": [
            *[{"ma_hang": sku, "ma_ly_do": "KHONG_GIAM_GIA_BAN"} for sku in cost_only_skus],
            {"ma_hang": "SP497980", "ma_ly_do": "NGUNG_KINH_DOANH"},
        ],
    }
    good_bytes = json.dumps(good_answer, ensure_ascii=False, indent=2).encode("utf-8")
    (snap_dir / "files" / "answer.json").write_bytes(good_bytes)
    manifest = {
        "db_state_hash": db_analysis["db_state_hash"],
        "files": {"answer.json": hashlib.sha256(good_bytes).hexdigest()},
    }
    (snap_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    # Case A: Current output is valid -> refuses unnecessary overwrite
    (output_dir / "answer.json").write_bytes(good_bytes)
    res_valid = ha._restore_verified_snapshot_dir(
        output_dir,
        snap_dir,
        db_diff_path,
        expected_paths=["/app/output/answer.json"],
        mentions_out=True,
    )
    assert res_valid == {"restored": False, "reason": "current_output_valid"}

    # Case B: Current output is corrupted (3/10 instead of 10/10) while DB hash matches -> RESTORES clean 10/10!
    bad_answer = {
        "da_doi_gia_ban": price_skus[:3],
        "giu_gia_ban": [{"ma_hang": sku, "ma_ly_do": "KHONG_GIAM_GIA_BAN"} for sku in price_skus[3:]],
    }
    (output_dir / "answer.json").write_text(json.dumps(bad_answer, ensure_ascii=False), encoding="utf-8")
    res_restored = ha._restore_verified_snapshot_dir(
        output_dir,
        snap_dir,
        db_diff_path,
        expected_paths=["/app/output/answer.json"],
        mentions_out=True,
    )
    assert res_restored["restored"] is True
    assert res_restored["restored_files"] == ["answer.json"]
    restored_obj = json.loads((output_dir / "answer.json").read_text(encoding="utf-8"))
    assert restored_obj == good_answer

    # Case C: DB changed after snapshot -> MUST REFUSE restore even if current output is broken!
    (output_dir / "answer.json").write_text(json.dumps(bad_answer, ensure_ascii=False), encoding="utf-8")
    db_diff_path.write_text(
        raw_s0101
        + "\n"
        + json.dumps(
            {
                "op": "update",
                "table": "products",
                "old": {"sku": "SP999999", "cost": 100, "price": 200},
                "row": {"sku": "SP999999", "cost": 120, "price": 220},
            }
        ),
        encoding="utf-8",
    )
    res_refused = ha._restore_verified_snapshot_dir(
        output_dir,
        snap_dir,
        db_diff_path,
        expected_paths=["/app/output/answer.json"],
        mentions_out=True,
    )
    assert res_refused["restored"] is False
    assert res_refused["reason"] == "db_state_changed"
    # Corrupted file was NOT overwritten because DB moved on
    assert json.loads((output_dir / "answer.json").read_text(encoding="utf-8")) == bad_answer

    # Case D: TwoStageVerifier.maybe_restore_verified_snapshot() calls callback cleanly
    async def _cb() -> dict[str, Any]:
        return {"restored": True, "reason": "restored_verified_snapshot"}

    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Cập nhật giá",
        contract=TaskContract(),
        enable_critic=False,
        remote_snapshot_restorer=_cb,
    )
    assert await verifier.maybe_restore_verified_snapshot() == {
        "restored": True,
        "reason": "restored_verified_snapshot",
    }


def test_parse_remote_stage_a_output_preserves_db_state() -> None:
    payload = {
        "issues": [],
        "evidence_blocks": ["ok"],
        "db_state": {
            "complete": True,
            "hash": "0123456789abcdef",
            "net_changed_keys": ["SP755655"],
            "reverted_keys": [],
            "unparsed_count": 0,
            "truncated": False,
        },
    }
    parsed = parse_remote_stage_a_output(0, "__STAGE_A_JSON__" + json.dumps(payload), "")
    assert parsed["db_state"]["complete"] is True
    assert parsed["db_state"]["net_changed_keys"] == ["SP755655"]


# ---------------------------------------------------------------------------
# 4. Per-Defect Critic Fact-Checking & Targeted Re-Evaluation
# ---------------------------------------------------------------------------


class _FakeCriticRouter:
    def __init__(self, verdicts: list[CriticVerdict]) -> None:
        self._verdicts = list(verdicts)
        self.calls: list[dict[str, Any]] = []

    async def run_critic(self, **kwargs: Any) -> CriticVerdict:
        self.calls.append(kwargs)
        return self._verdicts.pop(0)


@pytest.mark.asyncio
async def test_critic_fact_check_rechecks_s0101_false_accusation_and_passes(tmp_path: Path) -> None:
    _, price_skus, cost_only_skus = _make_s0101_db_diff_lines()
    all_14_skus = [*price_skus, *cost_only_skus]

    async def _remote_stage_a() -> dict[str, Any]:
        return {
            "issues": [],
            "evidence_blocks": ["### answer.json OK", "### db_diff closed-world 14 SKUs"],
            "db_state": {
                "complete": True,
                "hash": "abcd1234abcd1234",
                "net_changed_keys": sorted(all_14_skus),
                "reverted_keys": [],
                "unparsed_count": 0,
                "truncated": False,
            },
        }

    router = _FakeCriticRouter(
        [
            CriticVerdict(
                passed=False,
                verdict="FAIL",
                defects=["[CRITICAL] Hành động #16 đã cập nhật giá cho mã SP497980 đang NGUNG_KINH_DOANH."],
                fix_instructions="Hoàn tác SP497980 và ghi lại answer.json",
            ),
            CriticVerdict(
                passed=True,
                verdict="PASS",
                defects=[],
                fix_instructions="",
            ),
        ]
    )
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Cập nhật giá và ghi /app/output/answer.json",
        contract=TaskContract(deliverables=["/app/output/answer.json"]),
        router=router,  # type: ignore[arg-type]
        enable_critic=True,
        remote_stage_a_checker=_remote_stage_a,
    )

    # Simulate 6 prior reads + 14 POST updates so #16 is POST .../SP755655/price (NOT SP497980!)
    for idx in range(6):
        verifier.note_tool_execution(
            "read_file",
            {"path": f"/app/files/doc_{idx}.txt"},
            "ok",
            is_error=False,
        )
    # seq 7..20: 14 POST updates (seq 16 is SP755655!)
    for sku in all_14_skus:
        verifier.note_tool_execution(
            "biz_http",
            {"method": "POST", "url": f"http://shop.local:8080/api/v1/products/{sku}/price", "json_data": {"price": 100}},
            f"HTTP 200 | POST /api/v1/products/{sku}/price",
            is_error=False,
        )
    # seq 21: GET read-back
    verifier.note_tool_execution(
        "biz_http",
        {"method": "GET", "url": "http://shop.local:8080/api/v1/products"},
        "HTTP 200 | GET /api/v1/products",
        is_error=False,
    )

    assert len(verifier._all_confirmed_mutations) == 14
    assert verifier._action_seq_records[16]["targets"] == {"SP755655"}
    assert "SP497980" not in verifier._attempted_mutation_targets

    outcome = await verifier.verify_before_finish(deadline_monotonic=time.monotonic() + 120.0)
    assert outcome.passed is True
    assert outcome.verification_status == "verified_pass"
    assert verifier.critic_rejections == 0
    assert len(router.calls) == 2

    # First call included ALL 14 confirmed mutations (never dropped at [-8:])
    first_evidence = router.calls[0]["artifacts_evidence"]
    assert "confirmed_mutations_all" in first_evidence
    assert "SP100001" in first_evidence and "SP755655" in first_evidence

    # Second call (targeted re-check) included exact factual counter-evidence for #16 -> SP755655
    recheck_evidence = router.calls[1]["artifacts_evidence"]
    assert "[ĐỐI CHIẾU BẰNG CHỨNG XÁC ĐỊNH TỪ HỆ THỐNG]" in recheck_evidence
    assert "#16" in recheck_evidence
    assert "SP755655" in recheck_evidence
    assert "SP497980" in recheck_evidence


@pytest.mark.asyncio
async def test_critic_fact_check_mixed_verdict_preserves_real_defect(tmp_path: Path) -> None:
    async def _remote_stage_a() -> dict[str, Any]:
        return {
            "issues": [],
            "evidence_blocks": ["### answer.json"],
            "db_state": {
                "complete": True,
                "hash": "1111222233334444",
                "net_changed_keys": ["SP755655"],
                "reverted_keys": [],
                "unparsed_count": 0,
                "truncated": False,
            },
        }

    router = _FakeCriticRouter(
        [
            CriticVerdict(
                passed=False,
                verdict="FAIL",
                defects=[
                    "[CRITICAL] Hành động #1 đã cập nhật SP497980 dù ngừng kinh doanh.",
                    "[MAJOR] Thiếu khóa tong_so_san_pham trong báo cáo theo mục 3 đề bài.",
                ],
                fix_instructions="Sửa cả 2 lỗi",
            ),
            CriticVerdict(
                passed=False,
                verdict="FAIL",
                defects=["[MAJOR] Thiếu khóa tong_so_san_pham trong báo cáo theo mục 3 đề bài."],
                fix_instructions="Bổ sung tong_so_san_pham",
            ),
        ]
    )
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Cập nhật giá",
        contract=TaskContract(),
        router=router,  # type: ignore[arg-type]
        enable_critic=True,
        remote_stage_a_checker=_remote_stage_a,
    )
    verifier.note_tool_execution(
        "biz_http",
        {"method": "POST", "url": "http://shop.local:8080/api/v1/products/SP755655/price"},
        "HTTP 200",
        is_error=False,
    )
    verifier.note_tool_execution(
        "biz_http",
        {"method": "GET", "url": "http://shop.local:8080/api/v1/products"},
        "HTTP 200",
        is_error=False,
    )

    outcome = await verifier.verify_before_finish(deadline_monotonic=time.monotonic() + 120.0)
    assert outcome.passed is False
    assert outcome.should_retry is True
    assert len(router.calls) == 2
    assert "tong_so_san_pham" in router.calls[1]["artifacts_evidence"]
    assert outcome.defects == ["[MAJOR] Thiếu khóa tong_so_san_pham trong báo cáo theo mục 3 đề bài."]


@pytest.mark.asyncio
async def test_critic_fact_check_does_not_override_when_db_diff_incomplete_or_omission_claim(
    tmp_path: Path,
) -> None:
    async def _remote_incomplete() -> dict[str, Any]:
        return {
            "issues": [],
            "evidence_blocks": ["### db_diff truncated"],
            "db_state": {
                "complete": False,
                "hash": "aaaa1111bbbb2222",
                "net_changed_keys": ["SP755655"],
                "reverted_keys": [],
                "unparsed_count": 0,
                "truncated": True,
            },
        }

    router = _FakeCriticRouter(
        [
            CriticVerdict(
                passed=False,
                verdict="FAIL",
                defects=["[CRITICAL] Đã cập nhật SP497980 dù mã này ngừng kinh doanh."],
                fix_instructions="Kiểm tra lại SP497980",
            ),
        ]
    )
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Cập nhật giá",
        contract=TaskContract(),
        router=router,  # type: ignore[arg-type]
        enable_critic=True,
        remote_stage_a_checker=_remote_incomplete,
    )
    verifier.note_tool_execution(
        "biz_http",
        {"method": "POST", "url": "http://shop.local:8080/api/v1/products/SP755655/price"},
        "HTTP 200",
        is_error=False,
    )
    verifier.note_tool_execution(
        "biz_http",
        {"method": "GET", "url": "http://shop.local:8080/api/v1/products"},
        "HTTP 200",
        is_error=False,
    )

    outcome = await verifier.verify_before_finish(deadline_monotonic=time.monotonic() + 120.0)
    assert outcome.passed is False
    assert outcome.should_retry is True
    # Incomplete DB diff MUST NOT trigger absence-based re-check!
    assert len(router.calls) == 1

    # Even with complete=True, an omission claim ("chưa cập nhật SP999999") MUST NOT be contradicted
    verifier._last_db_state = {
        "complete": True,
        "hash": "aaaa1111bbbb2222",
        "net_changed_keys": ["SP755655"],
        "reverted_keys": [],
        "unparsed_count": 0,
        "truncated": False,
    }
    contradicted, uncontradicted = verifier._fact_check_critic_defects(
        ["[MAJOR] Chưa cập nhật giá cho SP999999 trên DB."]
    )
    assert contradicted == []
    assert len(uncontradicted) == 1


@pytest.mark.asyncio
async def test_router_critic_prompt_strengthens_seq_and_closed_world_contract() -> None:
    captured: list[str] = []

    class _SpyGw:
        def __init__(self) -> None:
            self.telemetry = GatewayTelemetry()

        async def complete(self, *, system_prompt: str, model: str, tier: ModelTier, **_kw: Any) -> LLMResponse:
            captured.append(system_prompt)
            return LLMResponse(
                text='{"verdict": "PASS", "defects": [], "fix_instructions": ""}',
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(10, 5),
                tier=tier,
                model=model,
            )

    cfg = HarnessConfig(
        base_url="https://api.genai.vnpt.vn/llm/v1",
        api_key="test",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
    )
    router = ThreeTierRouter(cfg, _SpyGw())  # type: ignore[arg-type]
    await router.run_critic(
        task_prompt="Cập nhật giá",
        contract_block="Contract",
        artifacts_evidence="Evidence",
        action_summary="Summary",
    )
    assert len(captured) == 1
    assert "confirmed_mutations_all" in captured[0]
    assert "[TẬP KHÓA ĐÓNG KÍN — ĐẦY ĐỦ 100%]" in captured[0]


# ---------------------------------------------------------------------------
# 5. Standalone batch_http Helper & Harbor Prompt/Setup Integration
# ---------------------------------------------------------------------------


def test_batch_http_immutable_baseline_partial_failures_and_no_blind_resend(tmp_path: Path) -> None:
    # A. Immutable baseline: second call MUST NOT overwrite existing baseline!
    base_file = tmp_path / "baseline.json"
    b1 = batch_http.capture_baseline(
        [
            {"sku": "SP01", "cost": 100, "price": 150},
            {"sku": "SP02", "cost": 200, "price": 300},
            {"sku": "SP03", "cost": 300, "price": 450},
        ],
        key_field="sku",
        save_path=base_file,
    )
    b2 = batch_http.capture_baseline(
        [
            {"sku": "SP01", "cost": 999, "price": 999},
            {"sku": "SP02", "cost": 999, "price": 999},
        ],
        key_field="sku",
        save_path=base_file,
    )
    assert b2 == b1
    assert b2["SP01"]["price"] == 150

    # B. Live local HTTP server testing:
    # - SP01: POST 200 + GET read-back shows updated price/cost
    # - SP02: POST 422 HTTP error (partial failure isolated, does NOT abort SP03)
    # - SP03: POST mutates server state AND drops connection/times out -> MUST NOT resend POST, MUST GET read-back!
    state: dict[str, dict[str, Any]] = {
        "SP01": {"sku": "SP01", "cost": 100, "price": 150},
        "SP02": {"sku": "SP02", "cost": 200, "price": 300},
        "SP03": {"sku": "SP03", "cost": 300, "price": 450},
    }
    post_counts: dict[str, int] = {"SP01": 0, "SP02": 0, "SP03": 0}
    get_counts: dict[str, int] = {"SP01": 0, "SP02": 0, "SP03": 0}
    seen_cookies: list[str | None] = []

    class _BatchHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            seen_cookies.append(self.headers.get("Cookie"))
            sku = self.path.rstrip("/").split("/")[-1]
            get_counts[sku] = get_counts.get(sku, 0) + 1
            if sku not in state:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(state[sku]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            seen_cookies.append(self.headers.get("Cookie"))
            parts = self.path.strip("/").split("/")
            sku = parts[-2] if len(parts) >= 2 else ""
            post_counts[sku] = post_counts.get(sku, 0) + 1
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

            if sku == "SP02":
                err = json.dumps({"error": "invalid price"}).encode("utf-8")
                self.send_response(422)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

            if sku == "SP03":
                # Simulate server applying write then stalling past client timeout!
                state[sku].update(payload)
                time.sleep(0.45)
                try:
                    self.send_response(200)
                    self.end_headers()
                except Exception:
                    pass
                return

            state[sku].update(payload)
            body = json.dumps({"ok": True, **state[sku]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    cookie_file = tmp_path / ".vh_session_backup"
    cookie_file.write_text("# comment\nsession=batch_tok\n", encoding="utf-8")
    assert batch_http.load_session_cookie(cookie_file) == "session=batch_tok"

    class _ThreadingServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True

    with _ThreadingServer(("127.0.0.1", 0), _BatchHandler) as httpd:
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            summary = batch_http.execute_batch_updates(
                [
                    {"id": "SP01", "method": "POST", "url": f"{base}/api/v1/products/SP01/price", "json_data": {"cost": 110, "price": 170}},
                    {"id": "SP02", "method": "POST", "url": f"{base}/api/v1/products/SP02/price", "json_data": {"cost": -1, "price": 0}},
                    {"id": "SP03", "method": "POST", "url": f"{base}/api/v1/products/SP03/price", "json_data": {"cost": 320, "price": 480}},
                ],
                cookie=batch_http.load_session_cookie(cookie_file),
                verify_url_template=f"{base}/api/v1/products/{{id}}",
                baseline=b1,
                timeout_sec=0.2,
            )
        finally:
            httpd.shutdown()

    assert summary["total"] == 3
    assert summary["ok_count"] == 1
    assert summary["http_error_count"] == 1
    assert summary["unknown_count"] == 1
    assert summary["all_ok"] is False

    by_id = {r["id"]: r for r in summary["results"]}
    # SP01 succeeded + read back + exact diff
    assert by_id["SP01"]["status"] == "ok"
    assert by_id["SP01"]["http_status"] == 200
    assert by_id["SP01"]["before"] == {"sku": "SP01", "cost": 100, "price": 150}
    assert by_id["SP01"]["after"] == {"sku": "SP01", "cost": 110, "price": 170}
    assert by_id["SP01"]["changed_fields"] == ["cost", "price"]

    # SP02 captured partial HTTP error cleanly without aborting batch
    assert by_id["SP02"]["status"] == "http_error"
    assert by_id["SP02"]["http_status"] == 422

    # SP03 timed out on POST -> MUST NEVER resend POST, MUST read back via GET!
    assert post_counts["SP03"] == 1
    assert get_counts["SP03"] == 1
    assert by_id["SP03"]["status"] == "unknown_readback_checked"
    assert by_id["SP03"]["readback"] == {"sku": "SP03", "cost": 320, "price": 480}
    assert by_id["SP03"]["changed_fields"] == ["cost", "price"]
    assert all(ck == "session=batch_tok" for ck in seen_cookies)


def test_harbor_prompt_includes_batch_http_guidance_only_for_web(monkeypatch: pytest.MonkeyPatch) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    meta_web = ha._RemoteProbeMeta(has_session=True, biz_hosts=["shop.local"])
    _, web_prompt = ha._build_harbor_system_prompt(
        "Cập nhật giá sản phẩm",
        meta_web,
        {"biz_http", "python_exec", "write_file"},
        has_web=True,
    )
    assert "vh_batch_http" in web_prompt
    assert "execute_batch_updates" in web_prompt

    meta_noweb = ha._RemoteProbeMeta()
    _, noweb_prompt = ha._build_harbor_system_prompt(
        "Tính bảng lương",
        meta_noweb,
        {"python_exec", "write_file"},
        has_web=False,
    )
    assert "vh_batch_http" not in noweb_prompt


def test_verifier_probe_run_stage_a_probe_saves_snapshot_and_catches_10_vs_3(tmp_path: Path) -> None:
    from vnpt_harness.tools.verifier_probe import run_stage_a_probe

    raw_s0101, price_skus, cost_only_skus = _make_s0101_db_diff_lines()
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    db_file = tmp_path / "db_diff.jsonl"
    db_file.write_text(raw_s0101, encoding="utf-8")
    snap_dir = tmp_path / "snap"

    good_ans = {
        "da_doi_gia_ban": list(price_skus),
        "giu_gia_ban": [
            {"ma_hang": cost_only_skus[0], "ma_ly_do": "DANG_KHUYEN_MAI"},
            *[{"ma_hang": s, "ma_ly_do": "KHONG_GIAM_GIA_BAN"} for s in cost_only_skus[1:]],
            {"ma_hang": "SP497980", "ma_ly_do": "NGUNG_KINH_DOANH"},
        ],
    }
    ans_path = out_dir / "answer.json"
    ans_path.write_text(json.dumps(good_ans, ensure_ascii=False), encoding="utf-8")

    res_ok = run_stage_a_probe(
        expected_paths=[str(ans_path)],
        mentions_out=True,
        expected_schema={"da_doi_gia_ban": "list", "giu_gia_ban": "list"},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out_dir),
        db_diff_file=str(db_file),
        action_log_file=str(tmp_path / "no_action.jsonl"),
        files_manifest_file=str(tmp_path / "no_manifest.json"),
        snapshot_dir=str(snap_dir),
    )
    assert res_ok["issues"] == []
    assert res_ok["db_state"]["complete"] is True
    assert (snap_dir / "manifest.json").is_file()
    assert (snap_dir / "files" / "answer.json").is_file()

    # Overwrite with 3/10 broken answer -> Stage A catches immediately
    bad_ans = {
        "da_doi_gia_ban": list(price_skus[:3]),
        "giu_gia_ban": [
            *[{"ma_hang": s, "ma_ly_do": "KHONG_GIAM_GIA_BAN"} for s in price_skus[3:]],
            {"ma_hang": "SP497980", "ma_ly_do": "NGUNG_KINH_DOANH"},
        ],
    }
    ans_path.write_text(json.dumps(bad_ans, ensure_ascii=False), encoding="utf-8")
    res_bad = run_stage_a_probe(
        expected_paths=[str(ans_path)],
        mentions_out=True,
        expected_schema={"da_doi_gia_ban": "list", "giu_gia_ban": "list"},
        forbid_input_edits=False,
        period_expected=None,
        output_dir=str(out_dir),
        db_diff_file=str(db_file),
        action_log_file=str(tmp_path / "no_action.jsonl"),
        files_manifest_file=str(tmp_path / "no_manifest.json"),
        snapshot_dir=str(snap_dir),
    )
    assert any("10 mã" in iss and "3 mã" in iss for iss in res_bad["issues"])
