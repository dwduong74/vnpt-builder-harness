"""Model and tool budgets relative to the task's monotonic start."""
from dataclasses import dataclass, field


@dataclass
class ProgressGuard:
    latencies: list[float] = field(default_factory=list)
    stalled: int = 0
    consecutive_timeouts: int = 0

    def retry_decision(self, remaining, seconds):
        self.record(seconds)
        self.consecutive_timeouts += 1
        # A successful decision resets the streak. Only fast-abort on rapid
        # rejections in the closing window (<= 60s) so transient mid-task bursts
        # with ample remaining time do not abort prematurely.
        if remaining <= 25 or (seconds < 1 and remaining <= 60 and self.consecutive_timeouts >= 3):
            return False
        return self.consecutive_timeouts <= 3

    def record(self, seconds):
        self.latencies.append(seconds)

    @property
    def forecast(self):
        recent = self.latencies[-4:]
        return max(12, (sum(recent) / len(recent) + recent[-1]) / 2) if recent else 25

    @property
    def reserve(self):
        return min(150, max(120, self.forecast + 30))

    def phase(self, remaining):
        if remaining <= 30:
            return "final"
        if remaining <= self.reserve:
            return "verify"
        if remaining <= 225 or self.stalled >= 3:
            return "execute"
        if remaining <= 345:
            return "compute"
        return "collect"

    def request_budget(self, remaining):
        # Single unified decision budget covering quota wait + HTTP + backoff + fallback
        # while reserving closing time for save/readback, strictly monotonic with remaining.
        if remaining <= 12:
            return 0
        base = min(80, remaining - 12)
        if remaining > self.reserve + 25:
            return max(base, min(115, remaining - self.reserve))
        return base

    def summary(self):
        return {"mean_s": round(sum(self.latencies) / max(1, len(self.latencies)), 2),
                "last_s": round(self.latencies[-1], 2) if self.latencies else None,
                "reserve_s": round(self.reserve, 1), "stalled": self.stalled}
