"""Typed contracts shared by parse, optimization, review, and aggregation agents."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any


class AgentStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    DEGRADED = "degraded"
    FAILED = "failed"
    CANCELED = "canceled"
    TIMED_OUT = "timed_out"
    SKIPPED = "skipped"


class DiagnosticSeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class ReviewVerdict(str, Enum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"


def _json_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value):
        return {item.name: _json_value(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, dict):
        return {str(key): _json_value(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(child) for child in value]
    return value


class JsonContract:
    def to_dict(self) -> dict[str, Any]:
        return _json_value(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)


@dataclass(frozen=True)
class ArtifactRef(JsonContract):
    path: str
    schema: str = ""
    version: str = "1"
    sha256: str = ""
    bytes: int = 0
    chars: int = 0

    @classmethod
    def from_path(
        cls,
        path: str | Path,
        *,
        schema: str = "",
        version: str = "1",
    ) -> "ArtifactRef":
        resolved = Path(path).resolve()
        data = resolved.read_bytes()
        try:
            chars = len(data.decode("utf-8"))
        except UnicodeDecodeError:
            chars = 0
        return cls(
            path=str(resolved),
            schema=schema,
            version=version,
            sha256=hashlib.sha256(data).hexdigest(),
            bytes=len(data),
            chars=chars,
        )


@dataclass(frozen=True)
class AgentTaskContext(JsonContract):
    run_id: str
    task_id: str
    parent_task_id: str = ""
    conversation_id: str = ""
    request_id: str = ""
    deadline_epoch: float | None = None
    model_profile_id: str = ""
    model_id: str = ""
    reasoning_effort: str = "medium"
    input_budget: int = 0
    output_budget: int = 0
    execution_mode: str = "sync"
    authorized_roots: tuple[str, ...] = ()
    output_root: str = ""


@dataclass(frozen=True)
class AgentDiagnostic(JsonContract):
    code: str
    stage: str
    severity: DiagnosticSeverity
    message: str
    retryable: bool = False
    artifact: ArtifactRef | None = None


@dataclass(frozen=True)
class SubVIParseRequest(JsonContract):
    context: AgentTaskContext
    vi_path: str
    extraction_artifact: ArtifactRef | None = None
    pseudo_code: str = ""
    subvi_info: str = ""
    sdk_snapshot_path: str = ""
    scc_strategy: str = "none"


@dataclass
class SubVIParseResult(JsonContract):
    context: AgentTaskContext
    vi_path: str
    status: AgentStatus
    vi_name: str = ""
    interface: dict[str, Any] = field(default_factory=dict)
    dependencies: list[str] = field(default_factory=list)
    operation_counts: dict[str, int] = field(default_factory=dict)
    ast_operations: int = 0
    ir_hash: str = ""
    ir_artifact: ArtifactRef | None = None
    summary_artifact: ArtifactRef | None = None
    signature_delta: dict[str, Any] = field(default_factory=dict)
    semantic_summary: str = ""
    diagnostics: list[AgentDiagnostic] = field(default_factory=list)
    elapsed_seconds: float = 0.0


@dataclass
class ViCallNode(JsonContract):
    """Compact node in a recursively parsed VI call graph."""

    vi_path: str
    vi_name: str = ""
    task_id: str = ""
    parent_task_id: str = ""
    depth: int = 0
    status: str = AgentStatus.PENDING.value
    semantic_summary: str = ""
    interface: dict[str, Any] = field(default_factory=dict)
    dependencies: list[str] = field(default_factory=list)
    resolved_children: list[str] = field(default_factory=list)
    ir_artifact: ArtifactRef | None = None
    summary_artifact: ArtifactRef | None = None
    scc_strategy: str = "none"
    cycle_truncated: bool = False
    skipped_reason: str = ""
    diagnostics: list[str] = field(default_factory=list)
    source_fingerprint: dict[str, Any] = field(default_factory=dict)
    extraction_record: ArtifactRef | None = None
    extraction_status: str = AgentStatus.PENDING.value
    extraction_diagnostics: list[dict[str, Any]] = field(default_factory=list)
    parse_status: str = AgentStatus.PENDING.value
    analysis_status: str = AgentStatus.PENDING.value
    conversion_status: dict[str, str] = field(default_factory=dict)
    scc_group_id: str = ""


@dataclass
class ViLogicTree(JsonContract):
    """Artifact-backed compact result of a recursive main-VI parse."""

    root_path: str
    run_id: str
    nodes_by_path: dict[str, ViCallNode] = field(default_factory=dict)
    total: int = 0
    succeeded: int = 0
    degraded: int = 0
    failed: int = 0
    skipped: int = 0
    max_depth_reached: int = 0
    truncated_reason: str = ""
    artifact_path: str = ""
    schema_version: int = 2
    edges: dict[str, list[str]] = field(default_factory=dict)

    def compact_text(self, max_chars: int = 8000) -> str:
        """Render only bounded node summaries for an LLM-facing tool memory."""

        lines: list[str] = []
        ordered = sorted(
            self.nodes_by_path.values(),
            key=lambda node: (node.depth, node.vi_path.lower()),
        )
        for node in ordered:
            indent = "  " * node.depth
            summary = node.semantic_summary or "未获得逻辑摘要"
            suffixes = []
            if node.scc_strategy != "none":
                suffixes.append("SCC={}".format(node.scc_strategy))
            if node.cycle_truncated:
                suffixes.append("已去重/截断")
            if node.skipped_reason:
                suffixes.append(node.skipped_reason)
            suffix = "；" + "；".join(suffixes) if suffixes else ""
            line = "{}- [{}] {}: {}{}".format(
                indent,
                node.status,
                node.vi_name or Path(node.vi_path).name,
                summary,
                suffix,
            )
            if len("\n".join([*lines, line])) > max_chars:
                remaining = max(0, len(ordered) - len(lines))
                lines.append("…另有 {} 个节点见逻辑树产物。".format(remaining))
                break
            lines.append(line)
        return "\n".join(lines)


@dataclass(frozen=True)
class CodeOptimizationRequest(JsonContract):
    context: AgentTaskContext
    vi_name: str
    target: str
    baseline_source: str
    baseline_sha256: str
    interface: dict[str, Any] = field(default_factory=dict)
    quality_report: dict[str, Any] = field(default_factory=dict)
    lowering_report: dict[str, Any] = field(default_factory=dict)
    max_changed_lines: int = 120


@dataclass
class CodeOptimizationResult(JsonContract):
    status: AgentStatus
    accepted: bool = False
    candidate_source: str = ""
    patch_plan: dict[str, Any] = field(default_factory=dict)
    claimed_improvements: list[str] = field(default_factory=list)
    changed_lines: int = 0
    diagnostics: list[AgentDiagnostic] = field(default_factory=list)


@dataclass(frozen=True)
class ReviewFinding(JsonContract):
    code: str
    severity: DiagnosticSeverity
    message: str
    line: int | None = None
    confidence: float = 1.0


@dataclass(frozen=True)
class CodeReviewRequest(JsonContract):
    context: AgentTaskContext
    vi_name: str
    target: str
    source: str
    baseline_sha256: str = ""
    interface: dict[str, Any] = field(default_factory=dict)
    rule_checks: tuple[dict[str, Any], ...] = ()
    quality_report: dict[str, Any] = field(default_factory=dict)
    lowering_report: dict[str, Any] = field(default_factory=dict)


@dataclass
class CodeReviewResult(JsonContract):
    verdict: ReviewVerdict
    findings: list[ReviewFinding] = field(default_factory=list)
    semantic_fidelity_score: float = 0.0
    maintainability_score: float = 0.0
    source: str = "rules"
    confidence: float = 0.0


@dataclass(frozen=True)
class AggregateItem(JsonContract):
    vi_path: str
    status: str
    summary: str
    artifact_paths: tuple[str, ...] = ()
    diagnostics: tuple[str, ...] = ()


@dataclass
class RunAggregate(JsonContract):
    total: int = 0
    succeeded: int = 0
    degraded: int = 0
    failed: int = 0
    canceled: int = 0
    items: list[AggregateItem] = field(default_factory=list)
    top_diagnostics: list[str] = field(default_factory=list)
    report_paths: list[str] = field(default_factory=list)
    omitted_results: int = 0
    usage: dict[str, Any] = field(default_factory=dict)

    def model_text(self, max_chars: int = 12000) -> str:
        header = (
            "批量结果：total={total}, succeeded={succeeded}, degraded={degraded}, "
            "failed={failed}, canceled={canceled}".format(**self.to_dict())
        )
        lines = [header]
        omitted_results = self.omitted_results
        for item in self.items:
            line = "- [{status}] {path}: {summary}".format(
                status=item.status,
                path=item.vi_path,
                summary=item.summary,
            )
            if item.artifact_paths:
                line += "；产物=" + ", ".join(item.artifact_paths[:3])
            if item.diagnostics:
                line += "；诊断=" + "；".join(item.diagnostics[:3])
            if len("\n".join([*lines, line])) > max_chars:
                omitted_results += 1
                continue
            lines.append(line)
        if omitted_results:
            lines.append("- 另有 {} 项已从模型上下文省略，完整信息见本地报告。".format(omitted_results))
        if self.report_paths:
            lines.append("完整报告：" + ", ".join(self.report_paths[:4]))
        return "\n".join(lines)[:max_chars]


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


from ..common.native_snapshot import capture_native_namespace as _capture_producer_records

_PRODUCER_RECORDS_NATIVE = _capture_producer_records({
    "__name__": __name__,
    "AgentStatus": AgentStatus,
    "DiagnosticSeverity": DiagnosticSeverity,
    "ReviewVerdict": ReviewVerdict,
    "JsonContract": JsonContract,
    "ArtifactRef": ArtifactRef,
    "AgentTaskContext": AgentTaskContext,
    "AgentDiagnostic": AgentDiagnostic,
    "SubVIParseRequest": SubVIParseRequest,
    "SubVIParseResult": SubVIParseResult,
    "ViCallNode": ViCallNode,
    "ViLogicTree": ViLogicTree,
    "CodeOptimizationRequest": CodeOptimizationRequest,
    "CodeOptimizationResult": CodeOptimizationResult,
    "ReviewFinding": ReviewFinding,
    "CodeReviewRequest": CodeReviewRequest,
    "CodeReviewResult": CodeReviewResult,
    "AggregateItem": AggregateItem,
    "RunAggregate": RunAggregate,
})
_PRODUCER_RECORDS_NATIVE = (globals(),) + _PRODUCER_RECORDS_NATIVE[1:]
