"""Unified ToolRegistry combining built-in tools and MCP server tools."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Any

from vnpt_harness.types import ToolResult, ToolSpec

logger = logging.getLogger(__name__)


class BaseTool(ABC):
    """Abstract base class for all local harness tools."""

    @property
    @abstractmethod
    def spec(self) -> ToolSpec:
        ...

    @abstractmethod
    async def execute(self, args: dict[str, Any], *, timeout_seconds: float = 45.0) -> ToolResult:
        ...

    async def close(self) -> None:
        """Optional cleanup hook called when the task finishes."""
        return


class ToolRegistry:
    """Holds all local tools + optional MCPBridgeManager behind a single interface."""

    def __init__(self) -> None:
        self._local: dict[str, BaseTool] = {}
        self._mcp_manager: Any | None = None

    def register(self, tool: BaseTool) -> None:
        self._local[tool.spec.name] = tool

    def attach_mcp_manager(self, manager: Any) -> None:
        self._mcp_manager = manager

    def list_specs(self) -> list[ToolSpec]:
        specs = [t.spec for t in self._local.values()]
        if self._mcp_manager is not None:
            specs.extend(self._mcp_manager.get_all_tools())
        return specs

    async def execute(
        self,
        name: str,
        args: dict[str, Any],
        *,
        timeout_seconds: float = 45.0,
    ) -> ToolResult:
        if name in self._local:
            try:
                if name in ("bash", "python_exec"):
                    invalidate = getattr(self._local.get("desktop_gui"), "invalidate_frame", None)
                    if invalidate:
                        invalidate()
                return await self._local[name].execute(args, timeout_seconds=timeout_seconds)
            except Exception as exc:
                logger.exception("Local tool '%s' raised an exception", name)
                return ToolResult(
                    content=f"Lỗi thực thi tool `{name}`: {type(exc).__name__}: {exc}",
                    is_error=True,
                )

        if self._mcp_manager is not None and name.startswith("mcp__"):
            return await self._mcp_manager.call_tool(name, args, timeout_seconds=timeout_seconds)

        return ToolResult(content=f"Tool không tồn tại: `{name}`", is_error=True)

    async def close_all(self) -> None:
        for tool in self._local.values():
            try:
                await tool.close()
            except Exception:
                pass
        if self._mcp_manager is not None:
            try:
                await self._mcp_manager.disconnect_all()
            except Exception:
                pass
