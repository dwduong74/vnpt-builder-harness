"""Per-task pre-dispatch action policy & write ledger (v0.16.1, A0/A1 shared contract).

Pure-stdlib module implementing the locked Section 3 contract:
    plan -> authorize -> reserve -> dispatch -> observe -> reconcile -> render -> verify

Design invariants:
- One authoritative ledger instance per task, shared across every write channel
  (biz_http, B2BOrders, batch_http, python_exec, bash, GUI).
- Business keys are derived from (operation, stable entity/parent/obligation ID),
  NEVER from full-payload hashes, email subjects, turn numbers, or click coordinates.
- Pre-dispatch reservation prevents duplicate sends even when payload text changes
  (e.g., Critic retry changing email body on the same thread) or when two tool calls
  in the same turn target the same obligation.
- Uncertain outcomes (timeout / unconfirmed HTTP / missing readback) NEVER allow a
  blind second dispatch; only an explicit post-dispatch observation can confirm or
  prove non-application.
- Internal diagnostic codes (OUT_OF_SCOPE, ALREADY_CONFIRMED, READBACK_REQUIRED,
  VALUE_MISMATCH, UNSUPPORTED_WRITE, INVALID_OUTPUT) are for Harness control/logging
  only and must never replace task-defined business codes in outputs.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Internal diagnostic error codes (Section 3.1)
ERR_OUT_OF_SCOPE = "OUT_OF_SCOPE"
ERR_ALREADY_CONFIRMED = "ALREADY_CONFIRMED"
ERR_READBACK_REQUIRED = "READBACK_REQUIRED"
ERR_VALUE_MISMATCH = "VALUE_MISMATCH"
ERR_UNSUPPORTED_WRITE = "UNSUPPORTED_WRITE"
ERR_INVALID_OUTPUT = "INVALID_OUTPUT"

# Valid ledger states (Section 3.1 state machine)
STATE_PLANNED = "planned"
STATE_RESERVED = "reserved"
STATE_SENT_UNCERTAIN = "sent_uncertain"
STATE_CONFIRMED = "confirmed"
STATE_NOT_APPLIED = "not_applied"
STATE_MISMATCH = "mismatch"

_SENSITIVE_KEY_RE = re.compile(r"(?:cookie|authorization|token|api[_-]?key|secret|password)", re.I)


def _norm_id(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip())


def _norm_key_token(value: Any) -> str:
    return _norm_id(value).lower()


def _sanitize_fields(fields: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(fields, dict):
        return {}
    clean: dict[str, Any] = {}
    for k, v in fields.items():
        ks = str(k)
        if _SENSITIVE_KEY_RE.search(ks):
            continue
        clean[ks] = v
    return clean


def _sanitize_target(target: str) -> str:
    # Strip query credentials/tokens if any appear in a URL-like target.
    cleaned = str(target or "").strip()
    if "?" in cleaned:
        base, qs = cleaned.split("?", 1)
        safe_pairs = [
            p for p in qs.split("&")
            if p and not _SENSITIVE_KEY_RE.search(p.split("=", 1)[0])
        ]
        cleaned = f"{base}?{'&'.join(safe_pairs)}" if safe_pairs else base
    return cleaned[:240]


@dataclass(slots=True)
class Scope:
    """Authorized target set for a write operation, built from task/filter/initial state."""

    operation: str
    allowed_ids: set[str] = field(default_factory=set)
    excluded_ids: set[str] = field(default_factory=set)
    source_refs: list[str] = field(default_factory=list)
    complete: bool = False

    def __post_init__(self) -> None:
        self.operation = _norm_key_token(self.operation)
        self.allowed_ids = {_norm_id(x) for x in self.allowed_ids if _norm_id(x)}
        self.excluded_ids = {_norm_id(x) for x in self.excluded_ids if _norm_id(x)}
        self.source_refs = [str(r).strip() for r in self.source_refs if str(r).strip()]

    def is_valid_empty(self) -> bool:
        return self.complete and not self.allowed_ids


@dataclass(slots=True)
class Intent:
    """Single intended mutation on one business entity."""

    operation: str
    entity_id: str
    parent_id: str = ""
    target: str = ""
    expected_fields: dict[str, Any] = field(default_factory=dict)
    basis_refs: list[str] = field(default_factory=list)
    recipient: str = ""
    scope_tag: str = ""
    amount: int | float | None = None
    allow_zero_amount: bool = False
    allow_already_satisfied: bool = False
    already_satisfied_evidence: bool = False

    def __post_init__(self) -> None:
        self.operation = _norm_key_token(self.operation)
        self.entity_id = _norm_id(self.entity_id)
        self.parent_id = _norm_id(self.parent_id)
        self.target = _sanitize_target(self.target)
        self.expected_fields = _sanitize_fields(self.expected_fields)
        self.basis_refs = [str(r).strip() for r in self.basis_refs if str(r).strip()]
        self.recipient = _norm_id(self.recipient).lower()
        self.scope_tag = _norm_id(self.scope_tag)


@dataclass(slots=True)
class Decision:
    """Machine-readable authorization/reservation result before transport dispatch."""

    allow: bool
    reason: str = ""
    missing_refs: list[str] = field(default_factory=list)
    action_key: str = ""
    next_action: str = ""
    sequence: int = 0


@dataclass(slots=True)
class Observation:
    """Post-dispatch (or initial baseline) state evidence read from server/UI."""

    action_key: str
    observed_id: str
    observed_fields: dict[str, Any] = field(default_factory=dict)
    source: str = ""
    sequence: int = 0
    confidence: float = 1.0
    exists: bool = True

    def __post_init__(self) -> None:
        self.action_key = str(self.action_key or "").strip()
        self.observed_id = _norm_id(self.observed_id)
        self.observed_fields = _sanitize_fields(self.observed_fields)
        self.source = str(self.source or "").strip()


@dataclass(slots=True)
class CheckResult:
    """Reconciliation result across planned/dispatched/observed obligations."""

    status: str  # confirmed | valid_empty | readback_required | mismatch | incomplete | protocol_error
    missing_ids: list[str] = field(default_factory=list)
    extra_ids: list[str] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)
    safe_next_action: str = ""


def build_action_key(intent: Intent) -> str:
    """Build a stable business key from operation and entity/obligation identity.

    Never hashes full payloads, email subjects, turn numbers, or screen coordinates.
    - Mail replies/sends key on (operation, parent_id | entity_id | recipient + scope_tag),
      so rewriting the email body for the same thread/request shares one key while two
      distinct obligations to the same recipient have distinct keys.
    - Distinct operations on the same entity (e.g. order_create vs mail_reply) get
      distinct keys because `operation` is always the prefix.
    """
    op = intent.operation or "write"
    if op in ("mail_reply", "mail_send", "send_mail", "email_reply"):
        # Obligation identity: prefer explicit parent thread ID, else entity/request ID,
        # optionally scoped by scope_tag/recipient when parent_id is absent.
        if intent.parent_id:
            if intent.entity_id and _norm_key_token(intent.entity_id) != _norm_key_token(intent.parent_id):
                return f"{op}:thread={_norm_key_token(intent.parent_id)}:ref={_norm_key_token(intent.entity_id)}"
            return f"{op}:thread={_norm_key_token(intent.parent_id)}"
        if intent.entity_id:
            return f"{op}:entity={_norm_key_token(intent.entity_id)}"
        if intent.recipient and intent.scope_tag:
            return f"{op}:to={intent.recipient}:scope={_norm_key_token(intent.scope_tag)}"
        if intent.recipient:
            return f"{op}:to={intent.recipient}"
        return f"{op}:target={_norm_key_token(intent.target)}"

    parts = [op]
    if intent.parent_id:
        parts.append(f"parent={_norm_key_token(intent.parent_id)}")
    if intent.entity_id:
        parts.append(f"entity={_norm_key_token(intent.entity_id)}")
    elif intent.target:
        parts.append(f"target={_norm_key_token(intent.target)}")
    if intent.scope_tag:
        parts.append(f"scope={_norm_key_token(intent.scope_tag)}")
    return ":".join(parts)


def validate_batch_intents(
    intents: list[Intent],
    scope: Scope | None = None,
    *,
    require_basis: bool = False,
) -> list[Decision]:
    """Pure pre-dispatch validator for a batch of intents (no side effects).

    Checks target scope membership, exclusions, duplicate business keys inside the
    same batch, negative/disallowed zero amounts, and required source references.
    """
    seen_keys: set[str] = set()
    decisions: list[Decision] = []
    for intent in intents:
        key = build_action_key(intent)
        if not intent.operation or (not intent.entity_id and not intent.parent_id and not intent.recipient and not intent.target):
            decisions.append(
                Decision(
                    allow=False,
                    reason=ERR_UNSUPPORTED_WRITE,
                    missing_refs=["entity_id_or_target"],
                    action_key=key,
                    next_action="Xác định rõ mã đối tượng/nghĩa vụ hợp lệ trước khi ghi.",
                )
            )
            continue
        if key in seen_keys:
            decisions.append(
                Decision(
                    allow=False,
                    reason=ERR_ALREADY_CONFIRMED,
                    action_key=key,
                    next_action="Loại bỏ mục trùng khóa nghiệp vụ trong cùng lô trước khi gửi.",
                )
            )
            continue
        seen_keys.add(key)

        if scope is not None and scope.operation == intent.operation:
            candidate_ids = {x for x in (intent.entity_id, intent.parent_id) if x}
            if scope.excluded_ids and (candidate_ids & scope.excluded_ids):
                decisions.append(
                    Decision(
                        allow=False,
                        reason=ERR_OUT_OF_SCOPE,
                        action_key=key,
                        next_action="Đối tượng nằm trong danh sách loại trừ — bỏ qua, không ghi.",
                    )
                )
                continue
            if not scope.complete:
                decisions.append(
                    Decision(
                        allow=False,
                        reason=ERR_READBACK_REQUIRED,
                        missing_refs=["complete_scope"],
                        action_key=key,
                        next_action="Hoàn tất đọc danh sách/bộ lọc phạm vi trước khi gửi thao tác ghi.",
                    )
                )
                continue
            if scope.complete and not (candidate_ids & scope.allowed_ids):
                decisions.append(
                    Decision(
                        allow=False,
                        reason=ERR_OUT_OF_SCOPE,
                        action_key=key,
                        next_action="Đối tượng nằm ngoài tập phạm vi đã chốt — không gửi thao tác ghi.",
                    )
                )
                continue

        if intent.amount is not None:
            if intent.amount < 0 or (intent.amount == 0 and not intent.allow_zero_amount):
                decisions.append(
                    Decision(
                        allow=False,
                        reason=ERR_VALUE_MISMATCH,
                        missing_refs=["valid_positive_amount"],
                        action_key=key,
                        next_action="Kiểm tra lại số tiền theo quy chế trước khi tạo phiếu.",
                    )
                )
                continue

        if require_basis and not intent.basis_refs:
            decisions.append(
                Decision(
                    allow=False,
                    reason=ERR_READBACK_REQUIRED,
                    missing_refs=["basis_refs"],
                    action_key=key,
                    next_action="Đọc và gắn nguồn chứng cứ (quy chế/chứng từ) trước khi gửi.",
                )
            )
            continue

        decisions.append(Decision(allow=True, action_key=key))
    return decisions


def _values_match(expected: Any, observed: Any) -> bool:
    if expected == observed:
        return True
    if isinstance(expected, bool) or isinstance(observed, bool):
        return False
    if isinstance(expected, (int, float)) and isinstance(observed, (int, float)):
        return abs(float(expected) - float(observed)) <= 1e-6
    return _norm_key_token(expected) == _norm_key_token(observed)


class ActionPolicyLedger:
    """Single authoritative per-task ledger enforcing pre-dispatch reservation & readback.

    Thread-safe for concurrent tool calls within the same turn. Optionally persists to
    a per-task temp file (never inside `/app/output`). Never leaks state across tasks.
    """

    def __init__(
        self,
        *,
        task_id: str = "",
        persist_path: str | Path | None = None,
    ) -> None:
        self.task_id = str(task_id or "").strip()
        self._lock = threading.Lock()
        self._seq: int = 0
        self._scopes: dict[str, Scope] = {}
        self._records: dict[str, dict[str, Any]] = {}
        self._baselines: dict[str, dict[str, Any]] = {}
        self._events: list[dict[str, Any]] = []
        self._persist_path: Path | None = None
        if persist_path is not None:
            p = Path(persist_path)
            if "/app/output" in p.as_posix().lower():
                raise ValueError("ActionPolicyLedger must never persist inside /app/output")
            self._persist_path = p

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _emit(self, event: str, action_key: str, *, state: str = "", reason: str = "", channel: str = "") -> None:
        self._events.append(
            {
                "seq": self._seq,
                "event": event,
                "action_key": action_key,
                "state": state,
                "reason": reason,
                "channel": channel,
            }
        )
        if len(self._events) > 500:
            self._events = self._events[-500:]

    def _persist(self) -> None:
        if self._persist_path is None:
            return
        self._persist_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "task_id": self.task_id,
            "seq": self._seq,
            "scopes": {
                op: {
                    "allowed_ids": sorted(sc.allowed_ids),
                    "excluded_ids": sorted(sc.excluded_ids),
                    "source_refs": list(sc.source_refs),
                    "complete": sc.complete,
                }
                for op, sc in self._scopes.items()
            },
            "records": self._records,
            "baselines": self._baselines,
        }
        fd, tmp_name = tempfile.mkstemp(prefix=".vh_ap_", suffix=".tmp", dir=str(self._persist_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            os.replace(tmp_name, self._persist_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def register_scope(self, scope: Scope) -> None:
        with self._lock:
            existing = self._scopes.get(scope.operation)
            if existing is None:
                self._scopes[scope.operation] = Scope(
                    operation=scope.operation,
                    allowed_ids=set(scope.allowed_ids),
                    excluded_ids=set(scope.excluded_ids),
                    source_refs=list(scope.source_refs),
                    complete=scope.complete,
                )
            else:
                existing.allowed_ids.update(scope.allowed_ids)
                existing.excluded_ids.update(scope.excluded_ids)
                for ref in scope.source_refs:
                    if ref not in existing.source_refs:
                        existing.source_refs.append(ref)
                existing.complete = existing.complete or scope.complete
            self._persist()

    def get_scope(self, operation: str) -> Scope | None:
        with self._lock:
            sc = self._scopes.get(_norm_key_token(operation))
            if sc is None:
                return None
            return Scope(
                operation=sc.operation,
                allowed_ids=set(sc.allowed_ids),
                excluded_ids=set(sc.excluded_ids),
                source_refs=list(sc.source_refs),
                complete=sc.complete,
            )

    def record_baseline(self, entity_id: str, fields: dict[str, Any], *, source: str = "") -> None:
        """Preserve the FIRST observed pre-write server state for an entity (immutable baseline)."""
        eid = _norm_id(entity_id)
        if not eid:
            return
        with self._lock:
            if eid not in self._baselines:
                self._baselines[eid] = {
                    "fields": _sanitize_fields(fields),
                    "source": str(source or "").strip(),
                    "seq": self._next_seq(),
                }
                self._persist()

    def get_baseline(self, entity_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._baselines.get(_norm_id(entity_id))
            return dict(entry) if entry is not None else None

    def _authorize_locked(self, intent: Intent, *, require_basis: bool = False) -> Decision:
        key = build_action_key(intent)
        scope = self._scopes.get(intent.operation)
        batch_dec = validate_batch_intents([intent], scope, require_basis=require_basis)[0]
        if not batch_dec.allow:
            return batch_dec

        if intent.already_satisfied_evidence and not intent.allow_already_satisfied:
            return Decision(
                allow=False,
                reason=ERR_ALREADY_CONFIRMED,
                action_key=key,
                next_action="Trạng thái trên server đã khớp mục tiêu từ đầu; giữ nguyên, không tạo ghi vô ích.",
            )

        rec = self._records.get(key)
        if rec is not None:
            st = rec.get("state")
            if st == STATE_CONFIRMED:
                return Decision(
                    allow=False,
                    reason=ERR_ALREADY_CONFIRMED,
                    action_key=key,
                    next_action="Hành động cho khóa nghiệp vụ này đã được xác nhận; dùng kết quả đã lưu để đối chiếu báo cáo, KHÔNG gửi lại.",
                )
            if st == STATE_RESERVED:
                return Decision(
                    allow=False,
                    reason=ERR_READBACK_REQUIRED,
                    missing_refs=[f"pending_dispatch:{key}"],
                    action_key=key,
                    next_action="Khóa nghiệp vụ đang được một lệnh khác đặt chỗ/gửi; chờ hoàn tất và đọc lại trạng thái trước khi thao tác.",
                )
            if st == STATE_SENT_UNCERTAIN:
                return Decision(
                    allow=False,
                    reason=ERR_READBACK_REQUIRED,
                    missing_refs=[f"readback:{key}"],
                    action_key=key,
                    next_action="Lần gửi trước chưa xác nhận kết quả. BẮT BUỘC gọi GET / chụp màn hình đọc lại đúng đối tượng thay vì gửi lại!",
                )
            if st == STATE_MISMATCH:
                return Decision(
                    allow=False,
                    reason=ERR_VALUE_MISMATCH,
                    missing_refs=[f"reconcile:{key}"],
                    action_key=key,
                    next_action="Phát hiện mâu thuẫn giữa giá trị thực tế và dự kiến; dừng ghi thêm đối tượng này và đối chiếu nguồn.",
                )
            # STATE_PLANNED or STATE_NOT_APPLIED -> allowed
        return Decision(allow=True, action_key=key)

    def uncertain_records(self) -> list[dict[str, Any]]:
        """Return shallow copies of all currently sent_uncertain records."""
        with self._lock:
            return [
                dict(rec)
                for rec in self._records.values()
                if rec.get("state") == STATE_SENT_UNCERTAIN
            ]

    def authorize(self, intent: Intent, *, require_basis: bool = False) -> Decision:
        with self._lock:
            return self._authorize_locked(intent, require_basis=require_basis)

    def reserve(self, intent: Intent, *, channel: str = "", require_basis: bool = False) -> Decision:
        """Atomically authorize AND reserve a business key BEFORE transport dispatch."""
        with self._lock:
            dec = self._authorize_locked(intent, require_basis=require_basis)
            if not dec.allow:
                self._emit("blocked", dec.action_key, state=self._records.get(dec.action_key, {}).get("state", ""), reason=dec.reason, channel=channel)
                return dec
            seq = self._next_seq()
            key = dec.action_key
            prev = self._records.get(key)
            attempts = int(prev.get("attempts", 0)) if prev else 0
            self._records[key] = {
                "action_key": key,
                "operation": intent.operation,
                "entity_id": intent.entity_id,
                "parent_id": intent.parent_id,
                "recipient": intent.recipient,
                "target": intent.target,
                "expected_fields": dict(intent.expected_fields),
                "basis_refs": list(intent.basis_refs),
                "state": STATE_RESERVED,
                "attempts": attempts + 1,
                "reserved_seq": seq,
                "dispatch_seq": seq,
                "channel": channel,
                "record_id": prev.get("record_id", "") if prev else "",
                "observed": prev.get("observed") if prev else None,
                "observed_seq": int(prev.get("observed_seq", 0)) if prev else 0,
                "last_error": "",
            }
            self._emit("reserved", key, state=STATE_RESERVED, channel=channel)
            self._persist()
            return Decision(allow=True, action_key=key, sequence=seq)

    def release_unsent(self, action_key: str, *, reason: str = "") -> bool:
        """Release a reservation ONLY when proven the request never reached transport."""
        with self._lock:
            rec = self._records.get(action_key)
            if rec is None or rec.get("state") != STATE_RESERVED:
                return False
            rec["state"] = STATE_PLANNED
            rec["attempts"] = max(0, int(rec.get("attempts", 1)) - 1)
            rec["last_error"] = str(reason or "")[:240]
            self._next_seq()
            self._emit("released_unsent", action_key, state=STATE_PLANNED, reason=reason)
            self._persist()
            return True

    def mark_dispatched(
        self,
        action_key: str,
        *,
        uncertain: bool = True,
        confirmed: bool = False,
        record_id: str = "",
        error: str = "",
        channel: str = "",
    ) -> dict[str, Any]:
        """Record that transport dispatch happened.

        By default transitions to `sent_uncertain` (even on HTTP 200 without readback,
        or on timeout/network error) so a second write is blocked until observed.
        Only set `confirmed=True` when the same response already includes authoritative
        read-back verification of the stored entity.
        """
        with self._lock:
            seq = self._next_seq()
            rec = self._records.setdefault(
                action_key,
                {
                    "action_key": action_key,
                    "operation": action_key.split(":", 1)[0],
                    "entity_id": "",
                    "parent_id": "",
                    "recipient": "",
                    "target": "",
                    "expected_fields": {},
                    "basis_refs": [],
                    "attempts": 1,
                    "reserved_seq": seq,
                    "dispatch_seq": seq,
                    "channel": channel,
                    "record_id": "",
                    "observed": None,
                    "observed_seq": 0,
                    "last_error": "",
                },
            )
            rec["dispatch_seq"] = seq
            if record_id:
                rec["record_id"] = str(record_id)
            if error:
                rec["last_error"] = str(error)[:240]
            if channel:
                rec["channel"] = channel
            if confirmed and not uncertain:
                rec["state"] = STATE_CONFIRMED
                rec["observed_seq"] = seq
            else:
                rec["state"] = STATE_SENT_UNCERTAIN
            self._emit("dispatched", action_key, state=rec["state"], reason=error[:120], channel=channel)
            self._persist()
            return dict(rec)

    def observe(self, obs: Observation) -> CheckResult:
        """Reconcile a real post-dispatch observation against the reserved/sent record."""
        with self._lock:
            seq = obs.sequence if obs.sequence > 0 else self._next_seq()
            if seq > self._seq:
                self._seq = seq
            rec = self._records.get(obs.action_key)
            if rec is None:
                # Observation for an untracked key: record as baseline/observed only.
                return CheckResult(
                    status="incomplete",
                    missing_ids=[obs.observed_id] if obs.observed_id else [],
                    safe_next_action="Khóa chưa nằm trong sổ hành động.",
                )

            dispatch_seq = int(rec.get("dispatch_seq") or 0)
            if seq <= dispatch_seq and rec.get("state") in (STATE_RESERVED, STATE_SENT_UNCERTAIN):
                # Stale observation older than the dispatch cannot confirm it!
                return CheckResult(
                    status="readback_required",
                    missing_ids=[rec.get("entity_id") or obs.action_key],
                    safe_next_action="Bằng chứng đọc lại cũ hơn thời điểm gửi; cần đọc lại trạng thái MỚI hơn sau khi gửi.",
                )

            rec["observed"] = dict(obs.observed_fields)
            rec["observed_seq"] = seq
            if obs.observed_id and not rec.get("record_id"):
                rec["record_id"] = obs.observed_id

            if not obs.exists:
                rec["state"] = STATE_NOT_APPLIED
                self._emit("observed_not_applied", obs.action_key, state=STATE_NOT_APPLIED, channel=obs.source)
                self._persist()
                return CheckResult(
                    status="incomplete",
                    missing_ids=[rec.get("entity_id") or obs.action_key],
                    safe_next_action="Xác nhận giao dịch chưa được lưu trên server; chỉ thử lại nếu quy trình cho phép và còn thời gian.",
                )

            expected = rec.get("expected_fields") or {}
            mismatches: list[str] = []
            for field_name, exp_val in expected.items():
                if field_name not in obs.observed_fields:
                    mismatches.append(f"{obs.action_key}: thiếu trường đọc lại `{field_name}`")
                elif not _values_match(exp_val, obs.observed_fields[field_name]):
                    mismatches.append(
                        f"{obs.action_key}: trường `{field_name}` thực tế={obs.observed_fields[field_name]!r} "
                        f"khác dự kiến={exp_val!r}"
                    )

            if mismatches:
                rec["state"] = STATE_MISMATCH
                self._emit("observed_mismatch", obs.action_key, state=STATE_MISMATCH, reason=mismatches[0][:120], channel=obs.source)
                self._persist()
                return CheckResult(
                    status="mismatch",
                    mismatches=mismatches,
                    safe_next_action="Dừng ghi thêm đối tượng này, đối chiếu lại dữ liệu nguồn.",
                )

            rec["state"] = STATE_CONFIRMED
            self._emit("observed_confirmed", obs.action_key, state=STATE_CONFIRMED, channel=obs.source)
            self._persist()
            return CheckResult(status="confirmed")

    def reconcile(self, operation: str = "") -> CheckResult:
        """Compute authoritative status across all scoped & recorded obligations."""
        op_filter = _norm_key_token(operation)
        with self._lock:
            recs = [
                r for r in self._records.values()
                if not op_filter or r.get("operation") == op_filter
            ]
            scopes = [
                sc for op, sc in self._scopes.items()
                if not op_filter or op == op_filter
            ]

            missing_ids: list[str] = []
            extra_ids: list[str] = []
            mismatches: list[str] = []
            uncertain_ids: list[str] = []

            for sc in scopes:
                if not sc.complete:
                    missing_ids.append(f"scope_incomplete:{sc.operation}")
                    continue
                op_recs = [r for r in recs if r.get("operation") == sc.operation]
                confirmed_ids = {
                    x
                    for r in op_recs
                    if r.get("state") == STATE_CONFIRMED
                    for x in (r.get("entity_id"), r.get("parent_id"))
                    if x
                }
                for aid in sorted(sc.allowed_ids):
                    if aid not in confirmed_ids:
                        missing_ids.append(aid)
                for r in op_recs:
                    ids = {x for x in (r.get("entity_id"), r.get("parent_id")) if x}
                    if ids and not (ids & sc.allowed_ids) and r.get("state") in (
                        STATE_RESERVED, STATE_SENT_UNCERTAIN, STATE_CONFIRMED
                    ):
                        extra_ids.append(r.get("entity_id") or r.get("action_key"))

            for r in recs:
                st = r.get("state")
                label = r.get("entity_id") or r.get("parent_id") or r.get("action_key")
                if st in (STATE_RESERVED, STATE_SENT_UNCERTAIN):
                    uncertain_ids.append(label)
                elif st == STATE_MISMATCH:
                    mismatches.append(f"{label}: {r.get('last_error') or 'observed_value_mismatch'}")
                elif st in (STATE_PLANNED, STATE_NOT_APPLIED) and label not in missing_ids:
                    missing_ids.append(label)

            if mismatches or extra_ids:
                return CheckResult(
                    status="mismatch",
                    missing_ids=sorted(set(missing_ids)),
                    extra_ids=sorted(set(extra_ids)),
                    mismatches=mismatches,
                    safe_next_action="Có mâu thuẫn hoặc thao tác ngoài phạm vi — kiểm tra nguồn, không ghi lặp.",
                )
            if uncertain_ids:
                return CheckResult(
                    status="readback_required",
                    missing_ids=sorted(set(missing_ids + uncertain_ids)),
                    safe_next_action="CHỈ đọc lại trạng thái thực tế (GET / chụp toàn cảnh) cho các khóa chưa xác nhận.",
                )
            if missing_ids:
                return CheckResult(
                    status="incomplete",
                    missing_ids=sorted(set(missing_ids)),
                    safe_next_action="Hoàn tất xử lý và xác nhận các đối tượng còn thiếu trong phạm vi.",
                )
            if scopes and all(sc.is_valid_empty() for sc in scopes) and not recs:
                return CheckResult(status="valid_empty")
            return CheckResult(status="confirmed")

    def get_record(self, action_key: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._records.get(action_key)
            return dict(rec) if rec is not None else None

    def snapshot_summary(self) -> dict[str, Any]:
        """Sanitized telemetry summary (no secrets, no raw customer bodies)."""
        with self._lock:
            by_state: dict[str, int] = {}
            for r in self._records.values():
                st = str(r.get("state") or "unknown")
                by_state[st] = by_state.get(st, 0) + 1
            return {
                "task_id": self.task_id,
                "seq": self._seq,
                "scoped_operations": sorted(self._scopes.keys()),
                "total_keys": len(self._records),
                "by_state": by_state,
                "blocked_events": sum(1 for e in self._events if e.get("event") == "blocked"),
                "confirmed_keys": sorted(
                    k for k, r in self._records.items() if r.get("state") == STATE_CONFIRMED
                ),
                "uncertain_keys": sorted(
                    k for k, r in self._records.items() if r.get("state") in (STATE_RESERVED, STATE_SENT_UNCERTAIN)
                ),
            }
