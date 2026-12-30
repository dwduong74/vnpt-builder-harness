"""Context & Image Pruner tuned for V Swift / V Pro 64K context window.

Combines:
- Agent S3's ``flush_messages`` image-retention strategy (keep only latest K images).
- OpenHarness's safe-boundary compaction (never splits an assistant tool_call from its tool results).
- V Flash (128K) side-channel summarization so compaction doesn't strain the 64K orchestrator.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from vnpt_harness.llm.gateway import estimate_input_tokens, estimate_text_tokens
from vnpt_harness.llm.router import ThreeTierRouter
from vnpt_harness.types import ConversationMessage, ToolSpec

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CompactionResult:
    compacted: bool
    tokens_before: int
    tokens_after: int
    dropped_messages: int = 0
    pruned_images: int = 0
    pruned_tool_outputs: int = 0
    raw_tokens_before: int = 0
    raw_tokens_after: int = 0


def estimate_message_tokens(msg: ConversationMessage) -> int:
    total = 12 + estimate_text_tokens(msg.content or "")
    for tc in msg.tool_calls:
        raw = tc.raw_arguments or json.dumps(tc.arguments, ensure_ascii=False)
        total += 24 + estimate_text_tokens(raw)
    for img in msg.images:
        total += max(img.estimated_tokens, (img.width * img.height + 1023) // 1024)
    return total


def estimate_history_tokens(
    messages: list[ConversationMessage],
    system_prompt: str,
    *,
    tools: list[ToolSpec] | None = None,
    allow_images: bool = True,
) -> int:
    return estimate_input_tokens(
        messages=messages,
        system_prompt=system_prompt,
        tools=tools,
        allow_images=allow_images,
    )


def prune_old_images(messages: list[ConversationMessage], max_images: int = 2) -> int:
    """Keep only the latest ``max_images`` images across the trajectory.

    Older images are stripped and replaced with a short text notice so visual
    tokens never snowball across turns.
    """
    if max_images < 0:
        return 0

    seen = 0
    pruned = 0
    newer_desktop_full = False
    for msg in reversed(messages):
        if not msg.images:
            continue
        desktop = msg.tool_name == "desktop_gui"
        kept = []
        for img in reversed(msg.images):
            is_delta = desktop and img.label.startswith("gui_delta_")
            # Keep up to `max_images` full views (so scrolled PDF halves & before/after states
            # stay visible simultaneously without Memento amnesia), while retiring obsolete
            # `gui_delta_*` crops once a newer full frame has arrived.
            if seen < max_images and not (is_delta and newer_desktop_full):
                kept.append(img)
                seen += 1
            else:
                pruned += 1
            if desktop and img.label.startswith("gui_") and not is_delta:
                newer_desktop_full = True
        kept.reverse()
        if len(kept) < len(msg.images):
            removed_count = len(msg.images) - len(kept)
            note = f"[{removed_count} older screenshot(s) pruned to save context tokens]"
            if desktop and msg.content:
                low = msg.content.lower()
                keep_full = any(
                    marker in low
                    for marker in (
                        "error",
                        "lỗi",
                        "cảnh báo",
                        "unchanged",
                        "bị chặn",
                        "chưa lưu",
                        "failed",
                        "http 4",
                        "http 5",
                        "local_vision",
                    )
                )
                if not keep_full:
                    first_line = msg.content.splitlines()[0].strip()[:140]
                    msg.content = f"{first_line} {note}"
                else:
                    msg.content = f"{msg.content}\n{note}".strip()
            else:
                msg.content = f"{msg.content}\n{note}".strip() if msg.content else note
            msg.images = kept
    return pruned


def find_safe_split_index(
    messages: list[ConversationMessage],
    min_keep_tail: int = 6,
) -> int:
    """Return the index where the kept tail starts without breaking tool_call/tool pairs.

    Pinned prefix messages (indices 0..pinned_end-1) are always kept intact.
    """
    n = len(messages)
    pinned_end = 0
    while pinned_end < n and messages[pinned_end].pinned:
        pinned_end += 1

    if n - pinned_end <= min_keep_tail:
        return pinned_end

    # Start candidate split from ~halfway through non-pinned messages
    candidate = max(pinned_end + 1, n - min_keep_tail)

    # Walk backward or forward to a clean message boundary:
    # Safe boundary is a `user` message OR an `assistant` message (never a `tool` message)
    while candidate > pinned_end and messages[candidate].role == "tool":
        candidate -= 1

    # Also ensure we don't leave an assistant(tool_calls) right before candidate without its tool outputs
    if candidate > pinned_end and messages[candidate - 1].role == "assistant" and messages[candidate - 1].tool_calls:
        candidate -= 1

    return max(pinned_end, candidate)


class ContextAndImagePruner:
    """Manages the 64K orchestrator context window proactively before every LLM call."""

    def __init__(
        self,
        *,
        context_window: int = 64_000,
        trigger_ratio: float = 0.75,
        target_ratio: float = 0.44,
        trigger_tokens: int | None = None,
        target_tokens: int | None = None,
        max_images: int = 2,
    ) -> None:
        self._context_window = context_window
        max_safe_trigger = max(1, int(context_window * 0.85))
        if trigger_tokens is not None and trigger_tokens > 0:
            self._trigger_tokens = min(int(trigger_tokens), max_safe_trigger)
        else:
            self._trigger_tokens = int(context_window * trigger_ratio)

        if target_tokens is not None and target_tokens > 0:
            self._target_tokens = min(int(target_tokens), max(1, self._trigger_tokens - 1))
        else:
            default_target = int(context_window * target_ratio)
            if trigger_tokens is not None and trigger_tokens > 0:
                scaled_ratio = (target_ratio / trigger_ratio) if trigger_ratio > 0 else 0.6
                self._target_tokens = min(
                    default_target,
                    max(1, int(self._trigger_tokens * scaled_ratio)),
                    max(1, self._trigger_tokens - 1),
                )
            else:
                self._target_tokens = default_target
        self._max_images = max_images
        self._token_scale: float = 1.0

    @property
    def trigger_tokens(self) -> int:
        return self._trigger_tokens

    @property
    def target_tokens(self) -> int:
        return self._target_tokens

    @property
    def token_scale(self) -> float:
        return self._token_scale

    def calibrate(self, raw_estimated_tokens: int, actual_input_tokens: int) -> None:
        """Auto-calibrate heuristic token estimates against actual gateway usage via EMA.

        ``raw_estimated_tokens`` MUST be unscaled raw input tokens (including system prompt,
        messages, serialized tool schemas, and images) so EMA converges to ``actual / raw``
        rather than the biased ``sqrt(actual / raw)`` fixed point.
        """
        if raw_estimated_tokens >= 1000 and actual_input_tokens >= 1000:
            ratio = actual_input_tokens / raw_estimated_tokens
            self._token_scale = max(0.65, min(1.85, 0.7 * self._token_scale + 0.3 * ratio))

    def _estimate_raw_tokens(
        self,
        messages: list[ConversationMessage],
        system_prompt: str,
        *,
        tools: list[ToolSpec] | None = None,
        allow_images: bool = True,
    ) -> int:
        return estimate_input_tokens(
            messages=messages,
            system_prompt=system_prompt,
            tools=tools,
            allow_images=allow_images,
        )

    def _estimate_tokens(
        self,
        messages: list[ConversationMessage],
        system_prompt: str,
        *,
        tools: list[ToolSpec] | None = None,
        allow_images: bool = True,
    ) -> int:
        return int(
            self._estimate_raw_tokens(
                messages,
                system_prompt,
                tools=tools,
                allow_images=allow_images,
            )
            * self._token_scale
        )

    async def prepare(
        self,
        messages: list[ConversationMessage],
        system_prompt: str,
        router: ThreeTierRouter | None = None,
        *,
        tools: list[ToolSpec] | None = None,
        allow_images: bool = True,
        allow_flash_summary: bool = True,
    ) -> tuple[list[ConversationMessage], CompactionResult]:
        """Prune old images + oversized tool results (0-token), then compact via V Flash only if still needed."""
        pruned_imgs = prune_old_images(messages, max_images=self._max_images)
        raw_before = self._estimate_raw_tokens(
            messages, system_prompt, tools=tools, allow_images=allow_images
        )
        tokens_before = int(raw_before * self._token_scale)

        if tokens_before <= self._trigger_tokens:
            return messages, CompactionResult(
                compacted=False,
                tokens_before=tokens_before,
                tokens_after=tokens_before,
                pruned_images=pruned_imgs,
                raw_tokens_before=raw_before,
                raw_tokens_after=raw_before,
            )

        # Stage-0 zero-token tool-result pruner (inspired by dsh-compaction-tool-result-pruner / dsh-spill-policy):
        # Keep head + tail of older oversized tool outputs before paying for an LLM summarization call.
        pruned_tools = self._prune_oversized_tool_outputs(
            messages, threshold_chars=4800, head_chars=2200, tail_chars=1000
        )
        if pruned_tools > 0:
            raw_after_prune = self._estimate_raw_tokens(
                messages, system_prompt, tools=tools, allow_images=allow_images
            )
            tokens_after_prune = int(raw_after_prune * self._token_scale)
            stage0_ceiling = max(self._target_tokens, int(self._trigger_tokens * 0.88))
            if tokens_after_prune <= stage0_ceiling:
                return messages, CompactionResult(
                    compacted=False,
                    tokens_before=tokens_before,
                    tokens_after=tokens_after_prune,
                    pruned_images=pruned_imgs,
                    pruned_tool_outputs=pruned_tools,
                    raw_tokens_before=raw_before,
                    raw_tokens_after=raw_after_prune,
                )

        pinned_prefix = []
        idx = 0
        while idx < len(messages) and messages[idx].pinned:
            pinned_prefix.append(messages[idx])
            idx += 1

        split_idx = find_safe_split_index(messages, min_keep_tail=6)
        if split_idx <= idx:
            # Nothing safe to compact; truncate overly long tool outputs in-place as emergency guard
            self._emergency_trim_tool_outputs(messages[idx:])
            raw_after = self._estimate_raw_tokens(
                messages, system_prompt, tools=tools, allow_images=allow_images
            )
            after = int(raw_after * self._token_scale)
            return messages, CompactionResult(
                compacted=True,
                tokens_before=tokens_before,
                tokens_after=after,
                dropped_messages=0,
                pruned_images=pruned_imgs,
                pruned_tool_outputs=pruned_tools,
                raw_tokens_before=raw_before,
                raw_tokens_after=raw_after,
            )

        middle = messages[idx:split_idx]
        tail = messages[split_idx:]

        transcript = self._render_transcript(middle)
        if (
            router is not None
            and allow_flash_summary
            and (tokens_before - self._target_tokens) >= 12_000
        ):
            try:
                summary_text = await router.offload_flash(
                    instruction=(
                        "Tóm tắt ngắn gọn tiến độ các bước đã chạy của AI Agent để tiếp tục nhiệm vụ "
                        "mà không làm mất thông tin quan trọng. Bắt buộc giữ nguyên: "
                        "(1) các file/đường dẫn đã đọc hoặc đã tạo trong /app/output, "
                        "(2) các sự kiện/dữ liệu quan trọng đã tìm thấy, "
                        "(3) lỗi đã gặp và cách khắc phục, "
                        "(4) việc còn lại cần hoàn thành."
                    ),
                    content=transcript,
                    max_tokens=1200,
                )
            except Exception as exc:
                logger.warning("V Flash compaction failed (%s); falling back to deterministic digest.", exc)
                summary_text = self._deterministic_digest(middle)
        else:
            summary_text = self._deterministic_digest(middle)

        summary_msg = ConversationMessage(
            role="user",
            content=f"[TÓM TẮT NGỮ CẢNH CÁC BƯỚC TRƯỚC ({len(middle)} messages đã nén)]\n{summary_text}",
        )

        new_messages = [*pinned_prefix, summary_msg, *tail]
        raw_after = self._estimate_raw_tokens(
            new_messages, system_prompt, tools=tools, allow_images=allow_images
        )
        tokens_after = int(raw_after * self._token_scale)
        if tokens_after > self._trigger_tokens:
            self._emergency_trim_tool_outputs(tail)
            raw_after = self._estimate_raw_tokens(
                new_messages, system_prompt, tools=tools, allow_images=allow_images
            )
            tokens_after = int(raw_after * self._token_scale)

        return new_messages, CompactionResult(
            compacted=True,
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            dropped_messages=len(middle),
            pruned_images=pruned_imgs,
            pruned_tool_outputs=pruned_tools,
            raw_tokens_before=raw_before,
            raw_tokens_after=raw_after,
        )

    @staticmethod
    def _render_transcript(messages: list[ConversationMessage]) -> str:
        lines: list[str] = []
        for m in messages:
            if m.role == "assistant":
                if m.content:
                    lines.append(f"ASSISTANT: {m.content[:1500]}")
                for tc in m.tool_calls:
                    args_str = tc.raw_arguments or json.dumps(tc.arguments, ensure_ascii=False)
                    lines.append(f"TOOL_CALL {tc.name}({args_str[:500]})")
            elif m.role == "tool":
                lines.append(f"TOOL_RESULT[{m.tool_name or m.tool_call_id}]: {m.content[:1500]}")
            else:
                lines.append(f"{m.role.upper()}: {m.content[:1000]}")
        return "\n".join(lines)

    @staticmethod
    def _deterministic_digest(messages: list[ConversationMessage]) -> str:
        output_paths: list[str] = []
        seen_outputs: set[str] = set()
        errors: list[str] = []
        data_snippets: list[str] = []
        actions: list[str] = []

        path_re = re.compile(r"(?:/app/output/[^\s\"'`,;)\]]+|(?<![/\w])output/[^\s\"'`,;)\]]+)")
        err_re = re.compile(
            r"(?:error|exception|traceback|failed|fail\b|uncertain|lỗi|không hợp lệ|bị chặn|chưa|thiếu)",
            re.IGNORECASE,
        )
        num_json_re = re.compile(r"(?:\{.*:|\[.*\]|\d[\d.,]*\s*(?:đ|vnd|%|sp|đơn)?)", re.IGNORECASE)

        def _note_outputs(text: str) -> None:
            for match in path_re.findall(text):
                cleaned = match.rstrip(".:")
                if cleaned and cleaned not in seen_outputs:
                    seen_outputs.add(cleaned)
                    output_paths.append(cleaned)

        for m in messages:
            content = m.content or ""
            _note_outputs(content)
            if m.role == "assistant" and m.tool_calls:
                names = ", ".join(tc.name for tc in m.tool_calls)
                actions.append(f"- Gọi tool: {names}")
                for tc in m.tool_calls:
                    args_str = tc.raw_arguments or json.dumps(tc.arguments, ensure_ascii=False, default=str)
                    _note_outputs(args_str)
                    if tc.name in ("write_file", "edit_file", "verify_artifact"):
                        p = str(tc.arguments.get("path") or "").strip()
                        if p and p not in seen_outputs and "output" in p.lower():
                            seen_outputs.add(p)
                            output_paths.append(p)
            elif m.role == "tool":
                tname = m.tool_name or "tool"
                lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
                first_line = lines[0][:160] if lines else "(rỗng)"
                actions.append(f"  -> {tname}: {first_line}")

                for ln in lines:
                    if err_re.search(ln):
                        err_entry = f"- [{tname}] {ln[:180]}"
                        if err_entry not in errors:
                            errors.append(err_entry)
                        break

                picked = 0
                for ln in lines:
                    if picked >= 2:
                        break
                    if (
                        "{" in ln
                        or "|" in ln
                        or "\t" in ln
                        or (num_json_re.search(ln) and any(ch.isdigit() for ch in ln))
                    ):
                        snippet = f"- [{tname}] {ln[:180]}"
                        if snippet not in data_snippets:
                            data_snippets.append(snippet)
                            picked += 1

        sections: list[str] = []
        if output_paths:
            sections.append("Tệp đầu ra đã ghi/xác minh:\n" + "\n".join(f"- {p}" for p in output_paths[-12:]))
        if data_snippets:
            sections.append("Dữ liệu/số liệu/JSON gần đây:\n" + "\n".join(data_snippets[-8:]))
        if errors:
            sections.append("Lỗi/ràng buộc cần lưu ý:\n" + "\n".join(errors[-6:]))
        if actions:
            sections.append("Diễn biến công cụ:\n" + "\n".join(actions[-12:]))

        digest = "\n\n".join(sections).strip()
        if not digest:
            return "(Không có bước công cụ nào trong đoạn đã nén)"
        if len(digest) > 2400:
            digest = digest[:2385].rstrip() + "\n[...đã rút gọn]"
        return digest

    @staticmethod
    def _prune_oversized_tool_outputs(
        messages: list[ConversationMessage],
        *,
        threshold_chars: int = 4800,
        head_chars: int = 2200,
        tail_chars: int = 1000,
        keep_recent_messages: int = 4,
    ) -> int:
        """Trim older oversized tool outputs in-place keeping head + tail (0 LLM tokens)."""
        if len(messages) <= keep_recent_messages:
            return 0
        pruned = 0
        for m in messages[:-keep_recent_messages]:
            if m.pinned or m.role != "tool" or not m.content:
                continue
            if len(m.content) > threshold_chars:
                omitted = len(m.content) - (head_chars + tail_chars)
                m.content = (
                    m.content[:head_chars]
                    + f"\n\n[... đã cắt {omitted} ký tự ở giữa để giữ phần đầu/đuôi tiết kiệm context ...]\n\n"
                    + m.content[-tail_chars:]
                )
                pruned += 1
        return pruned

    @staticmethod
    def _emergency_trim_tool_outputs(messages: list[ConversationMessage], cap: int = 2000) -> None:
        head = max(400, int(cap * 0.65))
        tail = max(200, cap - head)
        for m in messages[:-2]:
            if not m.pinned and m.role == "tool" and len(m.content) > cap:
                m.content = (
                    m.content[:head]
                    + "\n[... trimmed during emergency 64K compaction ...]\n"
                    + m.content[-tail:]
                )
