"""Tests for v0.14.0: Per-Model 6:5:4 TPM quota and official CPU OCR (Tesseract 5 LSTM + RapidOCR)."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from vnpt_harness.config import HarnessConfig
from vnpt_harness.llm.gateway import OpenAIGatewayProvider
from vnpt_harness.llm.quota import MinuteBudget
from vnpt_harness.llm.router import RoutingContext, ThreeTierRouter
from vnpt_harness.tools.cpu_ocr import (
    available_ocr_engines,
    default_tessdata_dir,
    recognize_image,
    recognize_rapidocr,
    recognize_tesseract,
)
from vnpt_harness.tools.document_grid import read_grid
from vnpt_harness.tools.offline_documents import OfflineDocuments, register_offline_tools
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.types import ConversationMessage, ModelTier, TokenUsage


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.asyncio
async def test_per_model_654_tpm_isolates_pro_from_swift_and_flash() -> None:
    clock = FakeClock()
    budget = MinuteBudget.for_public(spacing=0.0, clock=lambda: clock.now, sleep=clock.sleep)

    # Consume 48K on V Pro (cap 50K)
    s_pro = await budget.reserve(48_000, deadline=200.0, tier="pro")
    assert s_pro.sent == 0.0
    assert budget.wait_seconds_for(10_000, "pro") >= 60.0

    # V Swift (cap 63K) and V Flash (cap 76K) must still proceed immediately at t=0!
    assert budget.wait_seconds_for(30_000, "swift") == 0.0
    assert budget.wait_seconds_for(40_000, "flash") == 0.0
    s_swift = await budget.reserve(30_000, deadline=200.0, tier="swift")
    s_flash = await budget.reserve(40_000, deadline=200.0, tier="flash")
    assert s_swift.sent == 0.0
    assert s_flash.sent == 0.0

    # Tier-scoped defer(30, tier='pro') only throttles Pro, not Swift
    budget.defer(30.0, tier="pro")
    assert budget.wait_seconds_for(1_000, "pro") >= 30.0
    assert budget.wait_seconds_for(1_000, "swift") == 0.0


@pytest.mark.asyncio
async def test_router_shifts_routine_turn_to_swift_when_pro_tpm_throttled() -> None:
    clock = FakeClock()
    budget = MinuteBudget.for_public(spacing=0.0, clock=lambda: clock.now, sleep=clock.sleep)
    await budget.reserve(45_000, deadline=200.0, tier="pro")

    gw = OpenAIGatewayProvider(base_url="http://mock", api_key="test", client=object(), minute_budget=budget)
    cfg = HarnessConfig(
        base_url="http://mock",
        api_key="test",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
        default_orchestrator_tier="pro",
    )
    router = ThreeTierRouter(cfg, gw)

    # Routine turn shifts cleanly to V Swift instead of stalling 60s or hitting 429 on V Pro
    assert router.select_orchestrator_tier(RoutingContext(turn=4)) == ModelTier.SWIFT
    # High-stakes Turn 1 / Critic recovery / error recovery stays on V Pro
    assert router.select_orchestrator_tier(RoutingContext(turn=1)) == ModelTier.PRO
    assert router.select_orchestrator_tier(RoutingContext(turn=4, critic_failed=True)) == ModelTier.PRO
    assert router.select_orchestrator_tier(RoutingContext(turn=4, consecutive_errors=1)) == ModelTier.PRO


@pytest.mark.asyncio
async def test_gateway_clamps_conservative_estimate_against_tier_cap(monkeypatch) -> None:
    clock = FakeClock()
    budget = MinuteBudget.for_public(spacing=0.0, clock=lambda: clock.now, sleep=clock.sleep)
    gw = OpenAIGatewayProvider(base_url="http://mock", api_key="test", client=object(), minute_budget=budget)

    async def fake_non_stream(**_kw):
        return SimpleNamespace(usage=TokenUsage(38_000, 1_500), latency_ms=0.0)

    monkeypatch.setattr(gw, "_call_non_streaming", fake_non_stream)
    # Input ~42K + max_tokens 12K = 54K > 50K Pro cap; conservative estimate must clamp instead of crashing
    big_text = "x" * 126_000
    resp = await gw.complete(
        model="vnptai-hackathon-2026/v-pro",
        tier=ModelTier.PRO,
        messages=[ConversationMessage(role="user", content=big_text)],
        system_prompt="sys",
        max_tokens=12_288,
    )
    assert resp.usage.total_tokens == 39_500


def _make_text_png(text: str) -> bytes:
    img = Image.new("RGB", (600, 140), "white")
    draw = ImageDraw.Draw(img)
    draw.text((24, 40), text, fill="black", font_size=36)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_cpu_ocr_tesseract_and_rapidocr_real_inference() -> None:
    tdir = default_tessdata_dir()
    engines = available_ocr_engines(tdir)
    assert "tesseract" in engines
    assert "rapidocr" in engines

    raw = _make_text_png("MA HANG: MIN-CN2900 - 123456")
    t_res = recognize_tesseract(raw, layout="auto", tessdata_dir=tdir)
    assert "MIN-CN2900" in t_res["text"] and "123456" in t_res["text"]

    r_res = recognize_rapidocr(raw)
    assert "123456" in r_res["text"]
    assert r_res["lines"]

    b_res = recognize_image(raw, engine="both", tessdata_dir=tdir)
    assert "123456" in b_res["text"] and "123456" in b_res["rapidocr_text"]


def test_doc_table_populates_cell_ocr_text() -> None:
    tdir = default_tessdata_dir()
    assert tdir is not None
    img = Image.new("RGB", (460, 150), "white")
    draw = ImageDraw.Draw(img)
    for y in (10, 60, 110):
        draw.line((10, y, 440, y), fill="black", width=2)
    for x in (10, 180, 320, 440):
        draw.line((x, 10, x, 110), fill="black", width=2)
    draw.text((25, 22), "SKU", fill="black", font_size=22)
    draw.text((195, 22), "SL", fill="black", font_size=22)
    draw.text((335, 22), "OK", fill="black", font_size=22)
    draw.text((25, 72), "GA4-DA", fill="black", font_size=22)
    draw.text((195, 72), "25", fill="black", font_size=22)
    # Draw tick in col 3 row 2
    draw.rectangle((365, 72, 389, 96), outline="black", width=2)
    draw.line([(371, 84), (376, 90), (384, 78)], fill="black", width=2)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raster = {"path": "/app/files/t.png", "page": 1, "source_region": [0, 0, 460, 150], "source_size": [460, 150]}
    payload, _ = read_grid(buf.getvalue(), raster, {"checkbox_columns": [3]}, ocr_dir=tdir)
    assert payload["ocr_engine"] == "Tesseract 5 LSTM (vie)"
    r2 = payload["rows"][1]["cells"]
    assert "GA4" in r2[0]["text"]
    assert "25" in r2[1]["text"]
    assert r2[2]["mark"] == "tick"


@pytest.mark.asyncio
async def test_doc_ocr_tool_registers_and_supports_multi_page() -> None:
    tdir = default_tessdata_dir()
    assert tdir is not None
    raw_p1 = _make_text_png("TRANG 1 - 111222")
    raw_p2 = _make_text_png("TRANG 2 - 333444")

    class FakeWorker:
        async def run(self, req, timeout):
            assert "pages" not in req and "engine" not in req
            pg = req.get("page", 1)
            raw = raw_p1 if pg == 1 else raw_p2
            return {"path": req["path"], "page": pg, "jpeg": base64.b64encode(raw).decode("ascii")}

    tool = OfflineDocuments(FakeWorker(), "doc_ocr", ocr_dir=tdir)
    res = await tool.execute({"path": "/app/files/scan.pdf", "pages": [1, 2], "engine": "tesseract"})
    assert not res.is_error
    body = json.loads(res.content.split("\n", 1)[1])
    assert len(body["pages"]) == 2
    assert "111222" in body["pages"][0]["text"]
    assert "333444" in body["pages"][1]["text"]

    # Also verify register_offline_tools exposes doc_ocr when ocr_dir is supplied
    reg = ToolRegistry()
    register_offline_tools(reg, SimpleNamespace(), ocr_dir=tdir)
    names = {s.name for s in reg.list_specs()}
    assert "doc_ocr" in names and "doc_table" in names


def test_offline_worker_allows_chia_se_and_blocks_secrets() -> None:
    from vnpt_harness.tools import offline_worker as ow

    assert Path("/app") in ow.ROOTS
    # Any /app/<task_folder> (Public chia_se or Private folders) passes prefix check; secrets still rejected
    for forbidden in ("/app/.session", "/app/.gui_token", "/app/api-keys.json", "/etc/passwd"):
        with pytest.raises(ValueError):
            ow.safe_path(forbidden)


@pytest.mark.asyncio
async def test_quota_wait_uses_task_deadline_and_does_not_crush_http_timeout(monkeypatch) -> None:
    """Regression for b0005 s0101 premature timeout at 433s: a 40s TPM wait inside a 50s
    per-turn request_budget must NOT shrink the HTTP timeout to 7-11s or abort with
    'Quota wait exceeds remaining task time' when 160s remain on the task deadline."""
    import time

    base = time.monotonic()
    clock_now = [base]

    async def fake_sleep(sec: float) -> None:
        clock_now[0] += sec

    budget = MinuteBudget.for_public(spacing=0.0, clock=lambda: clock_now[0], sleep=fake_sleep)
    # Fill 48K on V Pro at t=base so next 20K call must wait 60.05s (> 50s request_budget!)
    await budget.reserve(48_000, deadline=base + 200.0, tier="pro")

    gw = OpenAIGatewayProvider(base_url="http://mock", api_key="test", client=object(), minute_budget=budget)
    monkeypatch.setattr("vnpt_harness.llm.gateway.time.monotonic", lambda: clock_now[0])
    captured_timeouts: list[float] = []

    async def fake_wait_for(coro, timeout):
        captured_timeouts.append(timeout)
        return await coro

    async def fake_non_stream(**_kw):
        return SimpleNamespace(usage=TokenUsage(20_000, 300), latency_ms=0.0)

    monkeypatch.setattr("vnpt_harness.llm.gateway.asyncio.wait_for", fake_wait_for)
    monkeypatch.setattr(gw, "_call_non_streaming", fake_non_stream)

    resp = await gw.complete(
        model="vnptai-hackathon-2026/v-pro",
        tier=ModelTier.PRO,
        messages=[ConversationMessage(role="user", content="x" * 60_000)],
        system_prompt="sys",
        max_tokens=4096,
        deadline_monotonic=base + 50.0,
        quota_deadline_monotonic=base + 166.0,
    )
    assert resp.usage.total_tokens == 20_300
    # After 60.05s quota sleep, HTTP timeout must still be full streaming cap (45s), NOT 5-11s!
    assert captured_timeouts and captured_timeouts[0] >= 40.0


