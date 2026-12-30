"""Regression tests for vnpt-builder-harness v0.15.4:
1. RemoteInspectDocumentTool image refusal + binary leakage guard.
2. _TURN0_PROBE_SCRIPT Cookie-authenticated JS bundle route & verb extraction.
3. TwoStageVerifier failed HTTP write detection, record-level Stage-A gate, and Critic protocol error status.
"""

from __future__ import annotations

import http.server
import json
import re
import socketserver
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from vnpt_harness import __version__
from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.verifier import TwoStageVerifier
from vnpt_harness.llm.router import CriticVerdict
from vnpt_harness.tools.remote_tools import RemoteInspectDocumentTool, _looks_like_binary_text


def _load_turn0_probe_script() -> str:
    src = (Path(__file__).resolve().parents[1] / "src" / "vnpt_harness" / "harbor_agent.py").read_text(encoding="utf-8")
    m = re.search(r'_TURN0_PROBE_SCRIPT = r"""(.*?)"""', src, flags=re.DOTALL)
    assert m is not None, "_TURN0_PROBE_SCRIPT raw literal not found"
    return m.group(1)


def test_version_is_0_15_x() -> None:
    assert __version__.startswith(("0.15.", "0.16."))


# ---------------------------------------------------------------------------
# BUG 1: RemoteInspectDocumentTool image refusal & binary leakage guard
# ---------------------------------------------------------------------------


class _FailIfExecEnv:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def exec(self, *, command: str, timeout_sec: int = 45) -> Any:
        self.calls.append(command)
        raise AssertionError("Container exec should NOT be called for image file extensions")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/app/files/bang_gia.png",
        "/app/files/hoa_don.JPG",
        "/app/files/scan.jpeg",
        "/app/files/receipt.webp",
        "/app/files/anim.gif",
        "/app/files/photo.bmp",
        "/app/files/doc.tif",
        "/app/files/doc.tiff",
    ],
)
async def test_inspect_document_rejects_image_extensions_without_exec(path: str) -> None:
    env = _FailIfExecEnv()
    tool = RemoteInspectDocumentTool(env)
    res = await tool.execute({"path": path})

    assert res.is_error is True
    assert env.calls == []
    assert "doc_ocr" in res.content
    assert "doc_table" in res.content
    assert "view_image" in res.content
    assert "batch_vision_read" in res.content
    assert "IHDR" not in res.content
    assert "\x89PNG" not in res.content


@pytest.mark.asyncio
async def test_inspect_document_guards_binary_png_and_nul_leakage_from_container() -> None:
    class _LeakyEnv:
        def __init__(self, stdout: str) -> None:
            self._stdout = stdout

        async def exec(self, *, command: str, timeout_sec: int = 45) -> Any:
            return SimpleNamespace(return_code=0, stdout=self._stdout, stderr="")

    # Case A: Container returned JSON payload containing UTF-8-replaced PNG signature + IHDR
    png_like = "\ufffdPNG\n\x1a\n\x00\x00\x00\rIHDR" + ("\x00\x01\x02\ufffd" * 200)
    env_a = _LeakyEnv(json.dumps({"text": png_like, "images": [], "total_pages": 0}))
    res_a = await RemoteInspectDocumentTool(env_a).execute({"path": "/app/files/mystery.dat"})
    assert res_a.is_error is True
    assert "IHDR" not in res_a.content
    assert "view_image" in res_a.content
    assert len(res_a.content) < 400

    # Case B: Container returned raw \x89PNG signature
    env_b = _LeakyEnv(json.dumps({"text": "\x89PNG\r\n\x1a\nrawbinary", "images": [], "total_pages": 0}))
    res_b = await RemoteInspectDocumentTool(env_b).execute({"path": "/app/files/noext"})
    assert res_b.is_error is True
    assert "\x89PNG" not in res_b.content

    # Case C: Container returned container-side BINARY_FILE sentinel
    env_c = _LeakyEnv(json.dumps({"error": "BINARY_FILE:/app/files/blob.bin"}))
    res_c = await RemoteInspectDocumentTool(env_c).execute({"path": "/app/files/blob.bin"})
    assert res_c.is_error is True
    assert "doc_ocr" in res_c.content

    # Case D: Container returned non-JSON raw binary stdout (JSON parse fallback)
    env_d = _LeakyEnv("\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + "A" * 500)
    res_d = await RemoteInspectDocumentTool(env_d).execute({"path": "/app/files/raw.bin"})
    assert res_d.is_error is True
    assert "IHDR" not in res_d.content

    # Case E: Normal Vietnamese UTF-8 text passes cleanly
    vn_text = "Bảng giá sản phẩm tháng 12\nSP001 | Cà phê sữa đá | 35.000đ\nSP002 | Trà đào cam sả | 45.000đ"
    assert not _looks_like_binary_text(vn_text)
    env_e = _LeakyEnv(json.dumps({"text": vn_text, "images": [], "total_pages": 0}, ensure_ascii=False))
    res_e = await RemoteInspectDocumentTool(env_e).execute({"path": "/app/files/bang_gia.txt"})
    assert res_e.is_error is False
    assert "Cà phê sữa đá" in res_e.content


# ---------------------------------------------------------------------------
# BUG 2: _TURN0_PROBE_SCRIPT Cookie-authenticated JS bundle route extractor
# ---------------------------------------------------------------------------


def test_turn0_probe_script_compiles_and_extracts_authenticated_js_routes(tmp_path: Path) -> None:
    probe_script = _load_turn0_probe_script()
    compile(probe_script, "turn0_probe_script", "exec")
    assert "_read_probe_cookie" in probe_script
    assert "_ProbeCookieRedirect" in probe_script
    assert "{param}" in probe_script

    # Verify the actual JS route + cookie logic inside _TURN0_PROBE_SCRIPT against a local HTTP server
    # that requires `Cookie: session=valid_tok` on BOTH `/` and `/assets/app.js`!
    seen_js_cookies: list[str | None] = []
    app_js = r"""
    async function loadProducts() {
      const r = await fetch('/api/v1/products');
      return r.json();
    }
    async function updatePrice(sku, price, cost) {
      const r = await fetch(`/api/v1/products/${encodeURIComponent(sku)}/price`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ price, cost })
      });
      return r.json();
    }
    async function updateCost(sku, cost) {
      return fetch(`/api/v1/products/${sku}/cost`, { method: "PUT", body: JSON.stringify({ cost }) });
    }
    async function cancelOrder(id) {
      return axios.delete('/api/v1/orders/' + id + '/cancel');
    }
    """
    index_html = (
        "<!doctype html><html><head><script src='/assets/app.js'></script></head>"
        "<body>"
        + "".join(f"<a href='/products/SP{i:02d}'>SP{i:02d}</a>" for i in range(1, 25))
        + "</body></html>"
    )

    class _AuthHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            ck = self.headers.get("Cookie")
            if self.path == "/assets/app.js":
                seen_js_cookies.append(ck)
            if ck != "session=valid_tok":
                body = "<html><body>Chưa đăng nhập</body></html>".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/assets/app.js":
                body = app_js.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = index_html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with socketserver.TCPServer(("127.0.0.1", 0), _AuthHandler) as httpd:
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            # Extract the Turn-0 Web API Bootstrap section directly from _TURN0_PROBE_SCRIPT and run it
            marker = "# Turn-0 Web API Bootstrap:"
            end_marker = "tools = [t for t in"
            start_idx = probe_script.index(marker)
            end_idx = probe_script.index(end_marker)
            snippet = probe_script[start_idx:end_idx]
            snippet = snippet.replace("f'http://{host}:8080'", f"f'http://{{host}}:{port}'")

            sess_file = tmp_path / ".session"
            sess_file.write_text("# comment\nsession=valid_tok\n", encoding="utf-8")
            missing_backup = tmp_path / ".missing_backup"

            ns: dict[str, Any] = {
                "re": re,
                "time": time,
                "urllib": __import__("urllib.request"),
                "biz_hosts": ["127.0.0.1"],
                "backup": missing_backup,
                "sess": sess_file,
            }
            import urllib.parse
            import urllib.request

            ns["urllib"] = SimpleNamespace(parse=urllib.parse, request=urllib.request)
            exec(compile(snippet, "turn0_web_bootstrap", "exec"), ns)
            routes: list[str] = ns["web_routes"]
        finally:
            httpd.shutdown()

    assert seen_js_cookies == ["session=valid_tok"]
    base = f"http://127.0.0.1:{port}"
    assert f"POST {base}/api/v1/products/{{param}}/price" in routes
    assert f"PUT {base}/api/v1/products/{{param}}/cost" in routes
    assert f"DELETE {base}/api/v1/orders/{{param}}/cancel" in routes
    assert f"{base}/api/v1/products" in routes
    # GET endpoint must not steal POST from the following fetch() call
    assert f"POST {base}/api/v1/products" not in routes
    # JS write routes must appear ahead of generic product hrefs so [:25] truncation never drops them
    assert routes.index(f"POST {base}/api/v1/products/{{param}}/price") < 10


# ---------------------------------------------------------------------------
# BUG 3: TwoStageVerifier failed write detection, Stage-A gate & Critic protocol status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verifier_blocks_failed_501_write_even_with_trailing_get_and_clears_after_2xx_readback(
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "answer.json").write_text('{"updated": 2}', encoding="utf-8")

    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Cập nhật giá sản phẩm trên web và ghi /app/output/answer.json",
        contract=TaskContract(deliverables=["output/answer.json"]),
        enable_critic=False,
    )

    # Simulate T24: python_exec tries PATCH (caught HTTPError 501) AND runs a trailing GET that prints 200
    patch_and_get_code = """
import urllib.request, json
for sku in ["SP01", "SP02"]:
    req = urllib.request.Request(f"http://shop.local:8080/api/v1/products/{sku}/price", data=b'{"price": 100}', method="PATCH")
    try:
        urllib.request.urlopen(req)
    except Exception as e:
        print(f"LỖI {sku}: {e}")
resp = urllib.request.urlopen("http://shop.local:8080/api/v1/products")
print("GET /api/v1/products -> 200")
"""
    patch_output = (
        "LỖI SP01: HTTP Error 501: Unsupported method ('PATCH')\n"
        "LỖI SP02: HTTP Error 501: Unsupported method ('PATCH')\n"
        "GET /api/v1/products -> 200"
    )
    verifier.note_tool_execution("python_exec", {"code": patch_and_get_code}, patch_output, is_error=False)

    assert verifier.mutation_count == 0
    assert verifier._failed_web_mutations == 1
    assert verifier.post_mutation_readback_verified is False

    issues = verifier.pending_evidence_issues()
    assert len(issues) == 1
    assert "404/405/500/501" in issues[0]
    assert "SKU" in issues[0] or "bản ghi" in issues[0]

    # Stage A MUST block and ask agent to retry!
    outcome1 = await verifier.verify_before_finish(deadline_monotonic=time.monotonic() + 120)
    assert outcome1.passed is False
    assert outcome1.stage == "stage_a"
    assert outcome1.should_retry is True

    # A GET-only call WITHOUT a real 2xx write must NOT clear the failed-mutation block!
    verifier.note_tool_execution(
        "biz_http",
        {"url": "http://shop.local:8080/api/v1/products", "method": "GET"},
        "HTTP 200 | GET http://shop.local:8080/api/v1/products",
        is_error=False,
    )
    assert verifier._failed_web_mutations == 1
    assert verifier.post_mutation_readback_verified is False
    assert verifier.pending_evidence_issues()

    # Now perform a real 2xx POST write (without read-back yet): still needs read-back!
    post_only_code = """
import urllib.request
req = urllib.request.Request("http://shop.local:8080/api/v1/products/SP01/price", data=b'{"price": 100}', method="POST")
with urllib.request.urlopen(req) as r:
    print("POST SP01 -> 200", r.read().decode())
"""
    verifier.note_tool_execution(
        "python_exec",
        {"code": post_only_code},
        'POST SP01 -> 200 {"ok": true, "sku": "SP01", "price": 100}',
        is_error=False,
    )
    assert verifier.mutation_count == 1
    assert verifier.post_mutation_readback_verified is False

    # Now perform post-mutation GET read-back -> clears failed-mutation block completely!
    verifier.note_tool_execution(
        "biz_http",
        {"url": "http://shop.local:8080/api/v1/products", "method": "GET"},
        'HTTP 200 | GET http://shop.local:8080/api/v1/products\nSP01 price=100',
        is_error=False,
    )
    assert verifier._failed_web_mutations == 0
    assert verifier.post_mutation_readback_verified is True
    assert verifier.pending_evidence_issues() == []


@pytest.mark.asyncio
async def test_verifier_detects_bash_failed_write_and_clears_on_combined_2xx_write_readback(tmp_path: Path) -> None:
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Cập nhật dữ liệu",
        contract=TaskContract(),
        enable_critic=False,
    )
    verifier.note_tool_execution(
        "bash",
        {"command": "curl -s -X PUT http://shop.local:8080/api/v1/products/SP01 -d '{}'"},
        "status=405 Method Not Allowed",
        is_error=False,
    )
    assert verifier._failed_web_mutations == 1
    assert verifier.post_mutation_readback_verified is False

    # Combined 2xx POST + GET in one python_exec call clears it cleanly
    post_and_get = """
import urllib.request
req = urllib.request.Request("http://shop.local:8080/api/v1/products/SP01/price", data=b'{"price": 120}', method="POST")
urllib.request.urlopen(req)
print('POST SP01 -> 200 {"ok": true}')
urllib.request.urlopen("http://shop.local:8080/api/v1/products/SP01")
print("GET SP01 -> 200 price=120")
"""
    verifier.note_tool_execution(
        "python_exec",
        {"code": post_and_get},
        'POST SP01 -> 200 {"ok": true}\nGET SP01 -> 200 price=120',
        is_error=False,
    )
    assert verifier._failed_web_mutations == 0
    assert verifier.mutation_count == 1
    assert verifier.post_mutation_readback_verified is True
    assert verifier.pending_evidence_issues() == []


@pytest.mark.asyncio
async def test_verifier_does_not_falsely_block_already_correct_zero_mutation_task(tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "answer.json").write_text('{"updated": 0, "status": "already_correct"}', encoding="utf-8")

    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Kiểm tra bảng giá trên web, chỉ cập nhật sản phẩm sai và ghi /app/output/answer.json",
        contract=TaskContract(deliverables=["output/answer.json"]),
        enable_critic=False,
    )
    verifier.note_tool_execution(
        "biz_http",
        {"url": "http://shop.local:8080/api/v1/products", "method": "GET"},
        "HTTP 200 | GET http://shop.local:8080/api/v1/products\nAll prices already match.",
        is_error=False,
    )

    assert verifier.mutation_count == 0
    assert verifier._failed_web_mutations == 0
    assert verifier.post_mutation_readback_verified is True
    assert verifier.pending_evidence_issues() == []

    outcome = await verifier.verify_before_finish(deadline_monotonic=time.monotonic() + 120)
    assert outcome.stage == "bypassed"
    assert outcome.verification_status == "stage_a_only_unverified"


@pytest.mark.asyncio
async def test_critic_json_protocol_error_uses_dedicated_status_label(tmp_path: Path) -> None:
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    (out_dir / "answer.json").write_text('{"ok": true}', encoding="utf-8")

    class _BrokenCriticRouter:
        async def run_critic(self, **kwargs: Any) -> CriticVerdict:
            return CriticVerdict(
                passed=False,
                verdict="UNCERTAIN",
                defects=["Phản hồi Critic không hợp lệ: Expecting value: line 1 column 1"],
            )

    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Ghi /app/output/answer.json",
        contract=TaskContract(deliverables=["output/answer.json"]),
        router=_BrokenCriticRouter(),  # type: ignore[arg-type]
        enable_critic=True,
    )
    verifier.note_tool_execution("write_file", {"path": "/app/output/answer.json"}, "Đã ghi", is_error=False)

    outcome = await verifier.verify_before_finish(deadline_monotonic=time.monotonic() + 120)
    assert outcome.passed is False
    assert outcome.should_retry is False
    assert outcome.stage == "stage_b"
    assert outcome.verification_status == "critic_protocol_error"
    assert outcome.verification_status != "missing_evidence"
