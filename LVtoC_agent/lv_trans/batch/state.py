"""Persistent batch task state for resume and fault tolerance."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from ..output_layout import ensure_reports_dir, report_path, resolve_report_file


class TaskStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    DEGRADED = "DEGRADED"
    PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    REUSED = "REUSED"


@dataclass
class ViTaskState:
    vi_path: str
    status: str = TaskStatus.PENDING.value
    attempts: int = 0
    message: str = ""
    error_kind: str = ""
    source_file: str = ""
    updated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def touch(self, **kwargs) -> None:
        for k, v in kwargs.items():
            setattr(self, k, v)
        self.updated_at = datetime.now(timezone.utc).isoformat()


@dataclass
class BatchState:
    root: str
    target: str
    output_dir: str
    tasks: dict[str, ViTaskState] = field(default_factory=dict)
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    last_updated: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def path_key(self, vi_path: Path) -> str:
        return str(vi_path.resolve()).lower()

    def get(self, vi_path: Path) -> ViTaskState:
        key = self.path_key(vi_path)
        if key not in self.tasks:
            self.tasks[key] = ViTaskState(vi_path=str(vi_path.resolve()))
        return self.tasks[key]

    def is_done(self, vi_path: Path) -> bool:
        st = self.tasks.get(self.path_key(vi_path))
        if st is None:
            return False
        return st.status in (
            TaskStatus.SUCCESS.value,
            TaskStatus.DEGRADED.value,
            TaskStatus.PARTIAL_SUCCESS.value,
            TaskStatus.REUSED.value,
            TaskStatus.SKIPPED.value,
        )


class BatchStateStore:
    FILENAME = "batch_state.json"

    def __init__(self, output_dir: Path):
        self.output_dir = output_dir.resolve()
        self.path = resolve_report_file(self.output_dir, self.FILENAME)

    def load(self, root: str, target: str, output_dir: str) -> BatchState:
        self.path = resolve_report_file(self.output_dir, self.FILENAME)
        if not self.path.exists():
            return BatchState(root=root, target=target, output_dir=output_dir)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        tasks = {k: ViTaskState(**v) for k, v in data.get("tasks", {}).items()}
        return BatchState(
            root=data.get("root", root),
            target=data.get("target", target),
            output_dir=data.get("output_dir", output_dir),
            tasks=tasks,
            started_at=data.get("started_at", ""),
            last_updated=data.get("last_updated", ""),
        )

    def save(self, state: BatchState) -> None:
        state.last_updated = datetime.now(timezone.utc).isoformat()
        ensure_reports_dir(self.output_dir)
        self.path = report_path(self.output_dir, self.FILENAME)
        payload = {
            "root": state.root,
            "target": state.target,
            "output_dir": state.output_dir,
            "started_at": state.started_at,
            "last_updated": state.last_updated,
            "tasks": {k: asdict(v) for k, v in state.tasks.items()},
        }
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
