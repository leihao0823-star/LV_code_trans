"""Conversion pipelines — 指南 §4 阶段1 / §5 阶段2。

公开入口：
- SingleVIPipeline — 单 VI 11 步
- BatchPipeline — 扫描 → 拓扑 → Batch 去重 → 集成验证
- TopologyConverter / convert_merge — 两阶段去重辅助
"""

__all__ = [
    "BatchPipeline",
    "BatchPipelineResult",
    "ConvertedIndex",
    "SingleVIPipeline",
    "SingleVIResult",
    "TopologyConverter",
    "TopologyConvertResult",
    "register_topology_results",
]


def __getattr__(name: str):
    if name in ("SingleVIPipeline", "SingleVIResult"):
        from .single_vi import SingleVIResult, SingleVIPipeline

        value = SingleVIPipeline if name == "SingleVIPipeline" else SingleVIResult
        globals()[name] = value
        return value
    if name in ("BatchPipeline", "BatchPipelineResult"):
        from .batch import BatchPipeline, BatchPipelineResult

        return BatchPipeline if name == "BatchPipeline" else BatchPipelineResult
    if name in ("TopologyConverter", "TopologyConvertResult"):
        from .topology_convert import TopologyConverter, TopologyConvertResult

        return TopologyConverter if name == "TopologyConverter" else TopologyConvertResult
    if name in ("ConvertedIndex", "register_topology_results"):
        from .convert_merge import ConvertedIndex, register_topology_results

        return ConvertedIndex if name == "ConvertedIndex" else register_topology_results
    raise AttributeError(name)
