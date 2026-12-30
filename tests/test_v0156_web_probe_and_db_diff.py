"""Regression tests for vnpt-builder-harness v0.15.6:
1. Turn-0 /api/v1/me active module discovery + priority-ordered non-truncated web routes (cap 45).
2. Deterministic net final-state summarizer for /out/db_diff.jsonl (collapsing reverted writes).
3. Critic Contract 3a unseen-image anti-hallucination & net-state db_diff rule.
"""

from __future__ import annotations

import http.server
import importlib
import inspect
import json
import re
import socketserver
import sys
import threading
import time
import types
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from vnpt_harness import __version__
from vnpt_harness.config import HarnessConfig
from vnpt_harness.llm.router import ThreeTierRouter
from vnpt_harness.llm.telemetry import GatewayTelemetry
from vnpt_harness.types import LLMResponse, ModelTier, TokenUsage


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


def test_version_is_0_15_6() -> None:
    assert __version__.startswith(("0.15.", "0.16."))


def test_turn0_probe_script_compiles_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    compile(ha._TURN0_PROBE_SCRIPT, "turn0_probe_script", "exec")
    assert "web_modules" in ha._TURN0_PROBE_SCRIPT
    assert "/api/v1/me" in ha._TURN0_PROBE_SCRIPT
    assert "[:45]" in ha._TURN0_PROBE_SCRIPT


def test_prioritize_web_routes_puts_forms_writes_and_active_modules_first_with_cap_45(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    base = "http://shop.local:8080"
    # 36 alphabetical inactive API routes starting with a-i that previously pushed p/s routes past truncation
    inactive_a_to_i = [
        f"{base}/api/v1/{name}"
        for name in [
            "accounts",
            "analytics",
            "analytics/daily",
            "approvals",
            "assets",
            "audit",
            "audit/logs",
            "backups",
            "banners",
            "batches",
            "billing",
            "branches",
            "budgets",
            "campaigns",
            "categories",
            "channels",
            "checkins",
            "commissions",
            "contacts",
            "contracts",
            "coupons",
            "currencies",
            "customers",
            "dashboards",
            "deliveries",
            "departments",
            "discounts",
            "documents",
            "employees",
            "events",
            "exports",
            "feedback",
            "files",
            "groups",
            "history",
            "inventory",
        ]
    ]
    routes = (
        [f"{base}/page/{i}" for i in range(6)]
        + [f"LANDING:{base}/"]
        + inactive_a_to_i
        + [
            f"{base}/api/v1/products",
            f"{base}/api/v1/promotions",
            f"{base}/api/v1/suppliers",
            f"POST {base}/api/v1/products/{{param}}/price",
            f"POST {base}/api/v1/inventory/{{param}}/adjust",
            f"FORM:POST {base}/search fields=q",
        ]
    )

    ordered = ha._prioritize_web_routes(
        routes,
        active_modules=["promotions (Khuyến mãi)", "suppliers (Nhà cung cấp)", "catalog (Hàng hóa)"],
        limit=45,
    )

    assert len(ordered) == 45
    # 1. FORM first
    assert ordered[0] == f"FORM:POST {base}/search fields=q"
    # 2. Explicit write routes next (active-module write before inactive write)
    assert ordered[1] == f"POST {base}/api/v1/products/{{param}}/price"
    assert ordered[2] == f"POST {base}/api/v1/inventory/{{param}}/adjust"
    # 3. Active module routes next (catalog -> product, promotions, suppliers)
    top_active = ordered[3:6]
    assert set(top_active) == {
        f"{base}/api/v1/products",
        f"{base}/api/v1/promotions",
        f"{base}/api/v1/suppliers",
    }
    # 4. Remaining /api/ routes follow (all 36 a-i routes still fit within cap 45!)
    assert f"{base}/api/v1/analytics" in ordered
    assert f"{base}/api/v1/inventory" in ordered
    assert ordered.index(f"{base}/api/v1/products") < ordered.index(f"{base}/api/v1/accounts")
    assert ordered.index(f"{base}/api/v1/suppliers") < ordered.index(f"{base}/api/v1/inventory")
    # 5. LANDING / generic HTML routes last
    assert ordered.index(f"{base}/api/v1/inventory") < ordered.index(f"LANDING:{base}/")


def test_turn0_probe_script_parses_me_modules_and_prioritizes_spa_bundle_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    inactive_names = (
        [f"a{i:02d}_endpoint" for i in range(12)]
        + [f"b{i:02d}_endpoint" for i in range(12)]
        + [f"c{i:02d}_endpoint" for i in range(12)]
    )
    js_lines = [f"fetch('/api/v1/{nm}');" for nm in inactive_names]
    js_lines.extend(
        [
            "fetch('/api/v1/products');",
            "fetch('/api/v1/promotions');",
            "fetch('/api/v1/suppliers');",
            "fetch(`/api/v1/products/${sku}/price`, { method: 'POST', body: '{}' });",
        ]
    )
    app_js = "\n".join(js_lines)
    index_html = (
        "<!doctype html><html><head><script src='/assets/app.js'></script></head>"
        "<body>"
        + ("<!-- padding -->" * 200)
        + "<a href='/about'>About</a><a href='/help'>Help</a>"
        + "</body></html>"
    )
    me_payload = json.dumps(
        {
            "user": "staff01",
            "modules": [
                {"key": "promotions", "label": "Khuyến mãi"},
                {"key": "suppliers", "label": "Nhà cung cấp"},
                {"key": "catalog", "label": "Hàng hóa"},
                {"key": "inventory", "label": "Tồn kho", "enabled": False},
            ],
        },
        ensure_ascii=False,
    )

    class _SpaHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.headers.get("Cookie") != "session=tok123":
                self.send_response(401)
                self.end_headers()
                return
            if self.path == "/api/v1/me":
                body = me_payload.encode("utf-8")
                ctype = "application/json; charset=utf-8"
            elif self.path == "/assets/app.js":
                body = app_js.encode("utf-8")
                ctype = "application/javascript; charset=utf-8"
            else:
                body = index_html.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with socketserver.TCPServer(("127.0.0.1", 0), _SpaHandler) as httpd:
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            marker = "# Turn-0 Web API Bootstrap:"
            end_marker = "tools = [t for t in"
            probe_script = ha._TURN0_PROBE_SCRIPT
            snippet = probe_script[probe_script.index(marker) : probe_script.index(end_marker)]
            snippet = snippet.replace("f'http://{host}:8080'", f"f'http://{{host}}:{port}'")

            sess_file = tmp_path / ".session"
            sess_file.write_text("session=tok123\n", encoding="utf-8")
            ns: dict[str, Any] = {
                "re": re,
                "time": time,
                "urllib": SimpleNamespace(parse=urllib.parse, request=urllib.request),
                "biz_hosts": ["127.0.0.1"],
                "backup": tmp_path / ".missing",
                "sess": sess_file,
            }
            exec(compile(snippet, "turn0_web_bootstrap_v0156", "exec"), ns)
            routes: list[str] = ns["web_routes"]
            modules: list[str] = ns["web_modules"]
        finally:
            httpd.shutdown()

    assert modules == [
        "promotions (Khuyến mãi)",
        "suppliers (Nhà cung cấp)",
        "catalog (Hàng hóa)",
    ]
    base = f"http://127.0.0.1:{port}"
    assert routes[0] == f"POST {base}/api/v1/products/{{param}}/price"
    assert set(routes[1:4]) == {
        f"{base}/api/v1/products",
        f"{base}/api/v1/promotions",
        f"{base}/api/v1/suppliers",
    }
    # All 36 a-c API routes + 4 active/write + API_OK:/api/v1/me = 41 <= 45 -> zero API routes truncated!
    assert f"{base}/api/v1/c11_endpoint" in routes
    assert len(routes) <= 45


@pytest.mark.asyncio
async def test_probe_remote_container_and_prompt_surface_active_modules_and_45_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    base = "http://shop.local:8080"
    many_routes = [f"{base}/api/v1/r{i:02d}" for i in range(42)] + [
        f"{base}/api/v1/products",
        f"{base}/api/v1/promotions",
        f"POST {base}/api/v1/products/{{param}}/price",
    ]
    probe_json = {
        "files": ["files/bang_gia.png"],
        "has_output": True,
        "has_session": True,
        "biz_hosts": ["shop.local"],
        "web_modules": ["promotions (Khuyến mãi)", "suppliers (Nhà cung cấp)", "catalog (Hàng hóa)"],
        "web_routes": many_routes,
        "gui_mode": None,
        "gui_display": ":99",
        "has_xlsx": False,
        "img_count": 1,
        "pdf_count": 0,
        "office_doc_count": 0,
        "has_vh_xlsx": True,
        "tools": ["python3"],
        "py_pkgs": [],
    }

    class _MockEnv:
        async def upload_file(self, *, source_path: Path, target_path: str) -> None:
            return None

        async def exec(self, *, command: str, timeout_sec: int = 15) -> Any:
            return SimpleNamespace(return_code=0, stdout=json.dumps(probe_json, ensure_ascii=False), stderr="")

    env_info, meta = await ha._probe_remote_container(_MockEnv(), skip_xlsx_upload=True)
    assert meta.web_modules == [
        "promotions (Khuyến mãi)",
        "suppliers (Nhà cung cấp)",
        "catalog (Hàng hóa)",
    ]
    assert len(meta.web_routes) == 45
    assert meta.web_routes[0] == f"POST {base}/api/v1/products/{{param}}/price"
    assert any(t.startswith("active_modules:") and "catalog (Hàng hóa)" in t for t in env_info.available_tools)
    discovered_entry = [t for t in env_info.available_tools if t.startswith("discovered_routes:")][0]
    assert f"{base}/api/v1/r41" in discovered_entry

    _, prompt = ha._build_harbor_system_prompt(
        "Cập nhật giá hàng loạt trên shop.local",
        meta,
        {"biz_http", "python_exec", "write_file", "verify_artifact"},
        has_web=True,
    )
    assert "Module đang bật" in prompt
    assert "catalog (Hàng hóa)" in prompt
    assert "promotions (Khuyến mãi)" in prompt
    assert f"{base}/api/v1/r41" in prompt
    assert ha._RemoteProbeMeta().web_modules == []


def test_summarize_db_diff_jsonl_collapses_reverted_writes_and_reports_net_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    raw_lines = [
        # SP497980: mistakenly changed 26500 -> 30200, then reverted 30200 -> 26500
        json.dumps(
            {
                "op": "update",
                "table": "products",
                "old": {"sku": "SP497980", "name": "Bánh gạo", "cost": 26500, "price": 35000},
                "row": {"sku": "SP497980", "name": "Bánh gạo", "cost": 30200, "price": 35000},
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "op": "update",
                "table": "products",
                "old": {"sku": "SP497980", "name": "Bánh gạo", "cost": 30200, "price": 35000},
                "row": {"sku": "SP497980", "name": "Bánh gạo", "cost": 26500, "price": 35000},
            },
            ensure_ascii=False,
        ),
        # SP447485: multi-step update ending at cost=186230, price=231000
        json.dumps(
            {
                "op": "update",
                "table": "products",
                "old": {"sku": "SP447485", "cost": 169300, "price": 210000},
                "row": {"sku": "SP447485", "cost": 180000, "price": 210000},
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "op": "update",
                "table": "products",
                "old": {"sku": "SP447485", "cost": 180000, "price": 210000},
                "row": {"sku": "SP447485", "cost": 186230, "price": 231000},
            },
            ensure_ascii=False,
        ),
        # Insert + delete + fallback lines
        json.dumps(
            {
                "op": "insert",
                "table": "promotions",
                "row": {"code": "KM10", "discount_pct": 10},
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "op": "delete",
                "table": "coupons",
                "old": {"id": 99, "title": "Expired"},
                "row": None,
            },
            ensure_ascii=False,
        ),
        json.dumps({"note": "unkeyed metadata event"}),
        "not-valid-json-line",
    ]

    summary = ha._summarize_db_diff_jsonl("\n".join(raw_lines))

    # Reverted record marked explicitly, and intermediate value 30200 is completely suppressed!
    assert "products[SP497980]" in summary
    assert "HOÀN TÁC VỀ GIÁ TRỊ GỐC" in summary
    assert "30200" not in summary

    # Real net update collapses 169300 -> 180000 -> 186230 into exact net 169300 -> 186230
    assert "products[SP447485]" in summary
    assert "cost: 169300 -> 186230" in summary
    assert "price: 210000 -> 231000" in summary
    assert "180000" not in summary

    # Insert, delete, and fallback lines preserved cleanly
    assert "promotions[KM10]" in summary
    assert "INSERT" in summary
    assert "coupons[99]" in summary
    assert "DELETE" in summary
    assert "not-valid-json-line" in summary
    assert "unkeyed metadata event" in summary

    # Verify helper source compiles standalone as injected into _remote_verifier_probe
    standalone_src = "from __future__ import annotations\nimport json\nfrom typing import Any\n" + inspect.getsource(
        ha._summarize_db_diff_jsonl
    )
    compile(standalone_src, "remote_db_diff_helper", "exec")


@pytest.mark.asyncio
async def test_critic_system_prompt_includes_unseen_image_and_net_db_diff_rules() -> None:
    captured_systems: list[str] = []

    class _SpyGateway:
        def __init__(self) -> None:
            self.telemetry = GatewayTelemetry()

        async def complete(self, *, system_prompt: str, model: str, tier: ModelTier, **_kwargs: Any) -> LLMResponse:
            captured_systems.append(system_prompt)
            return LLMResponse(
                text='{"verdict": "PASS", "defects": [], "fix_instructions": ""}',
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(50, 10),
                tier=tier,
                model=model,
            )

    cfg = HarnessConfig(
        base_url="https://api.genai.vnpt.vn/llm/v1",
        api_key="test-key",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
    )
    router = ThreeTierRouter(cfg, _SpyGateway())  # type: ignore[arg-type]
    verdict = await router.run_critic(
        task_prompt="Cập nhật giá",
        contract_block="Contract",
        artifacts_evidence="Evidence",
        action_summary="Summary",
        deadline_monotonic=time.monotonic() + 120.0,
    )
    assert verdict.passed is True
    assert len(captured_systems) == 1
    sys_txt = captured_systems[0]
    assert "KHÔNG được đính kèm trong lượt Critic này" in sys_txt
    assert "TRẠNG THÁI RÒNG CUỐI CÙNG" in sys_txt
    assert "HOÀN TÁC VỀ GIÁ TRỊ GỐC" in sys_txt
