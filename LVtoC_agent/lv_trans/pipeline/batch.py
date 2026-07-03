"""阶段2：批量转换 + SDK（指南 §5，薄封装现有 batch orchestrator）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..batch.orchestrator import BatchConverter, BatchResult
from ..bridge.agent import TargetLanguage
from ..sdk import SDKLibrary


@dataclass
class BatchPipelineResult:
    guide_steps: list[str] = field(default_factory=list)
    batch: BatchResult | None = None


class BatchPipeline:
    """
    M2 管线：2.1 扫描 → 2.2 伪代码 → 2.3 依赖图 → 2.4 SDK 初始化 → 2.5 拓扑转换。
    底层复用 ``BatchOrchestrator``；SDK 目录在输出根下 ``sdk/``。
    """

    def __init__(self, output_dir: Path, sdk: SDKLibrary | None = None):
        self.output_dir = output_dir.resolve()
        self.sdk = sdk or SDKLibrary()
        self._converter = BatchConverter()

    def run(self, root: Path, *, target: str = "python", mode: str = "dev") -> BatchPipelineResult:
        steps = ["2.1 scan", "2.2 pseudo_batch", "2.3 dependency_graph", "2.4 sdk_init"]
        sdk_dir = self.output_dir / "sdk"
        sdk_dir.mkdir(parents=True, exist_ok=True)
        self.sdk.save(sdk_dir)
        steps.append("2.5 convert_topology")
        batch = self._converter.convert_folder(
            root.resolve(),
            TargetLanguage.PYTHON if target == "python" else TargetLanguage.C,
            self.output_dir,
        )
        steps.extend(["2.7 output_layout", "2.8 validation_pending"])
        return BatchPipelineResult(guide_steps=steps, batch=batch)
