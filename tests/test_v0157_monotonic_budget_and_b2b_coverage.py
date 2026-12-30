"""Unit tests for vnpt-builder-harness v0.15.7 fixes:
1. Monotonic ProgressGuard.request_budget + 75s Swift fallback deadline.
2. batch_vision_read & TwoStageVerifier non-visual text extension skip (no Stage-A deadlock).
3. _TURN0_PROBE_SCRIPT JS helper relative write-route extraction.
"""

from __future__ import annotations

import base64
import http.server
import io
import json
import re
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from vnpt_harness import __version__
from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.progress_guard import ProgressGuard
from vnpt_harness.core.verifier import TwoStageVerifier
from vnpt_harness.llm.gateway import OpenAIGatewayProvider
from vnpt_harness.llm.router import RoutingContext, ThreeTierRouter
from vnpt_harness.tools.remote_tools import RemoteBatchVisionTool
from vnpt_harness.types import ConversationMessage, LLMResponse, ModelTier, TokenUsage


def _load_turn0_probe_script() -> str:
    src = (Path(__file__).resolve().parents[1] / "src" / "vnpt_harness" / "harbor_agent.py").read_text(
        encoding="utf-8"
    )
    m = re.search(r'_TURN0_PROBE_SCRIPT = r"""(.*?)"""', src, flags=re.DOTALL)
    assert m is not None, "_TURN0_PROBE_SCRIPT literal not found"
    return m.group(1)


def test_version_is_at_least_0_15_7() -> None:
    parts = tuple(int(p) for p in __version__.split(".")[:3])
    assert parts >= (0, 15, 7)


@pytest.mark.parametrize("sample_latency", [30.0, 90.0, 120.0, 150.0])
def test_progress_guard_request_budget_strictly_monotonic(sample_latency: float) -> None:
    guard = ProgressGuard()
    guard.record(sample_latency)

    # Exact regression case from d1.cap-nhat-gia-hang-loat.s0101 (remaining=146.9, reserve=120)
    if guard.reserve == 120:
        assert guard.request_budget(146.9) >= 80.0
        assert guard.request_budget(146.9) == 80

    # Strictly non-decreasing across remaining = 13..500 (plus fractional points around reserve + 25)
    probes = sorted(
        set(
            list(range(13, 501))
            + [
                guard.reserve + 24.5,
                guard.reserve + 24.9,
                guard.reserve + 25.0,
                guard.reserve + 25.1,
                guard.reserve + 26.9,
            ]
        )
    )
    prev_budget = 0.0
    for rem in probes:
        cur = guard.request_budget(rem)
        assert cur >= prev_budget, (
            f"Non-monotonic dip at remaining={rem} (reserve={guard.reserve}): {cur} < {prev_budget}"
        )
        assert cur <= 115
        prev_budget = cur


@pytest.mark.asyncio
async def test_router_pro_fallback_swift_deadline_uses_75s_and_clamps_to_task_deadline() -> None:
    seen_swift_deadlines: list[float | None] = []

    class _TimeoutProGateway(OpenAIGatewayProvider):
        async def complete(self, **kwargs: Any) -> LLMResponse:
            tier = kwargs["tier"]
            if tier == ModelTier.PRO:
                raise TimeoutError("V Pro quota/http timeout")
            seen_swift_deadlines.append(kwargs.get("deadline_monotonic"))
            return LLMResponse(
                text="ok swift",
                tool_calls=[],
                finish_reason="stop",
                model="vnptai-hackathon-2026/v-swift",
                tier=ModelTier.SWIFT,
                usage=TokenUsage(12, 6),
            )

    cfg = HarnessConfig(
        base_url="https://api.example/v1",
        api_key="x",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
        default_orchestrator_tier="pro",
    )
    router = ThreeTierRouter(cfg, _TimeoutProGateway(base_url=cfg.base_url, api_key="x"))

    # Case 1: ample task time (120s left) while per-turn deadline is short (20s) -> extends to ~75s
    now = time.monotonic()
    resp1 = await router.complete_orchestrator(
        messages=[ConversationMessage(role="user", content="hi")],
        system_prompt="sys",
        tools=[],
        ctx=RoutingContext(
            turn=2,
            deadline_monotonic=now + 20.0,
            task_deadline_monotonic=now + 120.0,
        ),
    )
    assert resp1.tier == ModelTier.SWIFT
    assert seen_swift_deadlines[-1] is not None
    rem1 = seen_swift_deadlines[-1] - now
    assert 72.0 <= rem1 <= 78.0

    # Case 2: task deadline is closer (50s left < 75s) -> clamped by fb_deadline (task_deadline)
    now2 = time.monotonic()
    task_dl2 = now2 + 50.0
    resp2 = await router.complete_orchestrator(
        messages=[ConversationMessage(role="user", content="hi2")],
        system_prompt="sys",
        tools=[],
        ctx=RoutingContext(
            turn=3,
            deadline_monotonic=now2 + 20.0,
            task_deadline_monotonic=task_dl2,
        ),
    )
    assert resp2.tier == ModelTier.SWIFT
    assert seen_swift_deadlines[-1] is not None
    assert seen_swift_deadlines[-1] <= task_dl2 + 0.05
    assert seen_swift_deadlines[-1] >= task_dl2 - 1.0


@pytest.mark.asyncio
async def test_batch_vision_read_skips_csv_and_verifier_does_not_block_stage_a(tmp_path: Path) -> None:
    png_path = tmp_path / "invoice.png"
    buf = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(buf, format="PNG")
    png_path.write_bytes(buf.getvalue())

    csv_path = tmp_path / "PL-101.csv"
    csv_path.write_text("sku,price\nSP01,10000\n", encoding="utf-8")

    # Execute the actual python script produced by RemoteBatchVisionTool locally
    async def _local_exec(*, command: str, timeout_sec: int = 45) -> SimpleNamespace:
        m = re.search(r"b64decode\('([^']+)'\)", command)
        assert m is not None
        script = base64.b64decode(m.group(1)).decode("utf-8")
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        return SimpleNamespace(return_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    async def _fake_flash(**_kwargs: Any) -> str:
        return "invoice.png: SP01 = 10000"

    tool = RemoteBatchVisionTool(
        SimpleNamespace(exec=_local_exec),
        router=SimpleNamespace(offload_flash=_fake_flash),  # type: ignore[arg-type]
    )
    res = await tool.execute(
        {"paths": [str(png_path), str(csv_path)], "question": "Đọc mã hàng và giá"}
    )
    assert not res.is_error
    assert "skipped_non_visual" in res.content
    assert "python_exec" in res.content

    cov_idx = res.content.index("[COVERAGE REPORT]")
    cov_line = next(ln for ln in res.content[cov_idx:].splitlines()[1:] if ln.startswith("{"))
    cov = json.loads(cov_line)
    assert cov["missing"] == []
    assert len(cov["skipped_non_visual"]) == 1
    assert cov["skipped_non_visual"][0]["ext"] == ".csv"

    # TwoStageVerifier must NOT block Stage A after this tool execution
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Đọc đơn hàng B2B và ghi kết quả.",
        contract=TaskContract(goal_summary="B2B orders"),
        enable_critic=False,
    )
    verifier.note_tool_execution(
        "batch_vision_read",
        {"paths": [str(png_path), str(csv_path)], "question": "Đọc mã hàng"},
        res.content,
        False,
    )
    assert verifier.pending_evidence_issues() == []


def test_verifier_ignores_non_visual_unsupported_ext_but_blocks_missing_pdf_or_png(tmp_path: Path) -> None:
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Đọc hóa đơn và đối chiếu bảng giá.",
        contract=TaskContract(goal_summary="Reconcile"),
        enable_critic=False,
    )

    # 1. Legacy/direct `unsupported_ext:.csv` and `.xlsx` in `missing` must NEVER block Stage A
    cov_csv = {
        "items_read": 1,
        "items_read_paths": ["/app/files/inv.png"],
        "missing": [
            {"path": "/app/files/PL-101.csv", "reason": "unsupported_ext:.csv"},
            {"path": "/app/files/bang_gia.xlsx", "reason": "unsupported_ext:.xlsx"},
        ],
        "decode_errors": [],
        "truncated_items": [],
        "pdf_pages_info": [],
    }
    verifier.note_tool_execution(
        "batch_vision_read",
        {"paths": ["/app/files/inv.png", "/app/files/PL-101.csv", "/app/files/bang_gia.xlsx"]},
        f"[V Flash 128K]\n[COVERAGE REPORT]\n{json.dumps(cov_csv, ensure_ascii=False)}",
        False,
    )
    assert verifier.pending_evidence_issues() == []

    # Even if `_pending_coverage` somehow already contains `unsupported_ext:.csv`, pending_evidence_issues ignores it
    verifier._pending_coverage["/app/files/PL-101.csv"] = {"missing": "unsupported_ext:.csv"}
    assert verifier.pending_evidence_issues() == []
    verifier._pending_coverage.clear()

    # 2. Genuinely missing / unreadable `.pdf` and `.png` MUST STILL block Stage A
    cov_missing_visual = {
        "items_read": 0,
        "items_read_paths": [],
        "missing": [
            {"path": "/app/files/scan_01.pdf", "reason": "pdf_render_failed"},
            {"path": "/app/files/receipt.png", "reason": "not_found"},
        ],
        "decode_errors": [],
        "truncated_items": [],
        "pdf_pages_info": [],
    }
    verifier.note_tool_execution(
        "batch_vision_read",
        {"paths": ["/app/files/scan_01.pdf", "/app/files/receipt.png"]},
        f"[V Flash 128K]\n[COVERAGE REPORT]\n{json.dumps(cov_missing_visual, ensure_ascii=False)}",
        False,
    )
    issues = verifier.pending_evidence_issues()
    assert len(issues) == 2
    assert any("scan_01.pdf" in msg and "pdf_render_failed" in msg for msg in issues)
    assert any("receipt.png" in msg and "not_found" in msg for msg in issues)


def _run_turn0_web_bootstrap(tmp_path: Path, app_js: str) -> tuple[list[str], int]:
    probe_script = _load_turn0_probe_script()
    compile(probe_script, "turn0_probe_script", "exec")

    index_html = (
        "<!doctype html><html><head><script src='/assets/app.js'></script></head>"
        "<body><div id='root'></div></body></html>"
    )

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path == "/assets/app.js":
                body = app_js.encode("utf-8")
                ctype = "application/javascript; charset=utf-8"
            elif self.path == "/api/v1/me":
                body = json.dumps({"modules": [{"key": "catalog", "label": "Catalog"}]}).encode("utf-8")
                ctype = "application/json; charset=utf-8"
            else:
                body = index_html.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with socketserver.TCPServer(("127.0.0.1", 0), _Handler) as httpd:
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            marker = "# Turn-0 Web API Bootstrap:"
            end_marker = "tools = [t for t in"
            snippet = probe_script[probe_script.index(marker) : probe_script.index(end_marker)]
            snippet = snippet.replace("f'http://{host}:8080'", f"f'http://{{host}}:{port}'")

            sess_file = tmp_path / ".session"
            sess_file.write_text("session=tok_v0157\n", encoding="utf-8")
            ns: dict[str, Any] = {
                "re": re,
                "time": time,
                "urllib": SimpleNamespace(parse=urllib.parse, request=urllib.request),
                "biz_hosts": ["127.0.0.1"],
                "backup": tmp_path / ".missing",
                "sess": sess_file,
            }
            exec(compile(snippet, "turn0_web_bootstrap_v0157", "exec"), ns)
            return list(ns["web_routes"]), port
        finally:
            httpd.shutdown()


def test_turn0_probe_extracts_relative_js_helper_write_routes_with_api_v1_base(tmp_path: Path) -> None:
    app_js = r"""
    const API_BASE = "/api/v1";
    async function api(method, path, body) {
      return fetch(`${API_BASE}/${path}`, { method, body: body ? JSON.stringify(body) : undefined });
    }
    async function loadProduct(sku) {
      const enc = encodeURIComponent(sku);
      return api("GET", `products/${enc}`);
    }
    async function savePrice(sku, v) {
      const enc = encodeURIComponent(sku);
      return api("POST", `products/${enc}/price`, v);
    }
    async function saveCost(sku, v) {
      return post(`products/${sku}/cost`, v);
    }
    async function updateOrder(id, v) {
      return api("PATCH", `orders/${id}/status`, v);
    }
    """
    routes, port = _run_turn0_web_bootstrap(tmp_path, app_js)
    base = f"http://127.0.0.1:{port}"

    assert f"POST {base}/api/v1/products/{{param}}/price" in routes
    assert f"POST {base}/api/v1/products/{{param}}/cost" in routes
    assert f"PATCH {base}/api/v1/orders/{{param}}/status" in routes
    # GET helper call must NOT be misclassified as a write route
    assert f"POST {base}/api/v1/products/{{param}}" not in routes
    assert f"GET {base}/api/v1/products/{{param}}" not in routes
    # Write routes should be prioritized ahead of generic landing routes
    assert routes.index(f"POST {base}/api/v1/products/{{param}}/price") < 5


def test_turn0_probe_extracts_relative_js_helper_write_routes_without_api_base(tmp_path: Path) -> None:
    app_js = r"""
    async function savePrice(sku, v) {
      const enc = encodeURIComponent(sku);
      return api("POST", `products/${enc}/price`, v);
    }
    """
    routes, _port = _run_turn0_web_bootstrap(tmp_path, app_js)
    assert "POST products/{param}/price" in routes
