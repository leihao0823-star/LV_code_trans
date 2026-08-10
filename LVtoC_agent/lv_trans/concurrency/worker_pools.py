"""Bounded worker-pool helpers for pure-Python agent tasks."""

from __future__ import annotations

import os
from dataclasses import dataclass


def process_pool_available() -> bool:
    """Whether a process-based parse pool may be spawned in this process.

    The desktop LabVIEW host runs under Windows with Tk and COM threads already
    active. Spawning a ``ProcessPoolExecutor`` afterwards has triggered a native
    ``0x80000003`` fault during interpreter GC on both 32-bit and 64-bit Windows
    interpreters in that runtime. We therefore keep desktop parsing synchronous
    unless explicitly overridden.

    ``LV_AGENT_PARSE_DISABLE_POOL=1`` forces the same synchronous behaviour
    regardless of host (useful for CI / batch runs that import desktop modules).
    """
    if str(os.environ.get("LV_AGENT_PARSE_DISABLE_POOL", "")).strip() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return False
    return os.name != "nt"


@dataclass(frozen=True)
class WorkerPoolConfig:
    """Execution limits shared by process-based parsing coordinators."""

    max_workers: int = 4
    sync_threshold: int = 2
    poll_interval_seconds: float = 0.05

    @classmethod
    def from_environment(cls) -> "WorkerPoolConfig":
        return cls(
            max_workers=_positive_int("LV_AGENT_PARSE_WORKERS", 4),
            sync_threshold=_non_negative_int("LV_AGENT_PARSE_SYNC_THRESHOLD", 2),
            poll_interval_seconds=_positive_float(
                "LV_AGENT_PARSE_POLL_SECONDS",
                0.05,
            ),
        )

    def worker_count(self, task_count: int) -> int:
        cpu_limit = max(1, (os.cpu_count() or 2) - 1)
        return max(1, min(int(task_count), int(self.max_workers), cpu_limit))

    def should_parallelize(self, task_count: int, mode: str = "auto") -> bool:
        normalized = str(mode or "auto").strip().lower()
        if normalized not in {"auto", "sync", "parallel"}:
            raise ValueError("execution mode must be auto, sync, or parallel")
        if normalized == "sync":
            return False
        if normalized == "parallel":
            return task_count > 1 and self.worker_count(task_count) > 1
        # Auto mode: the desktop LabVIEW host (Tk + COM threads already live on
        # Windows) can native-crash (0x80000003) when a process pool is spawned
        # after interpreter startup, so default to synchronous there. Explicit
        # "parallel" above is the CLI/test escape hatch and is unaffected.
        if not process_pool_available():
            return False
        return task_count > self.sync_threshold and self.worker_count(task_count) > 1


def _positive_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return max(1, value)


def _non_negative_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return max(0, value)


def _positive_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return max(0.005, value)
