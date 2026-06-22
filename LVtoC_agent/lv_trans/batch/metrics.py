"""Engineering metrics for batch conversion runs."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class RunMetrics:
    total_vis: int = 0
    success: int = 0
    degraded: int = 0
    partial_success: int = 0
    reused: int = 0
    failed: int = 0
    skipped: int = 0
    manual_review: int = 0
    ir_coverage_pct: float = 0.0
    golden_pass: int = 0
    golden_fail: int = 0
    golden_skipped: int = 0
    ai_calls: int = 0
    ai_success: int = 0
    ai_fail: int = 0
    retry_total: int = 0
    failure_reasons: dict[str, int] = field(default_factory=dict)
    avg_seconds_per_vi: float = 0.0
    elapsed_seconds: float = 0.0

    def record_failure(self, reason: str) -> None:
        key = reason[:80] if reason else "unknown"
        self.failure_reasons[key] = self.failure_reasons.get(key, 0) + 1

    def success_rate(self) -> float:
        if not self.total_vis:
            return 0.0
        ok = self.success + self.reused + self.partial_success
        return round(100.0 * ok / self.total_vis, 1)


class MetricsCollector:
    def __init__(self):
        self._start = time.monotonic()
        self._vi_times: list[float] = []
        self.metrics = RunMetrics()

    def begin_vi(self) -> float:
        return time.monotonic()

    def end_vi(self, t0: float) -> None:
        self._vi_times.append(time.monotonic() - t0)

    def finalize(self) -> RunMetrics:
        self.metrics.elapsed_seconds = round(time.monotonic() - self._start, 2)
        if self._vi_times:
            self.metrics.avg_seconds_per_vi = round(
                sum(self._vi_times) / len(self._vi_times), 3
            )
        if self.metrics.total_vis:
            converted = self.metrics.success + self.metrics.partial_success + self.metrics.reused
            self.metrics.ir_coverage_pct = round(100.0 * converted / self.metrics.total_vis, 1)
        return self.metrics

    def save(self, path: Path) -> None:
        m = self.finalize()
        path.write_text(
            json.dumps(asdict(m), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
