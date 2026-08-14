"""Bounded subagents used by the desktop and conversion pipelines."""

from .aggregation import aggregate_batch_reports, aggregate_subvi_results
from .code_optimizer import CodeOptimizerAgent
from .code_reviewer import CodeReviewAgent
from .contracts import (
    AgentDiagnostic,
    AgentStatus,
    AgentTaskContext,
    AggregateItem,
    ArtifactRef,
    CodeOptimizationRequest,
    CodeOptimizationResult,
    CodeReviewRequest,
    CodeReviewResult,
    DiagnosticSeverity,
    ReviewFinding,
    ReviewVerdict,
    RunAggregate,
    SubVIParseRequest,
    SubVIParseResult,
    ViCallNode,
    ViLogicTree,
)
from .coordinator import AgentCoordinator
from .recursive_coordinator import RecursiveParseCoordinator, RecursiveParseRequest
from .subvi_parse import SubVIParseAgent

__all__ = [
    "AgentCoordinator",
    "AgentDiagnostic",
    "AgentStatus",
    "AgentTaskContext",
    "AggregateItem",
    "ArtifactRef",
    "CodeOptimizationRequest",
    "CodeOptimizationResult",
    "CodeOptimizerAgent",
    "CodeReviewAgent",
    "CodeReviewRequest",
    "CodeReviewResult",
    "DiagnosticSeverity",
    "ReviewFinding",
    "ReviewVerdict",
    "RecursiveParseCoordinator",
    "RecursiveParseRequest",
    "RunAggregate",
    "SubVIParseAgent",
    "SubVIParseRequest",
    "SubVIParseResult",
    "ViCallNode",
    "ViLogicTree",
    "aggregate_batch_reports",
    "aggregate_subvi_results",
]
