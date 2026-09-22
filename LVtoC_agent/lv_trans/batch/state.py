"""持久化批量任务状态：断点续跑与容错依赖此文件（batch_state.json）。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from ..output_layout import ensure_reports_dir, report_path, resolve_report_file
from ..common.atomic import atomic_write_text

BATCH_STATE_SCHEMA_VERSION = 1


class TaskStatus(str, Enum):
    """VI 任务生命周期；is_done 只把终态视为可跳过。"""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    DEGRADED = "DEGRADED"  # 产出了代码，但有未降低节点
    PARTIAL_SUCCESS = "PARTIAL_SUCCESS"  # codegen 成功，golden 未过
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"  # 策略跳过（如 MANUAL_REVIEW），非失败
    REUSED = "REUSED"  # 缓存/拓扑已覆盖，本轮未重跑


@dataclass
class ViTaskState:
    """单个 VI 在一批中的进度；按次 touch 更新，供 resume 判断。"""

    vi_path: str
    status: str = TaskStatus.PENDING.value
    attempts: int = 0  # codegen 尝试次数；与 retry 指标互补
    message: str = ""
    error_kind: str = ""  # 粗分类，便于失败聚合
    source_file: str = ""  # 成功时记录产物路径，resume 报告可直接展示
    updated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    # 缺省为未知；旧档不能在 load 时冒充本轮生成策略。
    generator_version: int = 0
    generation_target: str = ""
    generation_policy: str = ""
    artifact: dict = field(default_factory=dict)
    producer: str = ""

    def touch(self, **kwargs) -> None:
        """更新结果时清除旧生成身份；生产者须显式携带本次身份。"""
        if "status" in kwargs or "source_file" in kwargs:
            self.generator_version = 0
            self.generation_target = ""
            self.generation_policy = ""
        for k, v in kwargs.items():
            setattr(self, k, v)
        self.updated_at = datetime.now(timezone.utc).isoformat()


@dataclass
class BatchState:
    """一整次 convert_folder 的可序列化状态。"""

    root: str  # 扫描根目录
    target: str  # python | c
    output_dir: str
    tasks: dict[str, ViTaskState] = field(default_factory=dict)  # path_key → 任务
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    last_updated: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def path_key(self, vi_path: Path) -> str:
        """统一小写 resolve 路径，避免 Windows 大小写导致重复任务。"""
        return str(vi_path.resolve()).lower()

    def get(self, vi_path: Path) -> ViTaskState:
        """惰性创建 PENDING 任务，保证每次循环都有可写状态对象。"""
        key = self.path_key(vi_path)
        if key not in self.tasks:
            self.tasks[key] = ViTaskState(vi_path=str(vi_path.resolve()))
        return self.tasks[key]

    def is_done(self, vi_path: Path) -> bool:
        """终态才算 done；FAILED/RUNNING 需重试，不在此列。"""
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

    def can_resume(
        self,
        vi_path: Path,
        *,
        generator_version: int,
        generation_target: str,
        generation_policy: str,
    ) -> bool:
        """同生成身份的终态可恢复；不检查源、产物或 registry freshness。"""
        if not self.is_done(vi_path):
            return False
        st = self.tasks[self.path_key(vi_path)]
        return (
            generator_version > 0
            and bool(generation_target)
            and bool(generation_policy)
            and st.generator_version == generator_version
            and st.generation_target == generation_target
            and st.generation_policy == generation_policy
        )


class BatchStateStore:
    """读写 reports/batch_state.json；与 output_layout 对齐以便工具定位。"""

    FILENAME = "batch_state.json"

    def __init__(self, output_dir: Path):
        self.output_dir = output_dir.resolve()
        self.path = resolve_report_file(self.output_dir, self.FILENAME)
        self.diagnostics = []

    def load(self, root: str, target: str, output_dir: str) -> BatchState:
        """无文件则新建空批；有文件则恢复 tasks 以支持 --resume。"""
        self.path = resolve_report_file(self.output_dir, self.FILENAME)
        if not self.path.exists():
            return BatchState(root=root, target=target, output_dir=output_dir)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("schema_invalid")
            version = data.get("schema_version")
            if version not in (None, BATCH_STATE_SCHEMA_VERSION):
                raise ValueError("schema_unsupported")
            if (str(Path(data.get("root", "")).resolve()).lower() != str(Path(root).resolve()).lower()
                or data.get("target") != target
                or str(Path(data.get("output_dir", "")).resolve()).lower() != str(Path(output_dir).resolve()).lower()):
                raise ValueError("context_mismatch")
            tasks = {k: ViTaskState(**{name: value for name, value in v.items()
                       if name in ViTaskState.__dataclass_fields__}) for k, v in data.get("tasks", {}).items()}
            if version is None:
                self.diagnostics.append("schema_legacy")
                for task in tasks.values():
                    task.generator_version = 0
                    task.generation_target = task.generation_policy = ""
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            self.diagnostics.append(str(exc))
            return BatchState(root=root, target=target, output_dir=output_dir)
        return BatchState(
            root=data.get("root", root),
            target=data.get("target", target),
            output_dir=data.get("output_dir", output_dir),
            tasks=tasks,
            started_at=data.get("started_at", ""),
            last_updated=data.get("last_updated", ""),
        )

    def save(self, state: BatchState) -> None:
        """每步后落盘，进程被杀后仍可 resume。"""
        state.last_updated = datetime.now(timezone.utc).isoformat()
        ensure_reports_dir(self.output_dir)
        self.path = report_path(self.output_dir, self.FILENAME)
        payload = {
            "schema_version": BATCH_STATE_SCHEMA_VERSION,
            "root": state.root,
            "target": state.target,
            "output_dir": state.output_dir,
            "started_at": state.started_at,
            "last_updated": state.last_updated,
            "tasks": {k: asdict(v) for k, v in state.tasks.items()},
        }
        atomic_write_text(self.path, json.dumps(payload, ensure_ascii=False, indent=2))
