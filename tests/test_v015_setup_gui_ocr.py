"""Tests for v0.15.0 Part 2: setup() static pre-staging, BTC-compliant GUI helpers, and OCR confidence routing."""

from __future__ import annotations

import base64
import importlib
import io
import json
import re
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from vnpt_harness.tools.cpu_ocr import (
    classify_ocr_confidence,
    default_tessdata_dir,
    recognize_image,
    recognize_rapidocr,
    recognize_tesseract,
)
from vnpt_harness.tools.offline_documents import _REMOTE as _OFFLINE_WORKER_REMOTE
from vnpt_harness.tools.offline_documents import OfflineDocuments, Worker
from vnpt_harness.tools.remote_tools import (
    _GUI_SHELL_NET_RE,
    RemoteBashTool,
    RemotePythonTool,
    RemoteUnifiedGuiTool,
)


def _load_harbor_agent_module(monkeypatch: pytest.MonkeyPatch):
    """Import vnpt_harness.harbor_agent cleanly even when optional `harbor` isn't installed in dev venv."""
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


def _make_text_png(text: str) -> bytes:
    img = Image.new("RGB", (620, 140), "white")
    draw = ImageDraw.Draw(img)
    draw.text((24, 40), text, fill="black", font_size=36)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_gui_png(color: str = "white") -> bytes:
    img = Image.new("RGB", (1280, 800), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _extract_b64_python(command: str) -> str:
    match = re.search(r"b64decode\('([^']+)'\)", command)
    assert match is not None, f"Expected base64 python runner in command: {command[:200]}"
    return base64.b64decode(match.group(1)).decode("utf-8")


# ---------------------------------------------------------------------------
# 1. OCR Confidence Routing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("conf", "text", "engine", "expected"),
    [
        # Tesseract 5 LSTM calibrated defaults: flash=80.0, trust=90.0
        (0, "MA-001", "tesseract", "ESCALATE_PRO"),
        (79.9, "MA-001", "tesseract", "ESCALATE_PRO"),
        (None, "MA-001", "tesseract", "ESCALATE_PRO"),
        (float("nan"), "MA-001", "tesseract", "ESCALATE_PRO"),
        (True, "MA-001", "tesseract", "ESCALATE_PRO"),
        (95, "", "tesseract", "ESCALATE_PRO"),
        (95, "   \n\t ", "tesseract", "ESCALATE_PRO"),
        (80, "MA-001", "tesseract", "VERIFY_FLASH"),
        (80.0, "MA-001", "tesseract", "VERIFY_FLASH"),
        (89.9, "MA-001", "tesseract", "VERIFY_FLASH"),
        (90, "MA-001", "tesseract", "CPU_TRUSTED"),
        (90.0, "MA-001", "tesseract", "CPU_TRUSTED"),
        (95, "MA-001", "tesseract", "CPU_TRUSTED"),
        # RapidOCR PP-OCR calibrated defaults: flash=88.0, trust=93.0
        (87.9, "MA-001", "rapidocr", "ESCALATE_PRO"),
        (88.0, "MA-001", "rapidocr", "VERIFY_FLASH"),
        (91.3, "MA-001", "rapidocr", "VERIFY_FLASH"),
        (92.9, "MA-001", "rapidocr", "VERIFY_FLASH"),
        (93.0, "MA-001", "rapidocr", "CPU_TRUSTED"),
        (96.5, "MA-001", "rapidocr", "CPU_TRUSTED"),
    ],
)
def test_classify_ocr_confidence_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    conf: float | int | None,
    text: str,
    engine: str,
    expected: str,
) -> None:
    for var in (
        "VNPT_OCR_TRUST_CONF",
        "VNPT_OCR_FLASH_CONF",
        "VNPT_OCR_RAPID_TRUST_CONF",
        "VNPT_OCR_RAPID_FLASH_CONF",
    ):
        monkeypatch.delenv(var, raising=False)
    assert classify_ocr_confidence(conf, text, engine=engine) == expected


def test_classify_ocr_confidence_env_override_and_engine_awareness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "VNPT_OCR_TRUST_CONF",
        "VNPT_OCR_FLASH_CONF",
        "VNPT_OCR_RAPID_TRUST_CONF",
        "VNPT_OCR_RAPID_FLASH_CONF",
    ):
        monkeypatch.delenv(var, raising=False)

    # Engine-aware scale difference on identical raw score:
    # 91.0 is CPU_TRUSTED for Tesseract (>=90), but VERIFY_FLASH for RapidOCR (<93)
    assert classify_ocr_confidence(91.0, "MA-001", engine="tesseract") == "CPU_TRUSTED"
    assert classify_ocr_confidence(91.0, "MA-001", engine="rapidocr") == "VERIFY_FLASH"
    # 86.0 is VERIFY_FLASH for Tesseract (>=80), but ESCALATE_PRO for RapidOCR (<88)
    assert classify_ocr_confidence(86.0, "MA-001", engine="tesseract") == "VERIFY_FLASH"
    assert classify_ocr_confidence(86.0, "MA-001", engine="rapidocr") == "ESCALATE_PRO"

    # Global env overrides apply to both engines unless rapid-specific env is set
    monkeypatch.setenv("VNPT_OCR_TRUST_CONF", "85")
    monkeypatch.setenv("VNPT_OCR_FLASH_CONF", "70")
    assert classify_ocr_confidence(85.0, "MA-001", engine="tesseract") == "CPU_TRUSTED"
    assert classify_ocr_confidence(70.0, "MA-001", engine="tesseract") == "VERIFY_FLASH"
    assert classify_ocr_confidence(69.9, "MA-001", engine="tesseract") == "ESCALATE_PRO"
    assert classify_ocr_confidence(85.0, "MA-001", engine="rapidocr") == "CPU_TRUSTED"

    # RapidOCR-specific env overrides take precedence over global env for RapidOCR only
    monkeypatch.setenv("VNPT_OCR_RAPID_TRUST_CONF", "94.5")
    monkeypatch.setenv("VNPT_OCR_RAPID_FLASH_CONF", "89.0")
    assert classify_ocr_confidence(94.0, "MA-001", engine="rapidocr") == "VERIFY_FLASH"
    assert classify_ocr_confidence(94.5, "MA-001", engine="rapidocr") == "CPU_TRUSTED"
    assert classify_ocr_confidence(88.9, "MA-001", engine="rapidocr") == "ESCALATE_PRO"
    assert classify_ocr_confidence(85.0, "MA-001", engine="tesseract") == "CPU_TRUSTED"

    # Explicit keyword args override all env vars
    assert (
        classify_ocr_confidence(
            82.0, "MA-001", engine="rapidocr", trust_threshold=80.0, flash_threshold=60.0
        )
        == "CPU_TRUSTED"
    )
    assert (
        classify_ocr_confidence(
            75.0, "MA-001", engine="tesseract", trust_threshold=80.0, flash_threshold=76.0
        )
        == "ESCALATE_PRO"
    )

    # Malformed env vars safely fall back to calibrated defaults
    monkeypatch.setenv("VNPT_OCR_TRUST_CONF", "not-a-number")
    monkeypatch.setenv("VNPT_OCR_FLASH_CONF", "nan")
    monkeypatch.delenv("VNPT_OCR_RAPID_TRUST_CONF", raising=False)
    monkeypatch.delenv("VNPT_OCR_RAPID_FLASH_CONF", raising=False)
    assert classify_ocr_confidence(89.5, "MA-001", engine="tesseract") == "VERIFY_FLASH"
    assert classify_ocr_confidence(90.0, "MA-001", engine="tesseract") == "CPU_TRUSTED"


def test_real_ocr_engines_return_confidence_tier() -> None:
    tdir = default_tessdata_dir()
    assert tdir is not None
    raw = _make_text_png("HOA DON SO 987654 - VNPT")

    t_res = recognize_tesseract(raw, layout="auto", tessdata_dir=tdir)
    assert t_res["confidence_tier"] == classify_ocr_confidence(
        t_res["confidence"], t_res["text"], engine="tesseract"
    )
    assert t_res["confidence_tier"] in ("CPU_TRUSTED", "VERIFY_FLASH", "ESCALATE_PRO")

    r_res = recognize_rapidocr(raw)
    assert r_res["confidence_tier"] == classify_ocr_confidence(
        r_res["confidence"], r_res["text"], engine="rapidocr"
    )
    assert r_res["confidence_tier"] in ("CPU_TRUSTED", "VERIFY_FLASH", "ESCALATE_PRO")

    b_res = recognize_image(raw, engine="both", tessdata_dir=tdir)
    assert "confidence_tier" in b_res
    assert b_res["confidence_tier"] in ("CPU_TRUSTED", "VERIFY_FLASH", "ESCALATE_PRO")
    assert "rapidocr_text" in b_res and "rapidocr_confidence" in b_res


@pytest.mark.asyncio
async def test_doc_ocr_surfaces_confidence_tier_and_routing_summary() -> None:
    tdir = default_tessdata_dir()
    assert tdir is not None
    raw_clear = _make_text_png("MA CHUNG TU: HD-2026-001")
    raw_blank = _make_gui_png("white")

    class FakeWorker:
        async def run(self, req, timeout):
            pg = int(req.get("page", 1))
            img = raw_clear if pg == 1 else raw_blank
            return {"path": req["path"], "page": pg, "jpeg": base64.b64encode(img).decode("ascii")}

    tool = OfflineDocuments(FakeWorker(), "doc_ocr", ocr_dir=tdir)

    single = await tool.execute({"path": "/app/files/p.pdf", "page": 1, "engine": "tesseract"})
    assert not single.is_error
    s_body = json.loads(single.content.split("\n", 1)[1])
    assert s_body["confidence_tier"] in ("CPU_TRUSTED", "VERIFY_FLASH", "ESCALATE_PRO")
    assert s_body["confidence_tier"] in s_body["note"]

    multi = await tool.execute({"path": "/app/files/p.pdf", "pages": [1, 2], "engine": "tesseract"})
    assert not multi.is_error
    m_body = json.loads(multi.content.split("\n", 1)[1])
    assert "routing_summary" in m_body
    summary = m_body["routing_summary"]
    assert sum(summary.values()) == 2
    assert m_body["pages"][1]["confidence_tier"] == "ESCALATE_PRO"
    assert summary["ESCALATE_PRO"] >= 1


# ---------------------------------------------------------------------------
# 2. Harbor setup() Static Helper Pre-Staging & Worker Preload Fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_harbor_setup_uploads_static_helpers_only_with_zero_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    uploaded: list[tuple[str, str]] = []
    exec_calls: list[str] = []

    class MockEnv:
        async def upload_file(self, *, source_path, target_path):
            assert Path(source_path).is_file()
            uploaded.append((Path(source_path).name, target_path))

        async def exec(self, *, command, timeout_sec):
            exec_calls.append(command)
            raise AssertionError("setup() MUST NOT call environment.exec() or inspect /app/files!")

    agent = ha.VNPTBuilderHarborAgent()
    await agent.setup(MockEnv())

    assert exec_calls == []
    assert uploaded == [
        ("xlsx_stdlib.py", "/tmp/vh_xlsx.py"),
        ("offline_worker.py", _OFFLINE_WORKER_REMOTE),
        ("period_ledger.py", "/tmp/vh_period_ledger.py"),
        ("batch_http.py", "/tmp/vh_batch_http.py"),
        ("verifier_probe.py", "/tmp/vh_verifier_probe.py"),
    ]
    assert agent._setup_uploaded == {
        "/tmp/vh_xlsx.py",
        _OFFLINE_WORKER_REMOTE,
        "/tmp/vh_period_ledger.py",
        "/tmp/vh_batch_http.py",
        "/tmp/vh_verifier_probe.py",
    }


@pytest.mark.asyncio
async def test_harbor_setup_handles_upload_failures_gracefully(monkeypatch: pytest.MonkeyPatch) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    attempts: list[str] = []

    class PartialFailEnv:
        async def upload_file(self, *, source_path, target_path):
            attempts.append(target_path)
            if target_path == _OFFLINE_WORKER_REMOTE:
                raise RuntimeError("transient docker cp failure")

        async def exec(self, *, command, timeout_sec):
            raise AssertionError("setup() must not exec")

    agent = ha.VNPTBuilderHarborAgent()
    await agent.setup(PartialFailEnv())

    assert len(attempts) == 5
    assert "/tmp/vh_xlsx.py" in agent._setup_uploaded
    assert "/tmp/vh_period_ledger.py" in agent._setup_uploaded
    assert "/tmp/vh_batch_http.py" in agent._setup_uploaded
    assert "/tmp/vh_verifier_probe.py" in agent._setup_uploaded
    assert _OFFLINE_WORKER_REMOTE not in agent._setup_uploaded


@pytest.mark.asyncio
async def test_probe_and_worker_skip_redundant_upload_with_safe_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    uploads: list[str] = []
    probe_has_xlsx = True

    class ProbeEnv:
        async def upload_file(self, *, source_path, target_path):
            uploads.append(target_path)

        async def exec(self, *, command, timeout_sec):
            return SimpleNamespace(
                return_code=0,
                stdout=json.dumps(
                    {
                        "files": ["files/a.txt"],
                        "has_output": True,
                        "has_session": False,
                        "biz_hosts": [],
                        "web_routes": [],
                        "gui_mode": None,
                        "gui_display": ":99",
                        "has_xlsx": False,
                        "img_count": 0,
                        "has_vh_xlsx": probe_has_xlsx,
                        "tools": ["python3"],
                        "py_pkgs": [],
                    }
                ),
                stderr="",
            )

    _, meta = await ha._probe_remote_container(ProbeEnv(), skip_xlsx_upload=True)
    assert meta.probe_ok and meta.has_vh_xlsx and uploads == []

    # If /tmp/vh_xlsx.py was unexpectedly absent, probe falls back to uploading it
    probe_has_xlsx = False
    _, meta2 = await ha._probe_remote_container(ProbeEnv(), skip_xlsx_upload=True)
    assert meta2.probe_ok and meta2.has_vh_xlsx and uploads == ["/tmp/vh_xlsx.py"]

    # Worker(preloaded=True) skips upload when remote script succeeds
    worker_uploads: list[str] = []

    class PreloadedOkEnv:
        async def upload_file(self, *, source_path, target_path):
            worker_uploads.append(target_path)

        async def exec(self, *, command, timeout_sec):
            assert _OFFLINE_WORKER_REMOTE in command
            return SimpleNamespace(return_code=0, stdout=json.dumps({"documents": []}))

    w_ok = Worker(PreloadedOkEnv(), preloaded=True)
    out = await w_ok.run({"mode": "doc_index", "paths": ["/app/files"]}, timeout=10)
    assert out == {"documents": []} and worker_uploads == []

    # Worker(preloaded=True) falls back to upload + retry if first exec returns non-zero
    fallback_uploads: list[str] = []
    exec_count = 0

    class PreloadedMissingEnv:
        async def upload_file(self, *, source_path, target_path):
            fallback_uploads.append(target_path)

        async def exec(self, *, command, timeout_sec):
            nonlocal exec_count
            exec_count += 1
            if exec_count == 1:
                return SimpleNamespace(return_code=2, stdout="")
            return SimpleNamespace(return_code=0, stdout=json.dumps({"documents": [{"path": "/app/files/a.txt"}]}))

    w_fb = Worker(PreloadedMissingEnv(), preloaded=True)
    out_fb = await w_fb.run({"mode": "doc_index", "paths": ["/app/files"]}, timeout=10)
    assert exec_count == 2
    assert fallback_uploads == [_OFFLINE_WORKER_REMOTE]
    assert out_fb["documents"][0]["path"] == "/app/files/a.txt"


# ---------------------------------------------------------------------------
# 3. BTC-Compliant GUI Status (/v1/status), X11 Maximize Window & Net Firewall
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_http_gui_status_and_first_screenshot_probe() -> None:
    captured_scripts: list[str] = []
    shot_b64 = base64.b64encode(_make_gui_png("white")).decode("ascii")

    class FakeHttpEnv:
        async def exec(self, *, command, timeout_sec):
            script = _extract_b64_python(command)
            compile(script, "http_gui_script", "exec")
            captured_scripts.append(script)
            if "capture_screenshot = False" in script:
                return SimpleNamespace(
                    return_code=0,
                    stdout=json.dumps({"results": [{"type": "status", "status": 200}], "status_info": {"http_status": 200, "body": {"ready": True}}}),
                    stderr="",
                )
            return SimpleNamespace(
                return_code=0,
                stdout=json.dumps(
                    {
                        "results": [],
                        "status_info": {"http_status": 200, "body": {"ready": True}},
                        "image_b64": shot_b64,
                    }
                ),
                stderr="",
            )

    gui = RemoteUnifiedGuiTool(FakeHttpEnv(), mode="http_8000")
    status_res = await gui.execute({"action": "status"})
    assert not status_res.is_error
    assert status_res.metadata["gui_view"] == "status"
    assert status_res.metadata["gui_status"]["body"]["ready"] is True
    assert "req('GET', '/v1/status')" in captured_scripts[0]
    assert "/app/.gui_token" in captured_scripts[0]
    assert "Bearer" in captured_scripts[0]

    # Maximize window is X11-only; http_8000 rejects it cleanly without calling container
    bad_max = await gui.execute({"action": "maximize_window"})
    assert bad_max.is_error and "x11_99" in bad_max.content

    # Fresh http_8000 instance checks /v1/status on its first screenshot, then stops repeating it
    gui2 = RemoteUnifiedGuiTool(FakeHttpEnv(), mode="http_8000")
    s1 = await gui2.execute({"action": "screenshot"})
    assert not s1.is_error
    assert "check_status_first = True" in captured_scripts[-1]
    assert s1.metadata["gui_status"]["body"]["ready"] is True
    s2 = await gui2.execute({"action": "screenshot", "observation": "full"})
    assert not s2.is_error
    assert "check_status_first = False" in captured_scripts[-1]


@pytest.mark.asyncio
async def test_x11_gui_maximize_window_and_window_metadata() -> None:
    captured_scripts: list[str] = []
    shot_b64 = base64.b64encode(_make_gui_png("white")).decode("ascii")

    class FakeX11Env:
        async def exec(self, *, command, timeout_sec):
            script = _extract_b64_python(command)
            compile(script, "x11_gui_script", "exec")
            captured_scripts.append(script)
            win_info = {
                "window_id": "123456",
                "window_title": "ERP Phieu Chi",
                "window_geometry": "Position: 0,0 (screen: 0) | Geometry: 1280x800",
            }
            if "capture_screenshot = False" in script:
                return SimpleNamespace(
                    return_code=0,
                    stdout=json.dumps({"results": [{"type": "status", "status": 200}], "window_info": win_info}),
                    stderr="",
                )
            return SimpleNamespace(
                return_code=0,
                stdout=json.dumps({"results": [{"type": "maximize_window", "status": 200}], "image_b64": shot_b64, "window_info": win_info}),
                stderr="",
            )

    gui = RemoteUnifiedGuiTool(FakeX11Env(), mode="x11_99", display=":99")

    max_res = await gui.execute({"action": "maximize_window"})
    assert not max_res.is_error
    assert len(max_res.images) == 1
    assert "ERP Phieu Chi" in max_res.content
    assert max_res.metadata["window_info"]["window_id"] == "123456"
    script = captured_scripts[0]
    assert "xdotool" in script
    assert "getactivewindow" in script
    assert "windowmove" in script and "windowsize" in script
    assert "getwindowname" in script and "getwindowgeometry" in script
    assert "alt+F10" in script

    stat_res = await gui.execute({"action": "status"})
    assert not stat_res.is_error
    assert stat_res.metadata["gui_view"] == "status"
    assert stat_res.metadata["window_info"]["window_title"] == "ERP Phieu Chi"


@pytest.mark.asyncio
async def test_gui_shell_network_firewall_remains_intact() -> None:
    for blocked in (
        "curl http://gui.local:8000/v1/status",
        "wget http://172.18.0.2:8080/",
        "import urllib.request; urllib.request.urlopen('http://erp.local:8080')",
        "import requests; requests.get('http://shop.local:8080')",
    ):
        assert _GUI_SHELL_NET_RE.search(blocked) is not None

    class NeverExecEnv:
        async def exec(self, *, command, timeout_sec):
            raise AssertionError("Network probing must be blocked before exec!")

    bash = RemoteBashTool(NeverExecEnv(), gui_mode=True)
    py = RemotePythonTool(NeverExecEnv(), gui_mode=True)

    b_res = await bash.execute({"command": "curl http://gui.local:8000/v1/status"})
    assert b_res.is_error and "BỊ CHẶN" in b_res.content

    p_res = await py.execute({"code": "import urllib.request; urllib.request.urlopen('http://erp.local:8080')"})
    assert p_res.is_error and "BỊ CHẶN" in p_res.content
