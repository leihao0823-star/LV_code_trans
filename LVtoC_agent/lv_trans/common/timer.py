"""Elapsed time and ETA helpers for batch progress."""

from __future__ import annotations

import time
from dataclasses import dataclass, field


def format_duration(seconds: float) -> str:
    """Format seconds as XmYs or XhYm."""
    if seconds < 0:
        seconds = 0
    total = int(seconds)
    if total < 3600:
        m, s = divmod(total, 60)
        return f"{m}m{s}s"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m}m{s}s"


@dataclass
class BatchTimer:
    """Track batch elapsed time and estimate remaining duration."""

    total_items: int = 0
    _started_at: float = field(default_factory=time.perf_counter)
    _completed: int = 0
    _durations: list[float] = field(default_factory=list)

    def mark_done(self, duration_seconds: float | None = None) -> None:
        self._completed += 1
        if duration_seconds is not None:
            self._durations.append(duration_seconds)

    @property
    def completed(self) -> int:
        return self._completed

    @property
    def elapsed_seconds(self) -> float:
        return time.perf_counter() - self._started_at

    def eta_seconds(self) -> float | None:
        if self.total_items <= 0 or self._completed <= 0:
            return None
        remaining = self.total_items - self._completed
        if remaining <= 0:
            return 0.0
        if self._durations:
            avg = sum(self._durations) / len(self._durations)
        else:
            avg = self.elapsed_seconds / self._completed
        return avg * remaining

    def eta_display(self) -> str:
        eta = self.eta_seconds()
        if eta is None:
            return "—"
        if eta <= 0:
            return "0s"
        return f"~{format_duration(eta)}"
