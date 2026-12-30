"""BuilderAgentLoop v0.2: deterministic multi-step orchestration with Pinned TaskContract & TwoStageVerifier."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openai import RateLimitError

from vnpt_harness.config import HarnessConfig, parse_optional_positive_int
from vnpt_harness.core.context import ContextAndImagePruner
from vnpt_harness.core.guards import StuckLoopDetector, TimeBudgetGuard
from vnpt_harness.core.plan_state import TaskContract
from vnpt_harness.core.probe import EnvironmentInfo, probe_environment
from vnpt_harness.core.verifier import TwoStageVerifier, instruction_requires_output
from vnpt_harness.llm.router import RoutingContext, ThreeTierRouter
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.types import ConversationMessage, ToolResult

logger = logging.getLogger(__name__)


@dataclass
class RunReport:
    """Complete telemetry report for a single task execution."""

    task: str
    success_exit: bool
    final_message: str
    turns: int
    tool_calls: int
    elapsed_seconds: float
    token_summary: dict[str, Any]
    compactions: int = 0
    pro_escalations: int = 0
    critic_rejections: int = 0
    semantic_stalls: int = 0
    stop_reason: str = "completed"
    verification_status: str = "verified_pass"
    missing_evidence_reasons: list[str] = field(default_factory=list)
    trace_path: str | None = None
    env_info: dict[str, Any] = field(default_factory=dict)


def _is_complex_task(task: str, env: EnvironmentInfo) -> bool:
    """Option A Turn-1 V Pro Planning trigger: activates on multi-modal, multi-file, UI, or dense rules."""
    lower = task.lower()
    if len(task) >= 240:
        return True
    signals = 0
    if any(k in lower for k in ("pdf", "docx", "xlsx", "excel", "pptx", "ảnh", "hình ảnh", "biểu đồ", "scan", "image")):
        signals += 2
    if any(k in lower for k in ("web", "trình duyệt", "form", "đăng nhập", "http://", "localhost")) or env.listening_ports:
        signals += 2
    if any(k in lower for k in ("giao diện", "desktop", "cửa sổ", "libreoffice", "gimp", "gui")) or env.has_display:
        signals += 2
    if any(k in lower for k in ("đối chiếu", "kết hợp", "sửa lỗi", "debug", "làm tròn", "sắp xếp", "lọc")):
        signals += 1
    if len(env.top_level_files) >= 3:
        signals += 1
    return signals >= 2


class BuilderAgentLoop:
    """Main deterministic agent loop combining 3-tier routing, Pinned TaskContract, 64K pruning, and TwoStageVerifier."""

    def __init__(
        self,
        *,
        config: HarnessConfig,
        router: ThreeTierRouter,
        tools: ToolRegistry,
        system_prompt: str,
        contract: TaskContract | None = None,
        trace_file: Path | None = None,
        remote_stage_a_checker: Any | None = None,
        remote_snapshot_restorer: Any | None = None,
        agent_version: str = "0.6.0",
        probe_diagnostics: dict[str, Any] | None = None,
        state=None,
        action_ledger: Any | None = None,
    ) -> None:
        self._state = state
        self._action_ledger = action_ledger
        self._config = config
        self._router = router
        self._tools = tools
        self._system_prompt = system_prompt
        self._contract = contract if contract is not None else TaskContract()
        self._trace_file = trace_file
        self._remote_stage_a_checker = remote_stage_a_checker
        self._remote_snapshot_restorer = remote_snapshot_restorer
        self._agent_version = agent_version
        self._probe_diagnostics = probe_diagnostics or {}
        trigger_tokens = config.compaction_trigger_tokens
        if trigger_tokens is None:
            trigger_tokens = parse_optional_positive_int("VNPT_COMPACTION_TRIGGER_TOKENS")
        target_tokens = config.compaction_target_tokens
        if target_tokens is None:
            target_tokens = parse_optional_positive_int("VNPT_COMPACTION_TARGET_TOKENS")
        self._pruner = ContextAndImagePruner(
            context_window=config.orchestrator_context_window,
            trigger_ratio=config.compaction_trigger_ratio,
            target_ratio=config.compaction_target_ratio,
            trigger_tokens=trigger_tokens,
            target_tokens=target_tokens,
            max_images=config.max_images_in_context,
        )

    def _effective_system_prompt(self) -> str:
        """Dynamically attach the latest pinned TaskContract to the system prompt (0 history bloat, survives 64K compaction)."""
        pinned = self._contract.to_pinned_block()
        if not pinned:
            return self._system_prompt
        return f"{self._system_prompt}\n\n{pinned}"

    async def run(
        self, task: str, *, env_info: EnvironmentInfo | None = None, started: float | None = None
    ) -> RunReport:
        start_wall = time.monotonic() if started is None else started
        state = self._state
        env = env_info or probe_environment(
            self._config.cwd,
            computer_use_linux_bin=self._config.computer_use_linux_bin,
        )

        time_guard = TimeBudgetGuard(
            started=start_wall,
            total_seconds=self._config.task_timeout_seconds,
            warn_at_seconds=self._config.warn_at_seconds,
            wrapup_at_seconds=self._config.wrapup_at_seconds,
        )
        stuck_detector = StuckLoopDetector()
        verifier = TwoStageVerifier(
            cwd=self._config.cwd,
            task_text=task,
            contract=self._contract,
            router=self._router,
            enable_critic=self._config.enable_critic,
            max_critic_cycles=self._config.max_critic_cycles,
            remote_stage_a_checker=self._remote_stage_a_checker,
            remote_snapshot_restorer=self._remote_snapshot_restorer,
            gui_record_issue=state.gui_ledger.issue if state and state.gui_ledger else None,
            action_ledger=self._action_ledger,
        )

        # Pinned Turn-0 task + environment summary (never dropped during compaction)
        initial_content = f"{env.to_prompt_block()}\n\n[YÊU CẦU NHIỆM VỤ]\n{task}"
        if state:
            initial_content += "\n" + state.inventory
        messages: list[ConversationMessage] = [
            ConversationMessage(role="user", content=initial_content, pinned=True)
        ]

        is_complex = _is_complex_task(task, env)
        tool_specs = self._tools.list_specs()
        is_gui_task = bool(env.has_display) or any(s.name == "desktop_gui" for s in tool_specs)
        _gui_tool = getattr(self._tools, "_local", {}).get("desktop_gui")
        gui_mode = str(getattr(_gui_tool, "_mode", "") or "")

        turn = 0
        tool_call_total = 0
        compactions = 0
        pro_escalations = 0
        truncation_count = 0
        advisor_calls = 0
        escalate_next = False
        critic_failed_next = False
        semantic_stall_next = False
        has_complex_image = False
        final_text = ""
        stop_reason = "completed"
        last_verification_status = "missing_evidence"
        last_missing_reasons: list[str] = []
        expected_files, needs_output = instruction_requires_output(task)
        gui_calls = 0
        gui_zoom_calls = 0
        gui_stall_escalations = 0
        first_output_saved_s: float | None = None
        first_mutation_s: float | None = None
        first_readback_s: float | None = None
        tool_elapsed_s: float = 0.0
        _gw_tel = getattr(getattr(self._router, "_gateway", None), "telemetry", None)

        def _is_gui_zoom_call(tool_name: str, tool_args: dict[str, Any]) -> bool:
            if tool_name != "desktop_gui":
                return False
            action = str(tool_args.get("action", "")).strip().lower()
            if action == "zoom_region":
                return True
            if action == "batch" and isinstance(tool_args.get("actions"), list):
                return any(
                    isinstance(a, dict) and str(a.get("action", "")).strip().lower() == "zoom_region"
                    for a in tool_args["actions"]
                )
            return False

        def _is_output_artifact_path(path_val: Any) -> bool:
            norm = str(path_val or "").strip().replace("\\", "/")
            return norm.startswith(("/app/output/", "output/")) or norm in ("/app/output", "output") or "/output/" in norm

        def _note_first_output(tool_name: str, tool_args: dict[str, Any], is_error: bool) -> None:
            nonlocal first_output_saved_s
            if first_output_saved_s is not None or is_error:
                return
            if tool_name == "verify_artifact" or (
                tool_name == "write_file" and _is_output_artifact_path(tool_args.get("path"))
            ):
                first_output_saved_s = round(time.monotonic() - start_wall, 2)

        self._write_trace(
            {
                "event": "run_start",
                "version": self._agent_version,
                "task": task,
                "is_complex_turn1": is_complex,
                "probe": self._probe_diagnostics,
                "env": {
                    "cwd": env.cwd,
                    "has_display": env.has_display,
                    "listening_ports": env.listening_ports,
                    "tools_registered": [s.name for s in tool_specs],
                },
            }
        )

        async def check_finish():
            outcome = await verifier.verify_before_finish(
                in_wrapup=time_guard.in_wrapup, current_turn=turn,
                deadline_monotonic=time_guard.deadline_monotonic,
            )
            self._write_trace({
                "event": "two_stage_verifier", "turn": turn, "stage": outcome.stage,
                "verification_status": outcome.verification_status,
                "passed": outcome.passed, "used_critic": outcome.used_critic, "defects": outcome.defects,
            })
            return outcome

        while turn < self._config.max_turns:
            if time_guard.is_expired:
                stop_reason = "timeout"
                logger.warning("Time budget expired at turn %d (%.1fs)", turn, time_guard.elapsed)
                break

            turn += 1
            eff_system = self._effective_system_prompt()
            if state:
                eff_system += state.hint()
                if state.guard.phase(time_guard.remaining) in ("verify", "final") and expected_files:
                    shortfall = sorted(set(expected_files) - state.checked)
                    if shortfall:
                        messages.append(ConversationMessage(role="user", content=(
                            f"[Còn {int(time_guard.remaining)} giây] Ưu tiên tiếp theo là {shortfall}. "
                            "Tổng hợp từ bản ghi đã xác minh và lưu ngay trước khi tiếp tục thao tác. "
                            "Gọi write_file hoặc python_exec, rồi verify_artifact trong cùng lượt khi hoàn tất. "
                            "Nếu còn thiếu chứng cứ, chỉ đọc đúng thông tin đó. Không đoán kết quả hoặc báo hoàn tất sai.")))
            turns_left = self._config.max_turns - turn + 1
            if turns_left <= 10 or time_guard.remaining <= time_guard.finish_reserve:
                eff_system += (
                    f"\nCòn {turns_left} lượt và {int(time_guard.remaining)} giây, tính cả lượt này. "
                    "Ưu tiên hoàn tất đầu ra ngay, đọc lại, đối chiếu và kết thúc. Dùng dữ liệu đã thu thập, "
                    "chỉ đọc thêm vùng hoặc trang cụ thể còn thiếu. Không lặp giao dịch đã lưu."
                )
            if not verifier.post_mutation_readback_verified:
                eff_system += "\n" + verifier.readback_hint()
            if gui_calls >= 6 and needs_output:
                eff_system += (
                    f"\nĐã dùng {gui_calls} thao tác GUI. Đề yêu cầu tệp {', '.join(expected_files) or '/app/output'}. "
                    "Lưu ngay các kết quả đã xác minh, cập nhật cùng tệp khi có dữ liệu mới. "
                    "Không bịa dữ liệu thiếu. Đừng để hết giờ khi vẫn đang xem GUI. "
                    "Gộp thao tác đã rõ tọa độ, chỉ kiểm tra lại các mục còn thiếu và xác minh tệp cuối."
                )

            # 1. Prune old images & compact context if nearing 64K window
            allow_images = bool(getattr(getattr(self._router, "_gateway", None), "allow_image_attachments", True))
            messages, compact_res = await self._pruner.prepare(
                messages,
                eff_system,
                router=self._router if time_guard.remaining > 120.0 else None,
                tools=tool_specs,
                allow_images=allow_images,
            )
            if compact_res.compacted:
                compactions += 1
                self._write_trace(
                    {
                        "event": "compaction",
                        "turn": turn,
                        "tokens_before": compact_res.tokens_before,
                        "tokens_after": compact_res.tokens_after,
                        "raw_tokens_before": compact_res.raw_tokens_before,
                        "raw_tokens_after": compact_res.raw_tokens_after,
                        "token_scale": round(self._pruner.token_scale, 4),
                        "dropped_messages": compact_res.dropped_messages,
                        "pruned_images": compact_res.pruned_images,
                    }
                )

            # 2. Time budget nudge + 2-level end-of-budget turn warnings (T-2, T-1)
            nudge = time_guard.check_nudge()
            if nudge:
                messages.append(ConversationMessage(role="user", content=nudge))
            if self._config.max_turns >= 5 and turn == self._config.max_turns - 2:
                messages.append(
                    ConversationMessage(
                        role="user",
                        content=(
                            f"⚠️ CẢNH BÁO NGÂN SÁCH (T-2 / còn 2 lượt trước trần {self._config.max_turns}): "
                            "KHÔNG mở rộng đọc hàng loạt tài liệu mới. Chỉ được phép đọc kiểm chứng nhẹ/readback "
                            "và phải chuyển ngay sang thao tác ghi chính + chuẩn bị xuất `/app/output/`."
                        ),
                    )
                )
            elif self._config.max_turns >= 3 and turn == self._config.max_turns - 1:
                messages.append(
                    ConversationMessage(
                        role="user",
                        content=(
                            f"🚨 CẢNH BÁO KHẨN (T-1 / LƯỢT CUỐI TRƯỚC TRẦN {self._config.max_turns}): "
                            "Các công cụ đọc tài liệu/ảnh đã BỊ KHÓA! "
                            "Hãy thực hiện ngay mutation/readback nếu thiếu, ghi đầy đủ tệp `/app/output/*` và chạy `verify_artifact`!"
                        ),
                    )
                )

            # 3. Select model tier & call gateway
            request_deadline = time_guard.deadline_monotonic
            if state:
                allowance = state.guard.request_budget(time_guard.remaining)
                if allowance < 5:
                    stop_reason = "timeout"
                    break
                request_deadline = min(request_deadline, time.monotonic()+allowance)
            if critic_failed_next or time_guard.in_wrapup:
                step_phase = "verify"
            elif turn <= 1:
                step_phase = "plan"
            elif verifier.mutation_count > 0 or first_output_saved_s is not None:
                step_phase = "write"
            elif is_complex or is_gui_task or verifier.readback_count > 0:
                step_phase = "decide"
            else:
                step_phase = "explore"
            routing_ctx = RoutingContext(
                turn=turn,
                consecutive_errors=stuck_detector.consecutive_errors,
                escalate_to_pro=escalate_next,
                critic_failed=critic_failed_next,
                semantic_stall=semantic_stall_next,
                is_complex_planning=is_complex,
                has_complex_image=has_complex_image,
                is_wrapup=time_guard.in_wrapup,
                is_gui_task=is_gui_task,
                gui_mode=gui_mode,
                step_phase=step_phase,
                deadline_monotonic=request_deadline,
                task_deadline_monotonic=time_guard.deadline_monotonic,
            )
            escalate_next = False
            critic_failed_next = False
            semantic_stall_next = False
            has_complex_image = False

            call_started = time.monotonic()
            try:
                response = await self._router.complete_orchestrator(
                    messages=messages,
                    system_prompt=eff_system,
                    tools=tool_specs,
                    ctx=routing_ctx,
                )
            except RateLimitError:
                # A rejected model request is not grounds to replay a task with side effects.
                stop_reason = "rate_limit"
                last_verification_status = "missing_evidence"
                last_missing_reasons = ["Gateway 429 after in-task retries and fallback"]
                break
            except TimeoutError as exc:
                if state:
                    state.counters["decision_timeouts"] += 1
                    if state.guard.retry_decision(time_guard.remaining, time.monotonic() - call_started):
                        messages.append(ConversationMessage(role="user", content=(
                            "Hết hạn một lượt model. Gộp các bước CPU, hoàn tất và xác minh ngay. "
                            "Không lặp thao tác ghi. Đọc lại nếu chưa rõ trạng thái.")))
                        continue
                    stop_reason = "timeout"
                    break
                if time_guard.is_expired or time_guard.remaining <= 10.0 or "Quota wait" in str(exc):
                    stop_reason = "timeout"
                    logger.warning("LLM call hit task deadline at turn %d (%s); stopping cleanly.", turn, exc)
                    break
                raise
            # Count pacing, failed attempts and model fallback in the remaining-time forecast.
            call_ms = (time.monotonic() - call_started) * 1000
            time_guard.record_model_latency(call_ms)
            self._pruner.calibrate(compact_res.raw_tokens_after, response.usage.input_tokens)
            if state:
                state.guard.record(call_ms / 1000)
                state.guard.consecutive_timeouts = 0
            if response.tier.value == "pro" and turn > 1:
                pro_escalations += 1

            self._write_trace(
                {
                    "event": "llm_turn",
                    "turn": turn,
                    "tier": response.tier.value,
                    "model": response.model,
                    "input_tokens": response.usage.input_tokens,
                    "output_tokens": response.usage.output_tokens,
                    "est_input_tokens": compact_res.tokens_after,
                    "raw_est_input_tokens": compact_res.raw_tokens_after,
                    "token_scale": round(self._pruner.token_scale, 4),
                    "latency_ms": round(call_ms, 1),
                    "last_attempt_ms": round(response.latency_ms, 1),
                    "finish_reason": response.finish_reason,
                    "pro_circuit_open": bool(getattr(self._router, "pro_circuit_open", False)),
                    "tool_calls": [tc.name for tc in response.tool_calls],
                    "text_preview": response.text[:300],
                }
            )

            messages.append(
                ConversationMessage(
                    role="assistant",
                    content=response.text,
                    tool_calls=response.tool_calls,
                )
            )
            if response.text:
                final_text = response.text

            # 4. If no tool calls -> guard against truncated prose, else run TwoStageVerifier
            if not response.tool_calls:
                if response.finish_reason == "length" and not time_guard.is_expired:
                    truncation_count += 1
                    escalate_next = True
                    messages.append(
                        ConversationMessage(
                            role="user",
                            content=(
                                "[LỖI CẮT NGANG DO VƯỢT MAX_TOKENS (finish_reason=length)]: "
                                "Phản hồi vừa rồi quá dài nên bị cắt giữa chừng trước khi gọi công cụ. "
                                "Hãy trả lời thật ngắn gọn và gọi thẳng công cụ cần thiết; "
                                "TUYỆT ĐỐI KHÔNG in hoặc nhúng bảng dữ liệu/bảng mã khổng lồ vào văn bản."
                            ),
                        )
                    )
                    continue
                if not time_guard.is_expired:
                    ver_outcome = await check_finish()
                    last_verification_status = ver_outcome.verification_status
                    last_missing_reasons = list(ver_outcome.defects)
                    if not ver_outcome.passed:
                        if ver_outcome.should_retry:
                            messages.append(ConversationMessage(role="user", content=ver_outcome.feedback_prompt))
                            critic_failed_next = True
                            escalate_next = True
                            continue
                        stop_reason = "verification_incomplete"
                    else:
                        stop_reason = "completed"
                else:
                    last_verification_status = "missing_evidence"
                    last_missing_reasons = ["Task expired before verifier completed"]
                    stop_reason = "timeout"
                break

            # 5. Execute requested tool calls sequentially for deterministic side effects
            reflection_notes: list[str] = []
            truncated_turn = response.finish_reason == "length"
            in_t2_level = self._config.max_turns >= 5 and turn == self._config.max_turns - 2
            in_hard_wrapup = (
                (self._config.max_turns >= 3 and turn >= self._config.max_turns - 1)
                or time_guard.remaining <= 25.0
            )
            in_soft_wrapup = time_guard.in_wrapup and not in_hard_wrapup
            turn_write_invalidated = False
            for tc in response.tool_calls:
                if time_guard.is_expired:
                    break
                tool_call_total += 1
                is_write_call = (
                    (tc.name == "biz_http" and str(tc.arguments.get("method", "GET")).upper() in {"POST", "PUT", "PATCH", "DELETE"})
                    or (tc.name == "b2b_orders" and str(tc.arguments.get("action", "")).lower() in {"commit", "execute", "apply"})
                    or (tc.name == "desktop_gui" and str(tc.arguments.get("action", "")).lower() in {"click", "double_click", "type", "key", "keys", "batch"})
                    or tc.name in ("write_file", "edit_file")
                )
                is_truncated_call = bool(tc.parse_error) or (
                    truncated_turn and not tc.arguments and tc.name in ("python_exec", "write_file", "bash", "edit_file")
                )
                blocked_reason = ""
                if turn_write_invalidated and is_write_call:
                    blocked_reason = (
                        "[HỦY GHI SAU LỖI CÙNG LƯỢT] Một thao tác ghi trước đó trong cùng lượt đã thất bại "
                        "hoặc bị chặn. Đọc lại trạng thái thực tế trước khi gửi thêm lệnh ghi."
                    )
                if not is_truncated_call and not blocked_reason:
                    if in_hard_wrapup:
                        if tc.name in ("inspect_document", "batch_vision_read", "view_image", "update_task_plan",
                                       "doc_index", "doc_search", "doc_preview", "doc_catalog", "doc_crop", "doc_table", "doc_ocr"):
                            blocked_reason = (
                                f"[KHÓA ĐỌC CUỐI VÒNG / HARD WRAP-UP] Công cụ `{tc.name}` bị khóa ở pha kết thúc. "
                                "Hãy thực hiện ngay thao tác ghi/readback (`biz_http`/`desktop_gui`/`python_exec`), "
                                "ghi tệp đầu ra (`write_file`) và chạy `verify_artifact`!"
                            )
                        elif tc.name == "read_file" and not str(tc.arguments.get("path", "")).startswith(("/app/output", "output/")):
                            blocked_reason = (
                                "[KHÓA ĐỌC CUỐI VÒNG / HARD WRAP-UP] Không được tiếp tục đọc tệp đầu vào (`/app/files/...`). "
                                "Hãy chốt ghi tệp đầu ra `/app/output/...` và gọi `verify_artifact` ngay."
                            )
                    elif in_soft_wrapup:
                        if tc.name in ("batch_vision_read", "doc_index", "doc_catalog", "doc_preview", "update_task_plan"):
                            blocked_reason = (
                                f"[KHÓA KHÁM PHÁ HÀNG LOẠT / WRAP-UP] Công cụ `{tc.name}` bị khóa ở pha chốt bài. "
                                "Chỉ được phép đọc kiểm chứng mục tiêu (`read_file`/`doc_ocr`/`doc_crop`/`doc_table`/`inspect_document`) "
                                "và phải chốt ghi `/app/output/...` + `verify_artifact` ngay!"
                            )
                    elif in_t2_level:
                        if tc.name in ("batch_vision_read", "doc_index", "doc_search", "doc_preview", "doc_catalog", "doc_crop", "doc_table", "doc_ocr") or (
                            tc.name == "inspect_document" and not str(tc.arguments.get("page_range") or "").strip()
                        ):
                            blocked_reason = (
                                f"[NGÂN SÁCH LƯỢT T-2] `{tc.name}` đọc toàn bộ bị chặn ở lượt T-2. "
                                "Chỉ được đọc kiểm chứng nhẹ / readback (`GET`/`verify_artifact`) hoặc chuyển ngay sang ghi kết quả."
                            )

                if (state and state.b2b_answer is not None and tc.name == "write_file"
                        and str(tc.arguments.get("path", "")).removeprefix("/app/") == "output/answer.json"):
                    from vnpt_harness.tools.b2b_orders import matches_answer

                    if not matches_answer(tc.arguments.get("content"), state.b2b_answer):
                        blocked_reason = (
                            "Tệp answer.json đã được ghi từ kế hoạch B2B đã đối chiếu. "
                            "Dùng verify_artifact để đọc lại tệp."
                        )
                if blocked_reason:
                    result = ToolResult(content=blocked_reason, is_error=True)
                elif is_truncated_call:
                    if truncated_turn or (
                        tc.parse_error and ("Unterminated" in tc.parse_error or "Expecting" in tc.parse_error)
                    ):
                        truncation_count += 1
                        escalate_next = True
                        err_text = (
                            "[LỖI CẮT NGANG DO VƯỢT MAX_TOKENS (finish_reason=length)]: "
                            f"JSON tham số cho `{tc.name}` bị cắt cụt do phản hồi quá dài ({tc.parse_error or 'tham số rỗng'}). "
                            "TUYỆT ĐỐI KHÔNG gõ tay bảng dữ liệu hoặc bảng mã lớn vào chuỗi code; "
                            "hãy viết script Python ngắn đọc và parse trực tiếp từ tệp PDF/CSV/TXT trên đĩa, "
                            "hoặc tách thành 2 bước nhỏ!"
                        )
                    else:
                        err_text = tc.parse_error or f"Tham số JSON cho `{tc.name}` không hợp lệ."
                    result = ToolResult(content=err_text, is_error=True)
                else:
                    req_budget = 75.0 if tc.name in ("batch_vision_read", "local_workflow", "b2b_orders") else self._config.bash_default_timeout_sec
                    max_sec = time_guard.clamp_tool_timeout(req_budget, safety_margin=5.0)
                    t_tool_start = time.monotonic()
                    try:
                        async with asyncio.timeout(min(max_sec, max(0, time_guard.remaining - 4))):
                            result = await self._tools.execute(
                                tc.name, tc.arguments, timeout_seconds=max_sec,
                            )
                    except TimeoutError:
                        result = ToolResult(
                            content="Tool timeout. Đọc lại trạng thái đích trước khi thử lại để tránh ghi trùng.",
                            is_error=True,
                        )
                    finally:
                        dt_tool = max(0.0, time.monotonic() - t_tool_start)
                        tool_elapsed_s += dt_tool
                        if _gw_tel is not None and hasattr(_gw_tel, "tool_s"):
                            _gw_tel.tool_s += dt_tool

                if is_write_call and result.is_error:
                    turn_write_invalidated = True
                prev_mut = verifier.mutation_count
                prev_rb = verifier.readback_count
                if state:
                    state.observe(tc.name, tc.arguments, result)
                    for name, params, sub in result.metadata.pop("steps", []):
                        _note_first_output(name, params, sub.is_error)
                        verifier.note_tool_execution(name, params, sub.content, sub.is_error, images=sub.images,
                                                     gui_view=sub.metadata.get("gui_view"))
                        state.observe(name, params, sub)
                _note_first_output(tc.name, tc.arguments, result.is_error)
                verifier.note_tool_execution(
                    "doc_crop" if result.metadata.get("recovered") and tc.name == "view_image" else tc.name,
                    tc.arguments,
                    result.content,
                    result.is_error,
                    images=result.images,
                    gui_view=result.metadata.get("gui_view"),
                )
                now_rel = round(time.monotonic() - start_wall, 2)
                if first_mutation_s is None and verifier.mutation_count > prev_mut:
                    first_mutation_s = now_rel
                    if _gw_tel is not None and hasattr(_gw_tel, "mark_milestone"):
                        _gw_tel.mark_milestone("first_mutation_s", now_rel)
                if first_readback_s is None and verifier.readback_count > prev_rb:
                    first_readback_s = now_rel
                    if _gw_tel is not None and hasattr(_gw_tel, "mark_milestone"):
                        _gw_tel.mark_milestone("first_readback_s", now_rel)
                if first_output_saved_s is not None and _gw_tel is not None and hasattr(_gw_tel, "mark_milestone"):
                    _gw_tel.mark_milestone("first_save_s", first_output_saved_s)
                if tc.name == "desktop_gui" and not result.is_error:
                    gui_calls += 1
                    if _is_gui_zoom_call(tc.name, tc.arguments):
                        gui_zoom_calls += 1
                stuck = stuck_detector.record(
                    tc.name,
                    tc.arguments,
                    result.is_error,
                    output_text=result.content,
                )

                if stuck.is_stuck:
                    if not is_gui_task or gui_stall_escalations < 2:
                        escalate_next = True
                        if stuck.is_semantic_stall:
                            semantic_stall_next = True
                        if is_gui_task:
                            gui_stall_escalations += 1
                    reflection_notes.append(stuck.reflection_prompt)
                    # Call non-executing V Pro Advisor (Chachamaru pattern, max 2/task, trigger_hash deduped)
                    if not state and advisor_calls < 2 and not time_guard.in_wrapup and hasattr(self._router, "advise_pro"):
                        advisor_calls += 1
                        situation = (
                            f"Lý do kẹt: {stuck.reason}\n"
                            f"Công cụ vừa gọi: {tc.name}({json.dumps(tc.arguments, ensure_ascii=False, default=str)[:300]})\n"
                            f"Kết quả/Lỗi gần nhất: {result.content[:600]}"
                        )
                        try:
                            adv = await self._router.advise_pro(
                                task_prompt=task,
                                situation=situation,
                                trigger_key=f"{stuck.reason}:{tc.name}:{result.content[:120]}",
                                deadline_monotonic=time_guard.deadline_monotonic,
                            )
                            if adv is not None:
                                reflection_notes.append(adv.to_prompt_block())
                                self._write_trace(
                                    {
                                        "event": "advisor_pro",
                                        "turn": turn,
                                        "decision": adv.decision,
                                        "summary": adv.summary,
                                        "instructions": adv.executor_instructions,
                                    }
                                )
                        except Exception as adv_exc:
                            logger.warning("Advisor call failed (%s); using reflection prompt only.", adv_exc)

                if result.images:
                    # Escalate to V Pro Vision on high-stakes inspection (view_image, scanned PDF, first 3 zoom_region)
                    # while letting fast V Swift Vision drive routine desktop_gui click/scroll/batch and repeated zoom turns.
                    if tc.name != "desktop_gui" or (
                        str(tc.arguments.get("action", "")).strip().lower() == "zoom_region"
                        and gui_zoom_calls <= 3
                    ):
                        has_complex_image = True

                messages.append(
                    ConversationMessage(
                        role="tool",
                        content=result.content,
                        tool_call_id=tc.id,
                        tool_name=tc.name,
                        images=result.images,
                    )
                )

                self._write_trace(
                    {
                        "event": "tool_result",
                        "remaining_seconds": round(time_guard.remaining, 1),
                        "pending_readback": sorted(verifier.pending_channels),
                        "turn": turn,
                        "tool": tc.name,
                        "is_error": result.is_error,
                        "images": len(result.images),
                        **{k: result.metadata[k] for k in ("gui_view", "gui_source_pixels", "gui_pixels", "gui_same")
                           if k in result.metadata},
                        "cache_hit": bool(result.metadata.get("cache_hit")),
                        "memory_hit": bool(result.metadata.get("memory_hit")),
                        "recovered": bool(result.metadata.get("recovered")),
                        "output_chars": len(result.content),
                        "output_preview": result.content[:300],
                    }
                )

            if (state and expected_files and state.checked.issuperset(expected_files)
                    and not verifier.pending_channels and not reflection_notes and not time_guard.is_expired
                    and time_guard.remaining > 10 and not result.is_error
                    and tc.name in ("verify_artifact", "local_workflow")):
                outcome = await check_finish()
                last_verification_status = outcome.verification_status
                last_missing_reasons = list(outcome.defects)
                if outcome.passed and outcome.verification_status == "verified_pass":
                    stop_reason = "completed"
                    final_text = "Đã kiểm tra và xác nhận đầu ra."
                    break
                state.checked.clear()
                if outcome.should_retry:
                    reflection_notes.append(outcome.feedback_prompt)
                    critic_failed_next = True
                else:
                    stop_reason = "verification_incomplete"
                    break
            if reflection_notes:
                messages.append(
                    ConversationMessage(role="user", content="\n".join(reflection_notes))
                )
        else:
            stop_reason = "max_turns"
            last_verification_status = "missing_evidence"
            last_missing_reasons = verifier.pending_evidence_issues(include_unread=True) or ["Reached max_turns before verified completion"]
            # A final tool call can complete a task without a separate text-only turn.
            if tool_call_total and time_guard.remaining >= 30 and response.tool_calls:
                outcome = await check_finish()
                if outcome.passed and outcome.verification_status == "verified_pass":
                    stop_reason = "completed"
                    last_verification_status = outcome.verification_status
                    last_missing_reasons = []
                elif outcome.defects:
                    last_missing_reasons = list(outcome.defects)

        if stop_reason in ("timeout", "max_turns"):
            last_verification_status = "missing_evidence"
            if not last_missing_reasons:
                last_missing_reasons = verifier.pending_evidence_issues(include_unread=True) or [f"Stopped with {stop_reason}"]

        if stop_reason in ("timeout", "max_turns", "verification_incomplete") and hasattr(
            verifier, "maybe_restore_verified_snapshot"
        ):
            try:
                restore_res = await verifier.maybe_restore_verified_snapshot()
                if isinstance(restore_res, dict):
                    self._write_trace({"event": "snapshot_guard", **restore_res})
            except Exception as exc:
                logger.warning("Verified snapshot restore hook failed (%s); continuing exit.", exc)

        elapsed = time.monotonic() - start_wall
        report = RunReport(
            task=task,
            success_exit=(stop_reason == "completed" and last_verification_status == "verified_pass"),
            final_message=final_text,
            turns=turn,
            tool_calls=tool_call_total,
            elapsed_seconds=round(elapsed, 2),
            token_summary=self._router.ledger.to_dict(),
            compactions=compactions,
            pro_escalations=pro_escalations,
            critic_rejections=verifier.critic_rejections,
            semantic_stalls=stuck_detector.semantic_stalls,
            stop_reason=stop_reason,
            verification_status=last_verification_status,
            missing_evidence_reasons=last_missing_reasons,
            trace_path=str(self._trace_file) if self._trace_file else None,
            env_info={"cwd": env.cwd, "has_display": env.has_display, "ports": env.listening_ports},
        )
        gw = getattr(self._router, "_gateway", None)
        tel = getattr(gw, "telemetry", None)
        gateway_telemetry = tel.summary() if tel is not None and hasattr(tel, "summary") else {}
        self._write_trace(
            {
                "event": "run_end",
                "report": {
                    "turns": report.turns,
                    "tool_calls": report.tool_calls,
                    "elapsed_seconds": report.elapsed_seconds,
                    "stop_reason": report.stop_reason,
                    "verification_status": report.verification_status,
                    "missing_evidence_reasons": report.missing_evidence_reasons,
                    "critic_rejections": report.critic_rejections,
                    "semantic_stalls": report.semantic_stalls,
                    "mutation_count": verifier.mutation_count,
                    "readback_count": verifier.readback_count,
                    "post_mutation_readback_verified": verifier.post_mutation_readback_verified,
                    "pro_fallback_count": len(getattr(self._router, "pro_fallbacks", [])),
                    "pro_fallbacks": getattr(self._router, "pro_fallbacks", []),
                    "first_output_saved_s": first_output_saved_s,
                    "first_mutation_s": first_mutation_s,
                    "first_readback_s": first_readback_s,
                    "tool_elapsed_s": round(tool_elapsed_s, 2),
                    "gateway_telemetry": gateway_telemetry,
                    "token_summary": report.token_summary,
                    "local_first": state.metrics() if state else {},
                    "action_ledger": (
                        self._action_ledger.snapshot_summary()
                        if self._action_ledger is not None and hasattr(self._action_ledger, "snapshot_summary")
                        else {}
                    ),
                },
            }
        )
        return report

    def _write_trace(self, record: dict[str, Any]) -> None:
        if not self._trace_file:
            return
        try:
            self._trace_file.parent.mkdir(parents=True, exist_ok=True)
            with self._trace_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass
