"""会话状态（指南 §8.3）。

工具返回驱动状态机：idle → single_vi / batch_convert。
BatchPipeline 也可独立运行；本类供交互式 / AI 决策层复用进度字段。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..graph.project_scanner import GuideDependencyGraph
from ..sdk.library import SDKLibrary, SubVISignature


@dataclass
class ConversionContext:
    """Tracks pipeline stage and per-VI state for tool-driven conversion."""

    work_dir: str = ""
    pipeline_stage: str = "idle"  # idle | single_vi | batch_convert

    current_vi_path: str = ""
    current_pseudocode: str = ""
    current_subvi_paths: list[str] = field(default_factory=list)
    current_filename: str = ""
    generated_code: str = ""

    subvi_cache: dict[str, SubVISignature] = field(default_factory=dict)
    sdk: SDKLibrary = field(default_factory=SDKLibrary)

    vi_list: list[str] = field(default_factory=list)
    converted_vis: list[str] = field(default_factory=list)
    failed_vis: dict[str, str] = field(default_factory=dict)

    dependency_graph: GuideDependencyGraph | None = None
    pseudocode_cache: dict[str, str] = field(default_factory=dict)

    def begin_single_vi(self, vi_path: str, *, work_dir: str = "") -> None:
        self.pipeline_stage = "single_vi"
        self.current_vi_path = vi_path
        self.current_pseudocode = ""
        self.current_subvi_paths = []
        self.generated_code = ""
        if work_dir:
            self.work_dir = work_dir

    def begin_batch(self, root: str, *, work_dir: str = "") -> None:
        self.pipeline_stage = "batch_convert"
        self.vi_list = []
        self.converted_vis = []
        self.failed_vis = {}
        if work_dir:
            self.work_dir = work_dir
        self._batch_root = root

    def record_pseudo(self, vi_path: str, pseudo: str, subvi_paths: list[str]) -> None:
        self.current_vi_path = vi_path
        self.current_pseudocode = pseudo
        self.current_subvi_paths = list(subvi_paths)
        self.pseudocode_cache[vi_path] = pseudo

    def record_subvi_signature(self, signature: SubVISignature) -> None:
        self.subvi_cache[signature.path] = signature
        self.sdk.subvi_signatures[signature.path] = signature

    def mark_converted(self, vi_path: str) -> None:
        if vi_path not in self.converted_vis:
            self.converted_vis.append(vi_path)

    def mark_failed(self, vi_path: str, reason: str) -> None:
        self.failed_vis[vi_path] = reason

    def progress_summary(self) -> dict[str, Any]:
        total = len(self.vi_list) or len(self.converted_vis) + len(self.failed_vis)
        done = len(self.converted_vis) + len(self.failed_vis)
        pct = int(100 * done / total) if total else 0
        return {
            "stage": self.pipeline_stage,
            "progress": f"{done}/{total} ({pct}%)",
            "success": len(self.converted_vis),
            "failed": len(self.failed_vis),
        }
