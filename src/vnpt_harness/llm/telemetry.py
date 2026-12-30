"""Aggregates only, without prompts, request bodies or headers."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field

_MAX_LATENCY_SAMPLES = 30


@dataclass
class GatewayTelemetry:
    attempts: Counter = field(default_factory=Counter)
    gateway_s: float = 0.0
    quota_wait_s: float = 0.0
    rpm_wait_s: float = 0.0
    tpm_total_wait_s: float = 0.0
    tpm_tier_wait_s: float = 0.0
    pacing_wait_s: float = 0.0
    unclassified_wait_s: float = 0.0
    backoff_s: float = 0.0
    tool_s: float = 0.0
    retries: int = 0
    timeouts: int = 0
    stream_timeouts: int = 0
    nonstream_timeouts: int = 0
    sent_network_timeouts: int = 0
    unsent_local_aborts: int = 0
    pro_circuit_opens: int = 0
    ttft_ms_last: float | None = None
    rejected: int = 0
    latencies_by_tier: dict[str, list[float]] = field(default_factory=dict)
    milestones_s: dict[str, float] = field(default_factory=dict)
    routing_decisions: list[dict[str, object]] = field(default_factory=list)

    def record_routing_decision(
        self,
        *,
        turn: int,
        phase: str,
        desired_tier: str,
        served_tier: str,
        shift_path: str,
        shift_reason: str = "",
        pro_wait_s: float = 0.0,
        swift_wait_s: float = 0.0,
        effort: str | None = None,
        tokens: int = 0,
    ) -> None:
        """Record a sanitized per-turn routing decision (no prompt/task content)."""
        self.routing_decisions.append(
            {
                "turn": int(turn),
                "phase": str(phase or ""),
                "desired_tier": str(desired_tier),
                "served_tier": str(served_tier),
                "shift_path": str(shift_path),
                "shift_reason": str(shift_reason or ""),
                "pro_wait_s": round(max(0.0, float(pro_wait_s)), 2),
                "swift_wait_s": round(max(0.0, float(swift_wait_s)), 2),
                "effort": effort or "off",
                "tokens": int(tokens),
            }
        )
        if len(self.routing_decisions) > 120:
            del self.routing_decisions[:-120]

    def record_wait(self, reason: str, seconds: float) -> None:
        """Attribute quota/pacing wait to exactly one sub-bucket without double-counting."""
        dt = max(0.0, float(seconds))
        if dt <= 0.0:
            return
        self.quota_wait_s += dt
        key = str(reason or "").strip().lower()
        if key == "rpm":
            self.rpm_wait_s += dt
        elif key == "tpm_total":
            self.tpm_total_wait_s += dt
        elif key == "tpm_tier":
            self.tpm_tier_wait_s += dt
        elif key in ("pacing", "defer"):
            self.pacing_wait_s += dt
        else:
            self.unclassified_wait_s += dt

    def mark_milestone(self, name: str, elapsed_s: float) -> None:
        """Record first occurrence of a safe lifecycle milestone (relative seconds only)."""
        if name and name not in self.milestones_s:
            self.milestones_s[name] = round(max(0.0, float(elapsed_s)), 3)

    def record_latency(self, tier: str, seconds: float) -> None:
        """Record a successful completion latency for a tier (rolling window of last 30)."""
        buf = self.latencies_by_tier.setdefault(tier, [])
        buf.append(max(0.0, float(seconds)))
        if len(buf) > _MAX_LATENCY_SAMPLES:
            del buf[:-_MAX_LATENCY_SAMPLES]

    def sample_count(self, tier: str) -> int:
        return len(self.latencies_by_tier.get(tier, ()))

    def p95(self, tier: str) -> float | None:
        samples = self.latencies_by_tier.get(tier)
        if not samples:
            return None
        ordered = sorted(samples)
        idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
        return ordered[idx]

    def summary(self) -> dict[str, object]:
        p95_by_tier = {
            tier: round(val, 3)
            for tier in sorted(self.latencies_by_tier)
            if (val := self.p95(tier)) is not None
        }
        return {
            "attempts": dict(self.attempts),
            "requests": sum(self.attempts.values()),
            "gateway_s": round(self.gateway_s, 3),
            "quota_wait_s": round(self.quota_wait_s, 3),
            "wait_breakdown_s": {
                "rpm": round(self.rpm_wait_s, 3),
                "tpm_total": round(self.tpm_total_wait_s, 3),
                "tpm_tier": round(self.tpm_tier_wait_s, 3),
                "pacing": round(self.pacing_wait_s, 3),
                "unclassified": round(self.unclassified_wait_s, 3),
            },
            "backoff_s": round(self.backoff_s, 3),
            "tool_s": round(self.tool_s, 3),
            "retries": self.retries,
            "timeouts": self.timeouts,
            "stream_timeouts": self.stream_timeouts,
            "nonstream_timeouts": self.nonstream_timeouts,
            "sent_network_timeouts": self.sent_network_timeouts,
            "unsent_local_aborts": self.unsent_local_aborts,
            "pro_circuit_opens": self.pro_circuit_opens,
            "ttft_ms_last": round(self.ttft_ms_last, 1) if self.ttft_ms_last is not None else None,
            "p95_by_tier_s": p95_by_tier,
            "rate_limits": self.rejected,
            "milestones_s": dict(self.milestones_s),
            "routing_shift_counts": dict(
                Counter(str(d.get("shift_path") or "none") for d in self.routing_decisions)
            ),
            "routing_decisions_tail": list(self.routing_decisions[-20:]),
        }
