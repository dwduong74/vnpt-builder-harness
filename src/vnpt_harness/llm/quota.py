"""Rolling per-task quota budget enforcing shared RPM/TPM, optional per-model TPM caps, and concurrency limits."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

_PRIVATE_DEFAULT_TIER_TOKENS: dict[str, int] = {
    "flash": 114_000,
    "swift": 95_000,
    "pro": 76_000,
}


class LocalQuotaDeadlineError(TimeoutError):
    """Raised when a request is aborted locally BEFORE HTTP dispatch due to quota/deadline limits.

    Subclasses ``TimeoutError`` for backwards compatibility while allowing routers and
    circuit breakers to distinguish unsent local aborts from real sent network timeouts.
    """

    def __init__(self, message: str, *, reason: str = "local_quota_deadline") -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(slots=True)
class Reservation:
    sent: float
    tokens: int
    tier: str = ""


class MinuteBudget:
    """Enforces BTC per-minute limits: shared RPM/TPM, per-model TPM caps, and concurrency caps.

    Official BTC allocations:
      - Public Test (shared team key): 20 RPM, 200K TPM total with 6:5:4 per-model split
        -> Flash 80K, Swift 66.7K, Pro 53.3K (safety margins ~5% applied: 76K/63K/50K).
      - Private Test (BTC Round 2 §6.3 + FAQ Câu 14, per-task): 30 RPM, 300K TPM total with
        6:5:4 per-model split -> Flash 120K, Swift 100K, Pro 80K (safety margins ~5%:
        114K/95K/76K), max 5 concurrent requests.
    """

    def __init__(
        self,
        *,
        requests: int = 20,
        tokens: int = 190_000,
        tier_tokens: dict[str, int] | None = None,
        spacing: float = 0.0,
        max_concurrent: int | None = None,
        clock=time.monotonic,
        sleep=asyncio.sleep,
    ) -> None:
        self.requests = requests
        self.tokens = tokens  # Leave a margin for tokenizer differences.
        self.tier_tokens: dict[str, int] = dict(tier_tokens) if tier_tokens else {}
        self.max_concurrent: int | None = max_concurrent
        self.clock = clock
        self.spacing = spacing
        self.next_allowed = 0.0
        self._tier_next_allowed: dict[str, float] = {}
        self.rate_limits = 0
        self.sleep = sleep
        self._window: deque[Reservation] = deque()

    @classmethod
    def for_public(cls, *, spacing: float = 2.8, clock=time.monotonic, sleep=asyncio.sleep) -> MinuteBudget:
        return cls(
            requests=20,
            tokens=190_000,
            tier_tokens={"flash": 76_000, "swift": 63_000, "pro": 50_000},
            spacing=spacing,
            max_concurrent=None,
            clock=clock,
            sleep=sleep,
        )

    @classmethod
    def for_private(
        cls,
        *,
        spacing: float = 1.8,
        tier_tokens: dict[str, int] | None = None,
        max_concurrent: int | None = 5,
        clock=time.monotonic,
        sleep=asyncio.sleep,
    ) -> MinuteBudget:
        eff_tier_tokens = dict(_PRIVATE_DEFAULT_TIER_TOKENS) if tier_tokens is None else dict(tier_tokens)
        return cls(
            requests=30,
            tokens=290_000,
            tier_tokens=eff_tier_tokens,
            spacing=spacing,
            max_concurrent=max_concurrent,
            clock=clock,
            sleep=sleep,
        )

    def _prune(self, now: float) -> None:
        while self._window and self._window[0].sent <= now - 60:
            self._window.popleft()

    def tier_cap(self, tier: str | None) -> int | None:
        return self.tier_tokens.get(tier) if tier else None

    def defer(self, seconds: float, tier: str | None = None) -> None:
        self.rate_limits += 1
        target = self.clock() + seconds
        if tier and self.tier_tokens:
            self._tier_next_allowed[tier] = max(self._tier_next_allowed.get(tier, 0.0), target)
        else:
            self.next_allowed = max(self.next_allowed, target)

    def _delay_breakdown(self, now: float, estimate: int, tier: str | None) -> tuple[float, str]:
        self._prune(now)
        t = now
        reason = "none"
        if self.next_allowed > t:
            t = self.next_allowed
            reason = "pacing"
        if tier:
            tier_until = self._tier_next_allowed.get(tier, 0.0)
            if tier_until > t:
                t = tier_until
                reason = "defer"
        if len(self._window) >= self.requests:
            excess = len(self._window) - self.requests + 1
            rpm_t = self._window[excess - 1].sent + 60.05
            if rpm_t > t:
                t = rpm_t
                reason = "rpm"
        active = [r for r in self._window if r.sent + 60.05 > t]
        total_used = sum(r.tokens for r in active)
        for r in active:
            if total_used + estimate <= self.tokens:
                break
            total_used -= r.tokens
            cand = r.sent + 60.05
            if cand > t:
                t = cand
                reason = "tpm_total"
        cap = self.tier_cap(tier)
        if cap is not None:
            active_tier = [r for r in self._window if r.tier == tier and r.sent + 60.05 > t]
            tier_used = sum(r.tokens for r in active_tier)
            for r in active_tier:
                if tier_used + estimate <= cap:
                    break
                tier_used -= r.tokens
                cand = r.sent + 60.05
                if cand > t:
                    t = cand
                    reason = "tpm_tier"
        return max(0.0, t - now), reason

    def _required_delay(self, now: float, estimate: int, tier: str | None) -> float:
        return self._delay_breakdown(now, estimate, tier)[0]

    def _effective_spacing(self) -> float:
        """Utilization-aware inter-request spacing to avoid dead waits when RPM headroom is open."""
        if self.spacing <= 0.0:
            return 0.0
        rpm_ratio = len(self._window) / max(1, self.requests)
        if self.rate_limits > 0 or rpm_ratio >= 0.80:
            return self.spacing
        if rpm_ratio >= 0.50:
            return self.spacing * 0.5
        return 0.0

    def wait_seconds_for(self, estimate: int, tier: str | None = None) -> float:
        """Read-only estimate of how long `tier` would wait before booking `estimate` tokens."""
        return self._required_delay(self.clock(), max(1, estimate), tier)

    async def reserve(
        self,
        estimate: int,
        deadline: float | None,
        tier: str | None = None,
        *,
        on_wait: Callable[[str, float], None] | None = None,
    ) -> Reservation:
        cap = self.tier_cap(tier)
        max_allowed = min(self.tokens, cap) if cap is not None else self.tokens
        if estimate <= 0 or estimate > max_allowed:
            raise ValueError("Request exceeds the per-minute estimate. Reduce the context.")
        while True:
            now = self.clock()
            delay, reason = self._delay_breakdown(now, estimate, tier)
            # No await between checking and booking in the Harbor event loop.
            if deadline is not None and deadline - now <= 4:
                raise LocalQuotaDeadlineError(
                    "Task deadline reached during quota pacing",
                    reason="task_deadline_pacing",
                )
            if delay <= 0.0:
                slot = Reservation(now, estimate, tier or "")
                self._window.append(slot)
                self.next_allowed = now + self._effective_spacing()
                return slot
            if deadline is not None and now + delay >= deadline - 4:
                raise LocalQuotaDeadlineError(
                    "Quota wait exceeds remaining task time",
                    reason="quota_wait_exceeds_deadline",
                )
            before_sleep = now
            await self.sleep(delay)
            if on_wait is not None:
                slept = max(0.0, self.clock() - before_sleep)
                on_wait(reason, slept if slept > 0.0 else delay)
