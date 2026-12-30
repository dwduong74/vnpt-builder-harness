"""Tier-4 Desktop GUI MCP Bridge (fixes openharness MCP registration & ImageContent bugs).

Key fixes over openharness/src/harness/mcp/client.py:
1. Proper AsyncExitStack lifecycle management for stdio_client & ClientSession.
2. Extracts MCP ImageContent into Pillow-resized ImageAttachment objects instead of
   dumping giant raw base64 strings into plain text (which explodes the 64K context).
3. Exposes ``get_all_tools()`` consistently with ToolRegistry and supports filtering
   noisy/unused tools to keep the system tool schema lean.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

from vnpt_harness.tools.image_utils import encode_image_bytes
from vnpt_harness.types import ImageAttachment, ToolResult, ToolSpec

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class MCPServerSpec:
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] | None = None
    allowed_tools: set[str] | None = None  # Optional allowlist of short tool names


def extract_mcp_result(
    mcp_result: Any,
    *,
    server_name: str,
    max_image_dim: int = 1280,
    jpeg_quality: int = 80,
    max_text_chars: int = 12_000,
) -> ToolResult:
    """Convert an MCP CallToolResult into a clean multimodal ToolResult."""
    text_parts: list[str] = []
    images: list[ImageAttachment] = []
    is_error = bool(getattr(mcp_result, "isError", False))

    for idx, item in enumerate(getattr(mcp_result, "content", []) or []):
        item_type = getattr(item, "type", None)
        if item_type == "image" or (hasattr(item, "data") and hasattr(item, "mimeType")):
            raw_b64 = getattr(item, "data", "")
            try:
                raw_bytes = base64.b64decode(raw_b64)
                att = encode_image_bytes(
                    raw_bytes,
                    label=f"mcp_{server_name}_{idx}",
                    max_dim=max_image_dim,
                    jpeg_quality=jpeg_quality,
                )
                images.append(att)
                text_parts.append(f"[Attached image: {att.label} ({att.width}x{att.height})]")
            except Exception as exc:
                logger.warning("Failed to decode MCP image from '%s': %s", server_name, exc)
                text_parts.append(f"[Image decode error: {exc}]")
        elif hasattr(item, "text") and item.text is not None:
            text_parts.append(str(item.text))
        else:
            text_parts.append(str(item))

    content = "\n".join(text_parts).strip() or "(MCP tool trả về rỗng)"
    if len(content) > max_text_chars:
        half = max_text_chars // 2
        content = (
            f"{content[:half]}\n[... cắt bớt {len(content) - max_text_chars} ký tự MCP output ...]\n{content[-half:]}"
        )
    return ToolResult(content=content, is_error=is_error, images=images)


class MCPBridgeClient:
    """Connects to a single stdio MCP server (e.g. `computer-use-linux mcp`)."""

    def __init__(
        self,
        name: str,
        spec: MCPServerSpec,
        *,
        max_image_dim: int = 1280,
        jpeg_quality: int = 80,
    ) -> None:
        self.name = name
        self._spec = spec
        self._max_image_dim = max_image_dim
        self._jpeg_quality = jpeg_quality
        self._stack = AsyncExitStack()
        self._session: Any = None
        self._tools: list[ToolSpec] = []

    async def connect(self) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(
            command=self._spec.command,
            args=self._spec.args,
            env=self._spec.env,
        )
        read_stream, write_stream = await self._stack.enter_async_context(stdio_client(params))
        self._session = await self._stack.enter_async_context(ClientSession(read_stream, write_stream))
        await self._session.initialize()
        await self._discover_tools()
        logger.info("Connected MCP server '%s' (%d tools)", self.name, len(self._tools))

    async def _discover_tools(self) -> None:
        resp = await self._session.list_tools()
        specs: list[ToolSpec] = []
        for t in resp.tools:
            if self._spec.allowed_tools is not None and t.name not in self._spec.allowed_tools:
                continue
            schema = t.inputSchema if isinstance(t.inputSchema, dict) else {"type": "object", "properties": {}}
            specs.append(
                ToolSpec(
                    name=f"mcp__{self.name}__{t.name}",
                    description=t.description or f"MCP tool {t.name} from {self.name}",
                    parameters=schema,
                )
            )
        self._tools = specs

    @property
    def tools(self) -> list[ToolSpec]:
        return list(self._tools)

    async def call_tool(
        self,
        short_name: str,
        args: dict[str, Any],
        *,
        timeout_seconds: float = 45.0,
    ) -> ToolResult:
        if self._session is None:
            return ToolResult(content=f"MCP server '{self.name}' chưa kết nối.", is_error=True)
        try:
            raw = await asyncio.wait_for(
                self._session.call_tool(short_name, args),
                timeout=timeout_seconds,
            )
            return extract_mcp_result(
                raw,
                server_name=self.name,
                max_image_dim=self._max_image_dim,
                jpeg_quality=self._jpeg_quality,
            )
        except TimeoutError:
            return ToolResult(
                content=f"MCP tool `{short_name}` quá thời gian ({timeout_seconds:.0f}s).",
                is_error=True,
            )
        except Exception as exc:
            return ToolResult(
                content=f"Lỗi MCP tool `{short_name}`: {type(exc).__name__}: {exc}",
                is_error=True,
            )

    async def disconnect(self) -> None:
        try:
            await self._stack.aclose()
        except Exception:
            pass
        self._session = None


class MCPBridgeManager:
    """Manages one or more stdio MCP servers."""

    def __init__(self, *, max_image_dim: int = 1280, jpeg_quality: int = 80) -> None:
        self._clients: dict[str, MCPBridgeClient] = {}
        self._max_image_dim = max_image_dim
        self._jpeg_quality = jpeg_quality

    async def add_server(self, name: str, spec: MCPServerSpec) -> None:
        client = MCPBridgeClient(
            name,
            spec,
            max_image_dim=self._max_image_dim,
            jpeg_quality=self._jpeg_quality,
        )
        await client.connect()
        self._clients[name] = client

    def get_all_tools(self) -> list[ToolSpec]:
        tools: list[ToolSpec] = []
        for c in self._clients.values():
            tools.extend(c.tools)
        return tools

    async def call_tool(
        self,
        full_name: str,
        args: dict[str, Any],
        *,
        timeout_seconds: float = 45.0,
    ) -> ToolResult:
        parts = full_name.split("__", 2)
        if len(parts) != 3 or parts[0] != "mcp":
            return ToolResult(content=f"Tên MCP tool không hợp lệ: `{full_name}`", is_error=True)
        _, server_name, short_name = parts
        client = self._clients.get(server_name)
        if client is None:
            return ToolResult(content=f"Không tìm thấy MCP server `{server_name}`.", is_error=True)
        return await client.call_tool(short_name, args, timeout_seconds=timeout_seconds)

    async def disconnect_all(self) -> None:
        for client in self._clients.values():
            await client.disconnect()
        self._clients.clear()


# Recommended compact allowlist when connecting `computer-use-linux mcp` to save tool-schema tokens
COMPUTER_USE_LINUX_ESSENTIAL_TOOLS = {
    "doctor",
    "get_app_state",
    "get_tree_page",
    "screenshot",
    "list_windows",
    "activate_window",
    "click",
    "drag",
    "scroll",
    "press_key",
    "type_text",
    "perform_action",
    "set_value",
    "run_batch",
}
