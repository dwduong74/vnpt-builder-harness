"""Core data models for messages, tools, images, routing, and token usage."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class ModelTier(StrEnum):
    """Three-tier model hierarchy matching VNPT AI (V Flash / V Swift / V Pro)."""

    FLASH = "flash"  # 35B / 128K: fast reader, summarizer, compaction, simple OCR
    SWIFT = "swift"  # 120B / 64K: default balanced orchestrator with tool calling
    PRO = "pro"      # 400B / 64K: deep reasoning, hard planning, stuck escalation, complex vision


@dataclass(slots=True)
class ImageAttachment:
    """A resized image encoded as base64 ready for multimodal OpenAI-compatible APIs."""

    data_b64: str
    mime_type: str = "image/jpeg"
    label: str = "screenshot"
    width: int = 0
    height: int = 0

    @property
    def data_url(self) -> str:
        return f"data:{self.mime_type};base64,{self.data_b64}"

    @property
    def estimated_tokens(self) -> int:
        """Conservative token estimate for a resized vision tile (~85-1100 tokens)."""
        if self.width and self.height:
            tiles_x = max(1, (self.width + 511) // 512)
            tiles_y = max(1, (self.height + 511) // 512)
            return 85 + 170 * tiles_x * tiles_y
        return 765


@dataclass(slots=True)
class ToolCall:
    """A parsed tool invocation requested by the LLM."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str = ""
    parse_error: str | None = None
    extra_content: dict[str, Any] | None = None


@dataclass(slots=True)
class ToolResult:
    """Structured result returned by any local or MCP tool."""

    content: str
    is_error: bool = False
    images: list[ImageAttachment] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TokenUsage:
    """Exact token counts reported by the LLM gateway."""

    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(slots=True)
class LLMResponse:
    """Complete normalized response from a single LLM turn."""

    text: str
    tool_calls: list[ToolCall]
    finish_reason: str
    usage: TokenUsage
    tier: ModelTier
    model: str
    latency_ms: float = 0.0
    response_id: str = ""
    reasoning_content: str = ""


@dataclass(slots=True)
class ConversationMessage:
    """Internal provider-agnostic message representation supporting multimodal blocks.

    Roles:
      - ``system``: system prompt
      - ``user``: task prompt, steering, or trailing multimodal image blocks
      - ``assistant``: model text + optional ``tool_calls``
      - ``tool``: text output for a single ``tool_call_id``
    """

    role: str
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    tool_name: str | None = None
    images: list[ImageAttachment] = field(default_factory=list)
    pinned: bool = False  # Pinned messages (e.g., initial task + env probe) are never dropped


@dataclass(slots=True)
class ToolSpec:
    """JSON Schema definition for a tool exposed to the LLM."""

    name: str
    description: str
    parameters: dict[str, Any]

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }
