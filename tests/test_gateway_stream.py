"""Tests for OpenAIGatewayProvider: streaming parallel tool calls, trailing usage, multimodal."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from vnpt_harness.llm.gateway import OpenAIGatewayProvider, serialize_messages_openai
from vnpt_harness.types import (
    ConversationMessage,
    ImageAttachment,
    LLMResponse,
    ModelTier,
    TokenUsage,
    ToolCall,
    ToolSpec,
)


class _AsyncChunkStream:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks
        self._idx = 0

    def __aiter__(self) -> _AsyncChunkStream:
        return self

    async def __anext__(self) -> Any:
        if self._idx >= len(self._chunks):
            raise StopAsyncIteration
        item = self._chunks[self._idx]
        self._idx += 1
        return item


class _FakeCompletions:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks
        self.last_kwargs: dict[str, Any] = {}

    async def create(self, **kwargs: Any) -> Any:
        self.last_kwargs = kwargs
        return _AsyncChunkStream(self._chunks)


class _FakeClient:
    def __init__(self, chunks: list[Any]) -> None:
        self.completions = _FakeCompletions(chunks)
        self.chat = SimpleNamespace(completions=self.completions)


def _chunk(
    *,
    content: str | None = None,
    tool_calls: list[Any] | None = None,
    finish_reason: str | None = None,
    usage: Any = None,
) -> Any:
    if content is None and tool_calls is None and finish_reason is None:
        return SimpleNamespace(choices=[], usage=usage)
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    choice = SimpleNamespace(delta=delta, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=usage)


def _tc_delta(
    index: int,
    *,
    tc_id: str | None = None,
    name: str | None = None,
    arguments: str | None = None,
    extra_content: dict[str, Any] | None = None,
) -> Any:
    return SimpleNamespace(
        index=index,
        id=tc_id,
        function=SimpleNamespace(name=name, arguments=arguments),
        extra_content=extra_content,
    )


def test_serialize_multimodal_tool_result_emits_trailing_user_image() -> None:
    img = ImageAttachment(data_b64="AAAA", mime_type="image/jpeg", label="shot", width=640, height=480)
    msgs = [
        ConversationMessage(role="user", content="Hãy chụp màn hình"),
        ConversationMessage(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="call_1", name="view_image", arguments={"path": "a.png"})],
        ),
        ConversationMessage(
            role="tool",
            content="Đã tải ảnh",
            tool_call_id="call_1",
            tool_name="view_image",
            images=[img],
        ),
    ]
    wire = serialize_messages_openai(msgs, "SYS")
    assert wire[0] == {"role": "system", "content": "SYS"}
    assert wire[3]["role"] == "tool"
    assert wire[3]["tool_call_id"] == "call_1"
    # Image is cleanly attached in an immediately following user multimodal message
    assert wire[4]["role"] == "user"
    assert wire[4]["content"][1]["type"] == "image_url"
    assert wire[4]["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,AAAA"


@pytest.mark.asyncio
async def test_streaming_parallel_tool_calls_and_trailing_usage_chunk() -> None:
    chunks = [
        _chunk(content="Đang kiểm tra..."),
        _chunk(
            tool_calls=[
                _tc_delta(
                    0,
                    tc_id="tc_a",
                    name="read_file",
                    arguments='{"path":',
                    extra_content={"google": {"thought_signature": "sig123"}},
                )
            ]
        ),
        _chunk(tool_calls=[_tc_delta(1, tc_id="tc_b", name="bash", arguments='{"command":')]),
        _chunk(tool_calls=[_tc_delta(0, arguments='"a.txt"}')]),
        _chunk(tool_calls=[_tc_delta(1, arguments='"ls"}')]),
        _chunk(finish_reason="tool_calls"),
        # Trailing usage chunk arrives AFTER finish_reason (standard OpenAI behavior!)
        _chunk(usage=SimpleNamespace(prompt_tokens=321, completion_tokens=45)),
    ]
    fake = _FakeClient(chunks)
    provider = OpenAIGatewayProvider(
        base_url="http://mock/v1",
        api_key="test",
        temperature=0.0,
        client=fake,  # type: ignore[arg-type]
    )

    resp = await provider.complete(
        model="v-swift",
        tier=ModelTier.SWIFT,
        messages=[ConversationMessage(role="user", content="Go")],
        system_prompt="SYS",
        tools=[ToolSpec(name="read_file", description="read", parameters={"type": "object", "properties": {}})],
        stream=True,
    )

    assert fake.completions.last_kwargs["temperature"] == 0.0
    assert resp.text == "Đang kiểm tra..."
    assert resp.finish_reason == "tool_use"
    assert len(resp.tool_calls) == 2
    assert resp.tool_calls[0].id == "tc_a"
    assert resp.tool_calls[0].name == "read_file"
    assert resp.tool_calls[0].arguments == {"path": "a.txt"}
    assert resp.tool_calls[0].extra_content == {"google": {"thought_signature": "sig123"}}
    # Verify extra_content survives serialization back to OpenAI wire format
    re_wire = serialize_messages_openai([ConversationMessage(role="assistant", tool_calls=resp.tool_calls)], "SYS")
    assert re_wire[1]["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sig123"}}
    assert resp.tool_calls[1].id == "tc_b"
    assert resp.tool_calls[1].name == "bash"
    assert resp.tool_calls[1].arguments == {"command": "ls"}
    # Trailing usage chunk was NOT lost!
    assert resp.usage.input_tokens == 321
    assert resp.usage.output_tokens == 45


@pytest.mark.asyncio
async def test_streaming_parallel_tool_calls_reusing_index_zero_with_distinct_ids() -> None:
    """Regression test for Gemini OpenAI streaming where parallel tool calls both arrive with index=0/None."""
    chunks = [
        _chunk(
            tool_calls=[
                _tc_delta(
                    0,
                    tc_id="call_plan_1",
                    name="update_task_plan",
                    arguments='{"deliverables":["output/a.json"],"format_constraints":["UTF-8"]}',
                    extra_content={"google": {"thought_signature": "sig_1"}},
                ),
                _tc_delta(
                    0,
                    tc_id="call_py_2",
                    name="python_exec",
                    arguments='{"code":"print(123)"}',
                    extra_content={"google": {"thought_signature": "sig_2"}},
                ),
            ]
        ),
        _chunk(finish_reason="tool_calls"),
    ]
    fake = _FakeClient(chunks)
    provider = OpenAIGatewayProvider(
        base_url="http://mock/v1",
        api_key="test",
        temperature=0.0,
        client=fake,  # type: ignore[arg-type]
    )
    resp = await provider.complete(
        model="gemini-3.5-flash-lite",
        tier=ModelTier.SWIFT,
        messages=[ConversationMessage(role="user", content="Go")],
        system_prompt="SYS",
        stream=True,
    )
    assert len(resp.tool_calls) == 2
    assert resp.tool_calls[0].name == "update_task_plan"
    assert resp.tool_calls[0].arguments["deliverables"] == ["output/a.json"]
    assert resp.tool_calls[1].name == "python_exec"
    assert resp.tool_calls[1].arguments == {"code": "print(123)"}


@pytest.mark.asyncio
async def test_stream_timeout_disables_streaming_for_later_calls_to_same_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OpenAIGatewayProvider(
        base_url="http://mock/v1",
        api_key="test",
        max_retries=2,
        min_call_interval_sec=0.0,
        default_stream=True,
    )
    streaming_calls = 0
    non_streaming_calls = 0

    async def _timeout_stream(**kwargs: Any) -> LLMResponse:  # noqa: ARG001
        nonlocal streaming_calls
        streaming_calls += 1
        raise TimeoutError("stream stalled")

    async def _non_streaming(**kwargs: Any) -> LLMResponse:  # noqa: ARG001
        nonlocal non_streaming_calls
        non_streaming_calls += 1
        return LLMResponse(
            text="ok",
            tool_calls=[],
            finish_reason="stop",
            usage=TokenUsage(input_tokens=0, output_tokens=0),
            tier=ModelTier.PRO,
            model="vnptai-hackathon-2026/v-pro",
        )

    monkeypatch.setattr(provider, "_call_streaming", _timeout_stream)
    monkeypatch.setattr(provider, "_call_non_streaming", _non_streaming)
    call = {
        "model": "vnptai-hackathon-2026/v-pro",
        "tier": ModelTier.PRO,
        "messages": [ConversationMessage(role="user", content="hello")],
        "system_prompt": "system",
    }

    first = await provider.complete(**call)
    second = await provider.complete(**call)

    assert first.text == "ok"
    assert second.text == "ok"
    assert streaming_calls == 1
    assert non_streaming_calls == 2


@pytest.mark.asyncio
async def test_pro_timeout_is_bounded_to_allow_router_tier_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OpenAIGatewayProvider(
        base_url="http://mock/v1",
        api_key="test",
        max_retries=6,
        min_call_interval_sec=0.0,
        default_stream=True,
    )
    streaming_calls = 0
    non_streaming_calls = 0

    async def _timeout_stream(**kwargs: Any) -> LLMResponse:  # noqa: ARG001
        nonlocal streaming_calls
        streaming_calls += 1
        raise TimeoutError("stream stalled")

    async def _timeout_non_stream(**kwargs: Any) -> LLMResponse:  # noqa: ARG001
        nonlocal non_streaming_calls
        non_streaming_calls += 1
        raise TimeoutError("non-stream stalled")

    monkeypatch.setattr(provider, "_call_streaming", _timeout_stream)
    monkeypatch.setattr(provider, "_call_non_streaming", _timeout_non_stream)
    with pytest.raises(TimeoutError, match="non-stream stalled"):
        await provider.complete(
            model="vnptai-hackathon-2026/v-pro",
            tier=ModelTier.PRO,
            messages=[ConversationMessage(role="user", content="hello")],
            system_prompt="system",
        )

    assert streaming_calls == 1
    assert non_streaming_calls == 1
