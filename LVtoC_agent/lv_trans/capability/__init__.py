"""VI 能力扫描与转换策略（stub / standard / AI 等）。"""

from .scan import scan_capabilities, write_capability_report
from .strategy import ConversionStrategy, PipelineStage, ViCapabilityPlan, build_vi_plan

__all__ = [
    "ConversionStrategy",
    "PipelineStage",
    "ViCapabilityPlan",
    "build_vi_plan",
    "scan_capabilities",
    "write_capability_report",
]
