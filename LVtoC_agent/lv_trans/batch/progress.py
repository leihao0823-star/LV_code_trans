"""Real-time batch progress logging with ETA (Phase 0 stub)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from ..common.logger import log_block, log_event
from ..common.timer import BatchTimer, format_duration


@dataclass
class ProgressCounters:
    success: int = 0
    failed: int = 0
    skipped: int = 0
    reused: int = 0
    partial: int = 0

    @property
    def done(self) -> int:
        return self.success + self.failed + self.skipped + self.reused + self.partial


@dataclass
class ProgressTracker:
    """Track and print per-VI progress for a batch pass."""

    phase: str
    total: int
    enabled: bool = True
    show_eta: bool = True
    stream: TextIO | None = None
    timer: BatchTimer = field(default_factory=BatchTimer)
    counters: ProgressCounters = field(default_factory=ProgressCounters)
    current_vi: str = ""
    _index: int = 0

    def __post_init__(self) -> None:
        self.timer.total_items = self.total

    def start_vi(self, vi_path: Path | str) -> None:
        self._index += 1
        self.current_vi = Path(vi_path).name
        if not self.enabled:
            return
        log_event(
            f"[{self._index}/{self.total}] {self.phase.upper()}  {self.current_vi}  started",
            stream=self.stream,
        )

    def finish_vi(
        self,
        status: str,
        *,
        message: str = "",
        duration_seconds: float | None = None,
    ) -> None:
        if duration_seconds is not None:
            self.timer.mark_done(duration_seconds)
        else:
            self.timer.mark_done()

        st = status.upper()
        if st in ("SUCCESS", "PARTIAL_SUCCESS"):
            if st == "PARTIAL_SUCCESS":
                self.counters.partial += 1
            else:
                self.counters.success += 1
        elif st == "FAILED":
            self.counters.failed += 1
        elif st == "SKIPPED":
            self.counters.skipped += 1
        elif st == "REUSED":
            self.counters.reused += 1

        if not self.enabled:
            return

        extra = f"  {message}" if message else ""
        dur = f"  {duration_seconds:.1f}s" if duration_seconds is not None else ""
        log_event(
            f"[{self._index}/{self.total}] {self.phase.upper()}  {self.current_vi}  "
            f"{st}{dur}{extra}",
            stream=self.stream,
        )

        if self.show_eta and self._index % max(1, min(5, self.total // 10 or 1)) == 0:
            self.print_summary()

    def print_summary(self) -> None:
        if not self.enabled:
            return
        c = self.counters
        lines = [
            "──────── Batch Progress ────────",
            f"Success:  {c.success}",
            f"Failed:   {c.failed}",
            f"Skipped:  {c.skipped}",
            f"Reused:   {c.reused}",
            f"Partial:  {c.partial}",
            f"Elapsed:  {format_duration(self.timer.elapsed_seconds)}",
            f"ETA:      {self.timer.eta_display()}",
            f"Current:  {self.current_vi or '—'}",
            "────────────────────────────────",
        ]
        log_block(lines, stream=self.stream)
