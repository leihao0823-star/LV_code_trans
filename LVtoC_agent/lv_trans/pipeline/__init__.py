"""Conversion pipelines — 指南 §4 阶段1 / §5 阶段2."""

from .single_vi import SingleVIResult, SingleVIPipeline

__all__ = ["SingleVIPipeline", "SingleVIResult"]


def __getattr__(name: str):
    if name in ("BatchPipeline", "BatchPipelineResult"):
        from .batch import BatchPipeline, BatchPipelineResult

        return BatchPipeline if name == "BatchPipeline" else BatchPipelineResult
    raise AttributeError(name)
