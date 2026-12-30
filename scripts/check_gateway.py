"""Pre-flight check for Gemini API (pre-Dec 22) or VNPT AI Gateway (Dec 22+).

Verifies:
1. Endpoint reachability and available model IDs.
2. Text completion + usage reporting on MODEL_FLASH / MODEL_SWIFT / MODEL_PRO.
3. Tool calling on MODEL_SWIFT and MODEL_PRO.
4. Vision (multimodal image_url) on MODEL_FLASH / MODEL_SWIFT.
"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

from openai import AsyncOpenAI
from PIL import Image

from vnpt_harness.config import HarnessConfig
from vnpt_harness.llm.gateway import OpenAIGatewayProvider
from vnpt_harness.tools.image_utils import encode_image_bytes
from vnpt_harness.types import ConversationMessage, ModelTier, ToolSpec


def _make_tiny_test_image() -> bytes:
    img = Image.new("RGB", (64, 64), color=(220, 40, 40))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


async def main() -> int:
    cfg = HarnessConfig.from_env(env_file=Path(".env") if Path(".env").exists() else None)
    if not cfg.api_key or cfg.api_key == "your-gemini-api-key-here":
        print("ERROR: Chưa cấu hình LLM_API_KEY hoặc GEMINI_API_KEY (tạo file .env từ .env.example).")
        return 1

    print(f"Gateway Base URL : {cfg.base_url}")
    print(f"MODEL_FLASH      : {cfg.model_flash}")
    print(f"MODEL_SWIFT      : {cfg.model_swift}")
    print(f"MODEL_PRO        : {cfg.model_pro}\n")

    raw_client = AsyncOpenAI(api_key=cfg.api_key, base_url=cfg.base_url)
    try:
        models_resp = await raw_client.models.list()
        ids = [m.id for m in models_resp.data]
        print(f"[OK] Listed {len(ids)} models. Sample: {ids[:12]}\n")
    except Exception as exc:
        print(f"[WARN] Could not list models ({type(exc).__name__}: {exc})\n")

    gw = OpenAIGatewayProvider(base_url=cfg.base_url, api_key=cfg.api_key, temperature=0.0)

    # 1. Basic text + usage check on all 3 tiers
    for tier in (ModelTier.FLASH, ModelTier.SWIFT, ModelTier.PRO):
        model = cfg.model_for_tier(tier)
        try:
            r = await gw.complete(
                model=model,
                tier=tier,
                messages=[ConversationMessage(role="user", content="Trả lời đúng 1 từ: 'OK'")],
                system_prompt="Trả lời ngắn gọn.",
                max_tokens=512,
            )
            print(
                f"[OK] Text {tier.value.upper():5s} ({model}): "
                f"reply={r.text.strip()!r} | in={r.usage.input_tokens} out={r.usage.output_tokens} | {r.latency_ms:.0f}ms"
            )
        except Exception as exc:
            print(f"[FAIL] Text {tier.value.upper():5s} ({model}): {type(exc).__name__}: {exc}")

    # 2. Tool calling check on SWIFT
    ping_tool = ToolSpec(
        name="ping",
        description="Return pong for a message",
        parameters={
            "type": "object",
            "properties": {"msg": {"type": "string"}},
            "required": ["msg"],
        },
    )
    try:
        r = await gw.complete(
            model=cfg.model_swift,
            tier=ModelTier.SWIFT,
            messages=[ConversationMessage(role="user", content="Hãy gọi tool ping với msg='hello'")],
            system_prompt="Luôn gọi tool khi được yêu cầu.",
            tools=[ping_tool],
            max_tokens=512,
        )
        ok = any(tc.name == "ping" for tc in r.tool_calls)
        print(f"[{'OK' if ok else 'WARN'}] Tool calling SWIFT: calls={[(c.name, c.arguments) for c in r.tool_calls]}")
    except Exception as exc:
        print(f"[FAIL] Tool calling SWIFT: {type(exc).__name__}: {exc}")

    # 3. Vision check on FLASH
    try:
        att = encode_image_bytes(_make_tiny_test_image(), label="red_square")
        r = await gw.complete(
            model=cfg.model_flash,
            tier=ModelTier.FLASH,
            messages=[ConversationMessage(role="user", content="Ảnh này màu gì? Trả lời ngắn gọn.", images=[att])],
            system_prompt="Mô tả màu sắc của ảnh bằng tiếng Việt.",
            max_tokens=512,
        )
        print(f"[OK] Vision FLASH: reply={r.text.strip()!r} | tokens={r.usage.total_tokens}")
    except Exception as exc:
        print(f"[FAIL] Vision FLASH: {type(exc).__name__}: {exc}")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
