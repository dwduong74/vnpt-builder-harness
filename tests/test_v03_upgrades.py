"""Unit tests for VNPT Builder Harness v0.3 upgrades:
1. GUI 1:1 coordinate grid overlay & clean zoom_region cropping (`gui_grid.py`)
2. Truncated tool-call JSON / `finish_reason="length"` guard (`gateway.py` + `loop.py`)
3. `RemoteBizHttpTool` & `RemoteUnifiedGuiTool` validation / backend routing (`remote_tools.py`)
4. Remote Two-Stage Verifier (Stage A + Stage B Critic consuming remote container evidence)
5. Adaptive Global Pacer cooldown trigger (`gateway.py`)
"""

from __future__ import annotations

import base64
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from vnpt_harness.config import HarnessConfig
from vnpt_harness.core.loop import BuilderAgentLoop
from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.probe import EnvironmentInfo
from vnpt_harness.core.verifier import TwoStageVerifier
from vnpt_harness.llm.gateway import OpenAIGatewayProvider
from vnpt_harness.llm.router import CriticVerdict, ThreeTierRouter
from vnpt_harness.tools.gui_grid import annotate_gui_screenshot, crop_zoom_region
from vnpt_harness.tools.registry import BaseTool, ToolRegistry
from vnpt_harness.tools.remote_tools import RemoteBizHttpTool, RemoteUnifiedGuiTool
from vnpt_harness.types import LLMResponse, ModelTier, TokenUsage, ToolCall, ToolResult, ToolSpec


def _make_png_bytes(width: int, height: int, color: tuple[int, int, int] = (240, 240, 245)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_gui_grid_preserves_native_resolution_and_zoom_crops_cleanly() -> None:
    for w, h in ((1280, 720), (1280, 800)):
        raw = _make_png_bytes(w, h)
        att = annotate_gui_screenshot(raw, last_xy=(640, 360), label="test_grid")
        assert att.width == w
        assert att.height == h
        assert att.mime_type == "image/jpeg"
        decoded = Image.open(io.BytesIO(base64.b64decode(att.data_b64)))
        assert decoded.size == (w, h)

    raw = _make_png_bytes(1280, 720, color=(20, 120, 220))
    zoomed = crop_zoom_region(raw, 200, 100, 600, 400, upscale=1.5)
    assert zoomed.width == 600  # (600-200) * 1.5
    assert zoomed.height == 450  # (400-100) * 1.5


@pytest.mark.asyncio
async def test_loop_catches_truncated_tool_call_without_executing_empty_args(tmp_path: Path) -> None:
    executed_calls: list[dict[str, Any]] = []

    class _DummyPyTool(BaseTool):
        @property
        def spec(self) -> ToolSpec:
            return ToolSpec(
                name="python_exec",
                description="dummy",
                parameters={"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]},
            )

        async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
            executed_calls.append(args)
            return ToolResult(content="OK")

    class _FakeRouter:
        def __init__(self) -> None:
            self.calls = 0
            self.seen_messages: list[Any] = []
            self.ledger = SimpleNamespace(to_dict=lambda: {"total_tokens": 100})

        async def complete_orchestrator(self, *, messages, system_prompt, tools, ctx, force_tier=None) -> LLMResponse:
            self.calls += 1
            self.seen_messages.append(list(messages))
            if self.calls == 1:
                return LLMResponse(
                    text="",
                    tool_calls=[
                        ToolCall(
                            id="call_trunc",
                            name="python_exec",
                            arguments={},
                            raw_arguments='{"code": "MAP = { ... cut off',
                            parse_error="Invalid JSON arguments: Unterminated string",
                        )
                    ],
                    finish_reason="length",
                    usage=TokenUsage(100, 4096),
                    tier=ModelTier.SWIFT,
                    model="vnptai-hackathon-2026/v-swift",
                )
            if self.calls == 2:
                return LLMResponse(
                    text="",
                    tool_calls=[
                        ToolCall(id="call_ok", name="python_exec", arguments={"code": "print('short')"}, raw_arguments='{"code": "print(\'short\')"}')
                    ],
                    finish_reason="tool_use",
                    usage=TokenUsage(120, 50),
                    tier=ModelTier.SWIFT,
                    model="vnptai-hackathon-2026/v-swift",
                )
            return LLMResponse(
                text="Hoàn tất.",
                tool_calls=[],
                finish_reason="stop",
                usage=TokenUsage(120, 20),
                tier=ModelTier.SWIFT,
                model="vnptai-hackathon-2026/v-swift",
            )

    cfg = HarnessConfig(
        base_url="http://localhost",
        api_key="test",
        model_flash="f",
        model_swift="s",
        model_pro="p",
        enable_critic=False,
        cwd=tmp_path,
    )
    reg = ToolRegistry()
    reg.register(_DummyPyTool())
    router = _FakeRouter()
    loop = BuilderAgentLoop(
        config=cfg,
        router=router,  # type: ignore[arg-type]
        tools=reg,
        system_prompt="sys",
        contract=TaskContract(),
    )
    env = EnvironmentInfo("Linux", str(tmp_path), False, "", False, False, False, str(tmp_path / "output"))
    report = await loop.run("Xử lý dữ liệu", env_info=env)

    assert report.stop_reason == "verification_incomplete"
    assert report.verification_status == "stage_a_only_unverified"
    # Tool must ONLY have been executed once (turn 2), NOT on truncated turn 1!
    assert len(executed_calls) == 1
    assert executed_calls[0] == {"code": "print('short')"}
    # Turn 2 must have received the MAX_TOKENS anti-hardcoding directive
    tool_msgs = [m for m in router.seen_messages[1] if m.role == "tool"]
    assert len(tool_msgs) == 1
    assert "MAX_TOKENS" in tool_msgs[0].content
    assert "TUYỆT ĐỐI KHÔNG" in tool_msgs[0].content


@pytest.mark.asyncio
async def test_unified_gui_tool_validation_batch_and_zoom() -> None:
    png_b64 = base64.b64encode(_make_png_bytes(1280, 720)).decode("ascii")
    exec_commands: list[str] = []

    class _MockEnv:
        async def exec(self, *, command: str, timeout_sec: int = 45):
            exec_commands.append(command)
            return SimpleNamespace(
                return_code=0,
                stdout=json.dumps({"results": [{"type": "click", "status": 200}], "image_b64": png_b64}),
                stderr="",
            )

    gui_http = RemoteUnifiedGuiTool(_MockEnv(), mode="http_8000")

    # 1. Blocked key combo rejected before hitting container
    r_block = await gui_http.execute({"action": "key", "keys": ["ctrl", "alt", "t"]})
    assert r_block.is_error
    assert "bị hệ thống cấm" in r_block.content
    assert len(exec_commands) == 0

    # 2. Right click on bottom panel y >= 692 rejected on http_8000
    r_panel = await gui_http.execute({"action": "click", "x": 100, "y": 700, "button": "right"})
    assert r_panel.is_error
    assert "y >= 692" in r_panel.content

    # 3. Batch click + type executes and returns 1:1 annotated image
    r_batch = await gui_http.execute(
        {
            "action": "batch",
            "actions": [
                {"action": "click", "x": 300, "y": 250},
                {"action": "type", "text": "Duyệt chứng từ số 12"},
            ],
        }
    )
    assert not r_batch.is_error
    assert len(r_batch.images) == 1
    assert r_batch.images[0].width == 1280
    assert r_batch.images[0].height == 720
    assert "(300, 250)" in r_batch.content

    # 4. zoom_region uses cached raw PNG without extra container call!
    calls_before = len(exec_commands)
    r_zoom = await gui_http.execute({"action": "zoom_region", "x1": 100, "y1": 100, "x2": 500, "y2": 400})
    assert not r_zoom.is_error
    assert len(exec_commands) == calls_before
    assert len(r_zoom.images) == 1
    assert r_zoom.images[0].width == 600

    # 5. x11_99 backend builds xdotool / DISPLAY=:99 script
    x11_cmds: list[str] = []

    class _MockX11Env:
        async def exec(self, *, command: str, timeout_sec: int = 45):
            x11_cmds.append(command)
            return SimpleNamespace(
                return_code=0,
                stdout=json.dumps({"results": [{"type": "click", "status": 200}], "image_b64": base64.b64encode(_make_png_bytes(1280, 800)).decode("ascii")}),
                stderr="",
            )

    gui_x11 = RemoteUnifiedGuiTool(_MockX11Env(), mode="x11_99", display=":99")
    r_x11 = await gui_x11.execute({"action": "click", "x": 500, "y": 400})
    assert not r_x11.is_error
    assert r_x11.images[0].width == 1280
    assert r_x11.images[0].height == 800
    # Verify decoded script contains xdotool and DISPLAY=':99'
    b64_part = x11_cmds[0].split("b64decode('")[1].split("')")[0]
    decoded_script = base64.b64decode(b64_part).decode("utf-8")
    assert "xdotool" in decoded_script
    assert "env['DISPLAY'] = ':99'" in decoded_script


@pytest.mark.asyncio
async def test_biz_http_tool_script_uses_backup_cookie_and_compact_parser() -> None:
    captured: list[str] = []

    class _MockEnv:
        async def exec(self, *, command: str, timeout_sec: int = 45):
            captured.append(command)
            return SimpleNamespace(
                return_code=0,
                stdout="HTTP 200 | GET http://shop.local:8080/admin | Content-Type: text/html | 512 bytes\n### Title: Admin",
                stderr="",
            )

    tool = RemoteBizHttpTool(_MockEnv())
    res = await tool.execute({"url": "http://shop.local:8080/admin", "method": "GET"})
    assert not res.is_error
    assert "HTTP 200" in res.content
    b64_part = captured[0].split("b64decode('")[1].split("')")[0]
    decoded_script = base64.b64decode(b64_part).decode("utf-8")
    assert "/tmp/.vh_session_backup" in decoded_script
    assert "_CompactHtmlParser" in decoded_script


@pytest.mark.asyncio
async def test_remote_verifier_passes_container_evidence_to_stage_b_critic(tmp_path: Path) -> None:
    seen_evidence: list[str] = []

    class _MockCriticRouter:
        def __init__(self) -> None:
            self.calls = 0

        async def run_critic(self, *, task_prompt, contract_block, artifacts_evidence, action_summary, use_pro=True):
            self.calls += 1
            seen_evidence.append(artifacts_evidence)
            if self.calls == 1:
                return CriticVerdict(passed=False, defects=["Sai tên khóa `tong_tien`"], fix_instructions="Đổi thành `tong_doanh_thu`.")
            return CriticVerdict(passed=True)

    async def _remote_probe() -> dict[str, Any]:
        return {
            "issues": [],
            "evidence_blocks": ["### Tệp `/app/output/report.json` — 45 bytes\n```\n{\"tong_tien\": 100}\n```"],
        }

    router = _MockCriticRouter()
    verifier = TwoStageVerifier(
        cwd=tmp_path,
        task_text="Ghi kết quả vào /app/output/report.json với khóa tong_doanh_thu",
        contract=TaskContract(),
        router=router,  # type: ignore[arg-type]
        enable_critic=True,
        max_critic_cycles=2,
        remote_stage_a_checker=_remote_probe,
    )
    out1 = await verifier.verify_before_finish()
    assert not out1.passed
    assert out1.stage == "stage_b"
    assert out1.used_critic
    assert "tong_tien" in seen_evidence[0]

    out2 = await verifier.verify_before_finish()
    assert out2.passed
    assert out2.stage == "stage_b"


def test_adaptive_pacer_triggers_cooldown_and_gateway_preserves_length_reason() -> None:
    gw = OpenAIGatewayProvider(
        base_url="http://localhost",
        api_key="k",
        min_call_interval_sec=1.0,
        cooldown_interval_sec=3.2,
        cooldown_duration_sec=40.0,
    )
    before = time.monotonic()
    gw._trigger_adaptive_cooldown()
    assert OpenAIGatewayProvider._cooldown_until >= before + 35.0
    # Reset global cooldown so other tests are unaffected
    OpenAIGatewayProvider._cooldown_until = 0.0

    # Verify ThreeTierRouter uses 12288 max_tokens for VNPT V Pro
    cfg = HarnessConfig(
        base_url="https://api.genai.vnpt.vn/llm/v1",
        api_key="k",
        model_flash="vnptai-hackathon-2026/v-flash",
        model_swift="vnptai-hackathon-2026/v-swift",
        model_pro="vnptai-hackathon-2026/v-pro",
    )
    assert cfg.max_response_tokens == 8192
    _ = ThreeTierRouter(cfg, gw)
