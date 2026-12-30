"""OpenAI-compatible LLM Gateway Provider.

Fixes all critical issues observed in openharness/src/harness/providers/openai.py:
1. Passes explicit ``temperature`` (default 0.0) for 3/3 run determinism.
2. Buffers parallel streamed tool calls cleanly by ``tool_call.index``.
3. Captures trailing ``usage`` chunks emitted AFTER ``finish_reason``.
4. Supports multimodal ``image_url`` blocks inside ``role="user"`` messages.
5. Retries transient network / 429 / 5xx gateway errors with exponential backoff.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass
from typing import Any

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, RateLimitError

from vnpt_harness.llm.quota import LocalQuotaDeadlineError, MinuteBudget
from vnpt_harness.types import (
    ConversationMessage,
    ImageAttachment,
    LLMResponse,
    ModelTier,
    TokenUsage,
    ToolCall,
    ToolSpec,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _ToolCallBuffer:
    id: str = ""
    name: str = ""
    arguments: str = ""
    extra_content: dict[str, Any] | None = None


def serialize_messages_openai(
    messages: list[ConversationMessage],
    system_prompt: str,
    *,
    allow_images: bool = True,
) -> list[dict[str, Any]]:
    """Convert internal ConversationMessage objects into OpenAI Chat Completions wire format.

    Note: Most OpenAI-compatible gateways reject ``image_url`` inside ``role="tool"``
    messages. Whenever a ``tool`` message carries images, they are emitted in an
    immediately following ``role="user"`` multimodal message (or the caller keeps
    images on ``role="user"`` messages directly).
    """
    wire: list[dict[str, Any]] = []
    if system_prompt:
        wire.append({"role": "system", "content": system_prompt})

    for msg in messages:
        if msg.role == "system":
            continue

        if msg.role == "assistant":
            entry: dict[str, Any] = {
                "role": "assistant",
                "content": msg.content if msg.content else None,
            }
            if msg.tool_calls:
                entry["tool_calls"] = []
                for tc in msg.tool_calls:
                    tc_dict: dict[str, Any] = {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": (
                                tc.raw_arguments
                                if tc.raw_arguments
                                else json.dumps(tc.arguments, ensure_ascii=False)
                            ),
                        },
                    }
                    if tc.extra_content is not None:
                        tc_dict["extra_content"] = tc.extra_content
                    entry["tool_calls"].append(tc_dict)
            wire.append(entry)

        elif msg.role == "tool":
            wire.append(
                {
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id or "",
                    "content": msg.content or "",
                }
            )
            if msg.images and allow_images:
                wire.append(_build_multimodal_user_message("Attached tool visual output:", msg.images))
            elif msg.images:
                wire[-1]["content"] += "\n[Chế độ local đã chặn ảnh đính kèm.]"

        elif msg.role == "user":
            if msg.images and allow_images:
                wire.append(_build_multimodal_user_message(msg.content, msg.images))
            elif msg.images:
                wire.append({"role": "user", "content": (msg.content or "") + "\n[Chế độ local đã chặn ảnh đính kèm.]"})
            else:
                wire.append({"role": "user", "content": msg.content})

    return wire


def _build_multimodal_user_message(
    text: str,
    images: list[ImageAttachment],
) -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    if text:
        parts.append({"type": "text", "text": text})
    for img in images:
        parts.append(
            {
                "type": "image_url",
                "image_url": {"url": img.data_url},
            }
        )
    return {"role": "user", "content": parts}


def estimate_text_tokens(text: str) -> int:
    """Fast, offline token estimator tuned slightly conservatively for Vietnamese UTF-8 text.

    Vietnamese diacritics often split into ~1 token per 2.8-3.2 chars in BPE tokenizers.
    """
    if not text:
        return 0
    return max(1, int(len(text) / 3.0))


def estimate_input_tokens(
    *,
    messages: list[ConversationMessage],
    system_prompt: str,
    tools: list[ToolSpec] | None = None,
    allow_images: bool = True,
) -> int:
    """Canonical raw (unscaled) input-token estimator for system, tools, messages, and images.

    Excludes output reserve so context compaction and EMA calibration compare apples-to-apples
    against gateway ``usage.input_tokens``.
    """
    estimate = 32 + estimate_text_tokens(system_prompt)
    if tools:
        wire_tools = [t.to_openai_tool() for t in tools]
        estimate += estimate_text_tokens(json.dumps(wire_tools, ensure_ascii=False))
    for msg in messages:
        estimate += 12 + estimate_text_tokens(msg.content or "")
        for tc in msg.tool_calls:
            estimate += 24 + estimate_text_tokens(
                tc.raw_arguments or json.dumps(tc.arguments, ensure_ascii=False)
            )
        for image in msg.images if allow_images else ():
            estimate += max(image.estimated_tokens, (image.width * image.height + 1023) // 1024)
    return estimate


def estimate_request_tokens(
    *,
    messages: list[ConversationMessage],
    system_prompt: str,
    tools: list[ToolSpec] | None = None,
    max_tokens: int = 4096,
    allow_images: bool = True,
) -> int:
    """Exact pre-flight request token estimator shared between Router and Gateway."""
    return min(max_tokens, 2048) + estimate_input_tokens(
        messages=messages,
        system_prompt=system_prompt,
        tools=tools,
        allow_images=allow_images,
    )


class OpenAIGatewayProvider:
    """Async client wrapper for any OpenAI-compatible gateway (VNPT AI or Gemini API).

    Uses per-model adaptive pacing so 429 cooldown on one tier (e.g. V Swift) never
    throttles independent tiers (V Flash 128K Vision / V Pro).
    """

    _global_pace_lock: asyncio.Lock | None = None
    _last_global_call: float = 0.0
    _cooldown_until: float = 0.0
    _last_call_by_model: dict[str, float] = {}
    _cooldown_until_by_model: dict[str, float] = {}

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        temperature: float = 0.0,
        max_retries: int = 6,
        request_timeout: float = 90.0,
        min_call_interval_sec: float = 0.0,
        cooldown_interval_sec: float = 3.5,
        cooldown_duration_sec: float = 35.0,
        client: AsyncOpenAI | None = None,
        on_response: Any | None = None,
        minute_budget: MinuteBudget | None = None,
        default_stream: bool = False,
    ) -> None:
        from vnpt_harness.llm.telemetry import GatewayTelemetry
        self.telemetry = GatewayTelemetry()
        self._minute_budget = minute_budget
        max_conc = getattr(minute_budget, "max_concurrent", None) if minute_budget is not None else None
        self._concurrency_sem: asyncio.Semaphore | None = (
            asyncio.Semaphore(max_conc) if (max_conc is not None and max_conc > 0) else None
        )
        self._default_stream = default_stream
        self.allow_image_attachments = True
        self._base_url = base_url
        self._temperature = temperature
        self._max_retries = max_retries
        self._min_call_interval = min_call_interval_sec
        self._cooldown_interval = cooldown_interval_sec
        self._cooldown_duration = cooldown_duration_sec
        self._on_response = on_response
        self._streaming_disabled_models: set[str] = set()
        self._client = client or AsyncOpenAI(
            api_key=api_key or "missing-key",
            base_url=base_url,
            timeout=request_timeout,
            max_retries=0,  # Managed explicitly below so we control backoff & logging
        )

    async def _pace_if_needed(self, model: str = "") -> None:
        if self._min_call_interval <= 0:
            return
        if OpenAIGatewayProvider._global_pace_lock is None:
            OpenAIGatewayProvider._global_pace_lock = asyncio.Lock()
        async with OpenAIGatewayProvider._global_pace_lock:
            now = time.monotonic()
            model_cd = OpenAIGatewayProvider._cooldown_until_by_model.get(model, 0.0)
            eff_interval = (
                max(self._min_call_interval, self._cooldown_interval)
                if now < model_cd
                else self._min_call_interval
            )
            last_t = OpenAIGatewayProvider._last_call_by_model.get(model, 0.0)
            wait = eff_interval - (now - last_t)
            if wait > 0:
                await asyncio.sleep(wait)
            now_after = time.monotonic()
            OpenAIGatewayProvider._last_call_by_model[model] = now_after
            OpenAIGatewayProvider._last_global_call = now_after

    def _trigger_adaptive_cooldown(self, model: str = "") -> None:
        if self._min_call_interval <= 0:
            return
        until = time.monotonic() + self._cooldown_duration
        if until > OpenAIGatewayProvider._cooldown_until:
            OpenAIGatewayProvider._cooldown_until = until
        if until > OpenAIGatewayProvider._cooldown_until_by_model.get(model, 0.0):
            OpenAIGatewayProvider._cooldown_until_by_model[model] = until

    def _compute_adaptive_timeout(
        self,
        tier: ModelTier,
        reasoning_effort: str | None,
        stream: bool,
        per_turn_http_cap: float | None,
        remaining: float | None,
    ) -> float:
        """Compute rolling p95-adaptive per-attempt timeout respecting task remaining budget."""
        per_call_timeout = 180.0 if tier == ModelTier.PRO else 110.0
        reasoning_on = bool(reasoning_effort) and str(reasoning_effort).strip().lower() not in ("off", "none")
        if stream:
            floor, ceiling, cold_default = 55.0, 90.0, 60.0
        elif reasoning_on:
            floor, ceiling, cold_default = 65.0, 95.0, 75.0
        else:
            floor, ceiling, cold_default = 35.0, 65.0, 50.0

        if self.telemetry.sample_count(tier.value) >= 5:
            p95 = self.telemetry.p95(tier.value)
            adaptive = max(floor, min(ceiling, (p95 if p95 is not None else cold_default) * 1.65 + 10.0))
        else:
            adaptive = cold_default

        adaptive = min(adaptive, per_call_timeout)
        if remaining is not None:
            eff_timeout = min(adaptive, max(5.0, remaining - 2.0))
            if per_turn_http_cap is not None:
                eff_timeout = min(eff_timeout, per_turn_http_cap)
            return eff_timeout
        if per_turn_http_cap is not None:
            return min(adaptive, per_turn_http_cap)
        return adaptive

    async def complete(
        self,
        *,
        model: str,
        tier: ModelTier,
        messages: list[ConversationMessage],
        system_prompt: str,
        tools: list[ToolSpec] | None = None,
        max_tokens: int = 4096,
        temperature: float | None = None,
        stream: bool | None = None,
        reasoning_effort: str | None = None,
        extra_body: dict[str, Any] | None = None,
        deadline_monotonic: float | None = None,
        quota_deadline_monotonic: float | None = None,
    ) -> LLMResponse:
        """Send a completion request with retries and normalized tool-call/usage parsing."""
        call_entry_monotonic = time.monotonic()
        # Separate full task deadline (for 60s rolling TPM pacing) from per-turn HTTP budget
        # so quota sleeps never crush an HTTP attempt timeout down to 5-11s or abort mid-task.
        effective_quota_deadline = (
            quota_deadline_monotonic if quota_deadline_monotonic is not None else deadline_monotonic
        )
        per_turn_http_cap = (
            max(15.0, deadline_monotonic - call_entry_monotonic)
            if (deadline_monotonic is not None and quota_deadline_monotonic is not None)
            else None
        )
        wire_messages = serialize_messages_openai(messages, system_prompt, allow_images=self.allow_image_attachments)
        wire_tools = [t.to_openai_tool() for t in tools] if tools else None
        estimate = 0
        if self._minute_budget is not None:
            # Reserve realistic expected output (not full 8K-12K max_tokens ceiling) so per-model
            # 6:5:4 buckets do not stall prematurely; exact `resp.usage.total_tokens` reconciles the slot after return.
            output_reserve = min(max_tokens, 2048)
            estimate = estimate_request_tokens(
                messages=messages,
                system_prompt=system_prompt,
                tools=tools,
                max_tokens=max_tokens,
                allow_images=self.allow_image_attachments,
            )
            # Clamp conservative pre-flight estimate to the tier cap when close,
            # while still reconciling exact `resp.usage.total_tokens` after response arrives.
            t_cap = self._minute_budget.tier_cap(tier.value)
            if t_cap is not None and estimate > t_cap and (estimate - output_reserve) < t_cap:
                estimate = t_cap
        temp = self._temperature if temperature is None else temperature
        use_stream = self._default_stream if stream is None else stream
        if model in self._streaming_disabled_models:
            use_stream = False

        last_exc: Exception | None = None
        max_attempts = min(self._max_retries, 2) if tier == ModelTier.PRO else self._max_retries

        async def _backoff(delay_sec: float) -> bool:
            if effective_quota_deadline is None:
                await asyncio.sleep(delay_sec)
                return True
            rem_now = effective_quota_deadline - time.monotonic()
            if rem_now <= 5.0:
                return False
            await asyncio.sleep(min(delay_sec, max(0.0, rem_now - 5.0)))
            return (effective_quota_deadline - time.monotonic()) > 4.0

        async def _sleep_clamped(delay_sec: float) -> bool:
            before = time.monotonic()
            try:
                return await _backoff(delay_sec)
            finally:
                self.telemetry.backoff_s += time.monotonic() - before

        for attempt in range(max_attempts):
            if effective_quota_deadline is not None and (effective_quota_deadline - time.monotonic()) <= 4.0:
                if last_exc is not None:
                    raise last_exc
                self.telemetry.unsent_local_aborts += 1
                raise LocalQuotaDeadlineError(
                    "Task deadline exhausted before LLM call",
                    reason="task_deadline_before_send",
                )
            slot = None
            pace_start = time.monotonic()
            await self._pace_if_needed(model)
            pace_dt = time.monotonic() - pace_start
            if pace_dt > 0.001:
                self.telemetry.record_wait("pacing", pace_dt)
            if self._minute_budget is not None:
                try:
                    if type(self._minute_budget).reserve is MinuteBudget.reserve:
                        slot = await self._minute_budget.reserve(
                            estimate,
                            effective_quota_deadline,
                            tier=tier.value,
                            on_wait=self.telemetry.record_wait,
                        )
                    else:
                        q_start = time.monotonic()
                        try:
                            slot = await self._minute_budget.reserve(
                                estimate,
                                effective_quota_deadline,
                                tier=tier.value,
                            )
                        finally:
                            self.telemetry.record_wait("unclassified", time.monotonic() - q_start)
                except LocalQuotaDeadlineError:
                    self.telemetry.unsent_local_aborts += 1
                    raise
            rem: float | None = None
            if effective_quota_deadline is not None:
                rem = effective_quota_deadline - time.monotonic()
                if rem <= 4.0:
                    if slot is not None:
                        slot.tokens = 0
                    if last_exc is not None:
                        raise last_exc
                    self.telemetry.unsent_local_aborts += 1
                    raise LocalQuotaDeadlineError(
                        "Task deadline exhausted during LLM pacing",
                        reason="task_deadline_pacing",
                    )
            eff_timeout = self._compute_adaptive_timeout(
                tier=tier,
                reasoning_effort=reasoning_effort,
                stream=use_stream,
                per_turn_http_cap=per_turn_http_cap,
                remaining=rem,
            )
            if rem is not None:
                min_http_s = 15.0 if tier == ModelTier.PRO else 8.0
                if rem < min_http_s:
                    if slot is not None:
                        slot.tokens = 0
                    self.telemetry.unsent_local_aborts += 1
                    raise LocalQuotaDeadlineError(
                        f"Insufficient decision time remaining after quota pacing ({rem:.1f}s < {min_http_s:.0f}s)",
                        reason="insufficient_http_budget",
                    )
                if eff_timeout < min_http_s:
                    if slot is not None:
                        slot.tokens = 0
                    self.telemetry.unsent_local_aborts += 1
                    raise LocalQuotaDeadlineError(
                        f"Insufficient HTTP timeout remaining after quota pacing ({eff_timeout:.1f}s < {min_http_s:.0f}s)",
                        reason="insufficient_http_budget",
                    )
            start = time.monotonic()
            self.telemetry.attempts[tier.value] += 1
            self.telemetry.retries += int(attempt > 0)
            previous_backoff = self.telemetry.backoff_s
            try:
                async def _dispatch() -> LLMResponse:
                    if use_stream:
                        return await asyncio.wait_for(
                            self._call_streaming(
                                model=model,
                                tier=tier,
                                wire_messages=wire_messages,
                                wire_tools=wire_tools,
                                max_tokens=max_tokens,
                                temperature=temp,
                                reasoning_effort=reasoning_effort,
                                extra_body=extra_body,
                            ),
                            timeout=eff_timeout,
                        )
                    return await asyncio.wait_for(
                        self._call_non_streaming(
                            model=model,
                            tier=tier,
                            wire_messages=wire_messages,
                            wire_tools=wire_tools,
                            max_tokens=max_tokens,
                            temperature=temp,
                            reasoning_effort=reasoning_effort,
                            extra_body=extra_body,
                        ),
                        timeout=eff_timeout,
                    )

                if self._concurrency_sem is not None:
                    async with self._concurrency_sem:
                        resp = await _dispatch()
                else:
                    resp = await _dispatch()
                elapsed_s = time.monotonic() - start
                resp.latency_ms = elapsed_s * 1000.0
                self.telemetry.record_latency(tier.value, elapsed_s)
                if slot is not None and resp.usage.input_tokens > 0:
                    slot.tokens = resp.usage.total_tokens
                if self._on_response is not None:
                    self._on_response(resp)
                return resp

            except TimeoutError as exc:
                self.telemetry.timeouts += 1
                self.telemetry.sent_network_timeouts += 1
                if use_stream:
                    self.telemetry.stream_timeouts += 1
                else:
                    self.telemetry.nonstream_timeouts += 1
                last_exc = exc
                if not use_stream and tier == ModelTier.PRO and eff_timeout >= 30.0:
                    logger.warning(
                        "Gateway V Pro non-streaming adaptive timeout (%.0fs) on model=%s; skipping Pro retry for immediate tier fallback",
                        eff_timeout,
                        model,
                    )
                    break
                delay = min(15.0, 2.0 ** attempt)
                if use_stream:
                    self._streaming_disabled_models.add(model)
                    logger.warning(
                        "Gateway streaming hard-timeout (%.0fs) on model=%s attempt %d/%d; switching to non-streaming and retrying in %.1fs",
                        eff_timeout,
                        model,
                        attempt + 1,
                        max_attempts,
                        delay,
                    )
                    use_stream = False
                else:
                    logger.warning(
                        "Gateway non-streaming hard-timeout (%.0fs) on model=%s attempt %d/%d; retrying in %.1fs",
                        eff_timeout,
                        model,
                        attempt + 1,
                        max_attempts,
                        delay,
                    )
                if attempt + 1 >= max_attempts:
                    break
                if not await _sleep_clamped(delay):
                    break

            except RateLimitError as exc:
                self.telemetry.rejected += 1
                last_exc = exc
                if slot is not None:
                    slot.tokens = 0  # Rejected request still counts towards RPM.
                if _is_daily_quota_exhausted(exc):
                    logger.warning("Daily quota exhausted on model=%s; aborting retries immediately for tier fallback.", model)
                    raise
                self._trigger_adaptive_cooldown(model)
                delay = _compute_rate_limit_delay(exc, attempt) + random.uniform(0.0, 1.5)
                if self._minute_budget is not None:
                    self._minute_budget.defer(delay, tier=tier.value)
                if attempt + 1 >= max_attempts:
                    raise
                logger.warning(
                    "Gateway 429 RateLimitError on model=%s attempt %d/%d; retrying in %.1fs (adaptive cooldown %.1fs)",
                    model,
                    attempt + 1,
                    max_attempts,
                    delay,
                    self._cooldown_interval,
                )
                if not await _sleep_clamped(delay):
                    break

            except (APIConnectionError, APITimeoutError) as exc:
                if isinstance(exc, APITimeoutError):
                    self.telemetry.timeouts += 1
                    self.telemetry.sent_network_timeouts += 1
                    if use_stream:
                        self.telemetry.stream_timeouts += 1
                    else:
                        self.telemetry.nonstream_timeouts += 1
                last_exc = exc
                if isinstance(exc, APITimeoutError) and not use_stream and tier == ModelTier.PRO and eff_timeout >= 30.0:
                    logger.warning(
                        "Gateway V Pro non-streaming APITimeoutError (%.0fs) on model=%s; skipping Pro retry for immediate tier fallback",
                        eff_timeout,
                        model,
                    )
                    break
                delay = min(15.0, 2.0 ** attempt)
                logger.warning(
                    "Gateway transient error (%s) on model=%s attempt %d/%d; retrying in %.1fs",
                    type(exc).__name__,
                    model,
                    attempt + 1,
                    max_attempts,
                    delay,
                )
                if attempt + 1 >= max_attempts:
                    break
                if not await _sleep_clamped(delay):
                    break

            except APIStatusError as exc:
                # Some OpenAI-compatible gateways reject stream_options={"include_usage": True}
                if use_stream and exc.status_code == 400 and "stream_options" in str(exc).lower():
                    logger.warning("Gateway rejected stream_options; falling back to non-streaming.")
                    use_stream = False
                    last_exc = exc
                    continue
                if extra_body and exc.status_code == 400 and ("chat_template" in str(exc).lower() or "thinking" in str(exc).lower()):
                    logger.warning("Gateway rejected extra_body thinking kwargs on model=%s; retrying without extra_body.", model)
                    extra_body = None
                    last_exc = exc
                    continue
                if exc.status_code >= 500 or exc.status_code == 429:
                    last_exc = exc
                    if exc.status_code == 429:
                        self.telemetry.rejected += 1
                        self._trigger_adaptive_cooldown(model)
                        delay = _compute_rate_limit_delay(exc, attempt) + random.uniform(0.0, 1.5)
                    else:
                        delay = min(20.0, 2.0 ** attempt) + random.uniform(0.0, 0.8)
                    logger.warning(
                        "Gateway HTTP %d on model=%s attempt %d/%d; retrying in %.1fs",
                        exc.status_code,
                        model,
                        attempt + 1,
                        max_attempts,
                        delay,
                    )
                    if not await _sleep_clamped(delay):
                        break
                    continue
                raise

            finally:
                self.telemetry.gateway_s += max(0.0, time.monotonic() - start - (self.telemetry.backoff_s - previous_backoff))

        assert last_exc is not None
        raise last_exc

    async def _call_streaming(
        self,
        *,
        model: str,
        tier: ModelTier,
        wire_messages: list[dict[str, Any]],
        wire_tools: list[dict[str, Any]] | None,
        max_tokens: int,
        temperature: float,
        reasoning_effort: str | None = None,
        extra_body: dict[str, Any] | None = None,
        deadline_monotonic: float | None = None,
    ) -> LLMResponse:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": wire_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if wire_tools:
            kwargs["tools"] = wire_tools
        if reasoning_effort:
            kwargs["reasoning_effort"] = reasoning_effort
        if extra_body:
            kwargs["extra_body"] = extra_body

        stream_start = time.monotonic()
        stream = await self._client.chat.completions.create(**kwargs)

        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tc_list: list[_ToolCallBuffer] = []
        active_slot_by_index: dict[int, int] = {}
        finish_reason = "stop"
        usage = TokenUsage()
        response_id = ""
        first_chunk_t: float | None = None

        # Consume EVERY chunk to the very end so trailing usage chunks after finish_reason are captured!
        async for chunk in stream:
            if first_chunk_t is None:
                first_chunk_t = time.monotonic()
                self.telemetry.ttft_ms_last = (first_chunk_t - stream_start) * 1000.0
            if not response_id and getattr(chunk, "id", None):
                response_id = str(chunk.id)
            raw_usage = getattr(chunk, "usage", None)
            if raw_usage is not None:
                usage = TokenUsage(
                    input_tokens=getattr(raw_usage, "prompt_tokens", 0) or 0,
                    output_tokens=getattr(raw_usage, "completion_tokens", 0) or 0,
                )

            choices = getattr(chunk, "choices", None)
            if not choices:
                continue
            choice = choices[0]

            if choice.finish_reason:
                finish_reason = choice.finish_reason

            delta = getattr(choice, "delta", None)
            if delta is None:
                continue

            content_delta = getattr(delta, "content", None)
            if content_delta:
                text_parts.append(content_delta)

            rc_delta = getattr(delta, "reasoning_content", None)
            if rc_delta:
                reasoning_parts.append(str(rc_delta))

            tool_calls_delta = getattr(delta, "tool_calls", None)
            if tool_calls_delta:
                for tc_delta in tool_calls_delta:
                    raw_idx = tc_delta.index if tc_delta.index is not None else 0
                    slot = active_slot_by_index.get(raw_idx)

                    # Start a brand-new buffer whenever raw_idx hasn't been seen OR a new distinct call id arrives
                    # on the same index (Gemini OpenAI streaming reuses index=0/None across parallel tool calls!).
                    if slot is None or (tc_delta.id and tc_list[slot].id and tc_list[slot].id != tc_delta.id):
                        slot = len(tc_list)
                        tc_list.append(_ToolCallBuffer())
                        active_slot_by_index[raw_idx] = slot

                    buf = tc_list[slot]
                    if tc_delta.id:
                        buf.id = tc_delta.id
                    extra = _extract_extra_content(tc_delta)
                    if extra is not None:
                        buf.extra_content = extra
                    fn = getattr(tc_delta, "function", None)
                    if fn is not None:
                        if fn.name:
                            buf.name += fn.name
                        if fn.arguments:
                            buf.arguments += fn.arguments

        tc_buffers = {i: b for i, b in enumerate(tc_list)}
        parsed_calls = _finalize_tool_calls(tc_buffers)
        if finish_reason == "length":
            normalized_reason = "length"
        elif finish_reason == "tool_calls" or parsed_calls:
            normalized_reason = "tool_use"
        else:
            normalized_reason = finish_reason

        # Fallback estimate if gateway omitted usage in stream
        full_text = "".join(text_parts)
        if usage.total_tokens == 0:
            usage = _fallback_estimate_usage(wire_messages, full_text, parsed_calls)

        return LLMResponse(
            text=full_text,
            tool_calls=parsed_calls,
            finish_reason=normalized_reason,
            usage=usage,
            tier=tier,
            model=model,
            response_id=response_id,
            reasoning_content="".join(reasoning_parts),
        )

    async def _call_non_streaming(
        self,
        *,
        model: str,
        tier: ModelTier,
        wire_messages: list[dict[str, Any]],
        wire_tools: list[dict[str, Any]] | None,
        max_tokens: int,
        temperature: float,
        reasoning_effort: str | None = None,
        extra_body: dict[str, Any] | None = None,
        deadline_monotonic: float | None = None,
    ) -> LLMResponse:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": wire_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }
        if wire_tools:
            kwargs["tools"] = wire_tools
        if reasoning_effort:
            kwargs["reasoning_effort"] = reasoning_effort
        if extra_body:
            kwargs["extra_body"] = extra_body

        resp = await self._client.chat.completions.create(**kwargs)
        choice = resp.choices[0]
        msg = choice.message
        full_text = msg.content or ""
        rc_text = getattr(msg, "reasoning_content", None) or ""
        response_id = str(getattr(resp, "id", "") or "")

        tc_buffers: dict[int, _ToolCallBuffer] = {}
        if msg.tool_calls:
            for idx, tc in enumerate(msg.tool_calls):
                tc_buffers[idx] = _ToolCallBuffer(
                    id=tc.id or f"call_{idx}",
                    name=tc.function.name or "",
                    arguments=tc.function.arguments or "",
                    extra_content=_extract_extra_content(tc),
                )

        parsed_calls = _finalize_tool_calls(tc_buffers)
        finish_reason = choice.finish_reason or "stop"
        if finish_reason == "length":
            normalized_reason = "length"
        elif finish_reason == "tool_calls" or parsed_calls:
            normalized_reason = "tool_use"
        else:
            normalized_reason = finish_reason

        raw_usage = getattr(resp, "usage", None)
        if raw_usage is not None:
            usage = TokenUsage(
                input_tokens=getattr(raw_usage, "prompt_tokens", 0) or 0,
                output_tokens=getattr(raw_usage, "completion_tokens", 0) or 0,
            )
        else:
            usage = _fallback_estimate_usage(wire_messages, full_text, parsed_calls)

        return LLMResponse(
            text=full_text,
            tool_calls=parsed_calls,
            finish_reason=normalized_reason,
            usage=usage,
            tier=tier,
            model=model,
            response_id=response_id,
            reasoning_content=str(rc_text),
        )


def _is_daily_quota_exhausted(exc: RateLimitError) -> bool:
    msg = f"{exc} {getattr(exc, 'body', '')}".lower()
    return "perday" in msg or "per_day" in msg or "requests per day" in msg


def _compute_rate_limit_delay(exc: RateLimitError, attempt: int) -> float:
    """Honor Retry-After header when present; otherwise use progressive backoff for 429."""
    resp = getattr(exc, "response", None)
    if resp is not None:
        raw_ra = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
        if raw_ra:
            try:
                return max(1.0, float(raw_ra))
            except ValueError:
                pass
    schedule = (5.0, 12.0, 20.0, 30.0, 45.0, 60.0)
    return schedule[min(attempt, len(schedule) - 1)]


def _extract_extra_content(obj: Any) -> dict[str, Any] | None:
    """Extract provider-specific extra_content (e.g. Gemini thought_signature) if present."""
    direct = getattr(obj, "extra_content", None)
    if isinstance(direct, dict):
        return direct
    model_extra = getattr(obj, "model_extra", None)
    if isinstance(model_extra, dict):
        ec = model_extra.get("extra_content")
        if isinstance(ec, dict):
            return ec
    return None


def _finalize_tool_calls(buffers: dict[int, _ToolCallBuffer]) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for idx in sorted(buffers):
        buf = buffers[idx]
        raw = buf.arguments.strip()
        call_id = buf.id or f"call_{idx}"
        if not raw:
            calls.append(
                ToolCall(
                    id=call_id,
                    name=buf.name,
                    arguments={},
                    raw_arguments="{}",
                    extra_content=buf.extra_content,
                )
            )
            continue
        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                parsed = {"value": parsed}
            calls.append(
                ToolCall(
                    id=call_id,
                    name=buf.name,
                    arguments=parsed,
                    raw_arguments=raw,
                    extra_content=buf.extra_content,
                )
            )
        except json.JSONDecodeError as exc:
            calls.append(
                ToolCall(
                    id=call_id,
                    name=buf.name,
                    arguments={},
                    raw_arguments=raw,
                    parse_error=f"Invalid JSON arguments: {exc}",
                    extra_content=buf.extra_content,
                )
            )
    return calls


def _fallback_estimate_usage(
    wire_messages: list[dict[str, Any]],
    full_text: str,
    tool_calls: list[ToolCall],
) -> TokenUsage:
    in_est = 0
    for m in wire_messages:
        c = m.get("content")
        if isinstance(c, str):
            in_est += estimate_text_tokens(c) + 4
        elif isinstance(c, list):
            for part in c:
                if part.get("type") == "text":
                    in_est += estimate_text_tokens(part.get("text", ""))
                elif part.get("type") == "image_url":
                    in_est += 765
    out_est = estimate_text_tokens(full_text) + sum(
        estimate_text_tokens(tc.name + tc.raw_arguments) + 8 for tc in tool_calls
    )
    return TokenUsage(input_tokens=in_est, output_tokens=out_est)
