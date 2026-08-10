"""Post-codegen optimization and review gate with baseline preservation."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..agents.code_optimizer import CodeOptimizerAgent
from ..agents.code_reviewer import CodeReviewAgent
from ..agents.contracts import (
    AgentStatus,
    AgentTaskContext,
    CodeOptimizationRequest,
    CodeOptimizationResult,
    CodeReviewRequest,
    CodeReviewResult,
    ReviewVerdict,
    sha256_text,
)


@dataclass(frozen=True)
class CodeQualityGateConfig:
    optimize_with_ai: bool = False
    review_with_ai: bool = True
    strict_review: bool = False
    max_changed_lines: int = 120

    @classmethod
    def from_env(cls) -> "CodeQualityGateConfig":
        return cls(
            optimize_with_ai=_env_flag("LV_AGENT_CODE_OPTIMIZER", False),
            review_with_ai=_env_flag("LV_AGENT_CODE_REVIEWER", True),
            strict_review=_env_flag("LV_AGENT_STRICT_REVIEW", False),
            max_changed_lines=max(1, int(os.environ.get("LV_AGENT_MAX_PATCH_LINES", "120"))),
        )


@dataclass
class CodeQualityGateResult:
    source: str
    baseline_sha256: str
    accepted_optimization: bool = False
    optimization: CodeOptimizationResult | None = None
    review: CodeReviewResult | None = None
    degraded: bool = False
    blocked: bool = False
    report_file: str = ""
    diagnostics: list[str] = field(default_factory=list)


def run_code_quality_gate(
    *,
    vi_name: str,
    target: str,
    source: str,
    output_dir: str | Path,
    interface: dict[str, Any] | None = None,
    rule_checks: list[dict[str, Any]] | None = None,
    quality_report: dict[str, Any] | None = None,
    lowering_report: Any = None,
    ai_client: Any = None,
    config: CodeQualityGateConfig | None = None,
) -> CodeQualityGateResult:
    cfg = config or CodeQualityGateConfig.from_env()
    baseline_hash = sha256_text(source)
    context = AgentTaskContext(
        run_id=baseline_hash[:12],
        task_id="code-quality-{}".format(vi_name),
        output_root=str(Path(output_dir).resolve()),
    )
    lowering = _report_dict(lowering_report)
    result = CodeQualityGateResult(source=source, baseline_sha256=baseline_hash)

    baseline_review = CodeReviewAgent().review(
        CodeReviewRequest(
            context=context,
            vi_name=vi_name,
            target=target,
            source=source,
            baseline_sha256=baseline_hash,
            interface=interface or {},
            rule_checks=tuple(rule_checks or []),
            quality_report=quality_report or {},
            lowering_report=lowering,
        ),
        use_llm=False,
    )
    candidate = source
    if baseline_review.verdict != ReviewVerdict.FAIL and cfg.optimize_with_ai:
        optimization = CodeOptimizerAgent(ai_client).optimize(
            CodeOptimizationRequest(
                context=context,
                vi_name=vi_name,
                target=target,
                baseline_source=source,
                baseline_sha256=baseline_hash,
                interface=interface or {},
                quality_report=quality_report or {},
                lowering_report=lowering,
                max_changed_lines=cfg.max_changed_lines,
            )
        )
        result.optimization = optimization
        if optimization.status == AgentStatus.SUCCEEDED and optimization.candidate_source:
            candidate_review = CodeReviewAgent().review(
                CodeReviewRequest(
                    context=context,
                    vi_name=vi_name,
                    target=target,
                    source=optimization.candidate_source,
                    baseline_sha256=baseline_hash,
                    interface=interface or {},
                    rule_checks=tuple(rule_checks or []),
                    quality_report=quality_report or {},
                    lowering_report=lowering,
                ),
                use_llm=False,
            )
            if (
                candidate_review.verdict != ReviewVerdict.FAIL
                and _source_penalty(optimization.candidate_source) < _source_penalty(source)
            ):
                candidate = optimization.candidate_source
                result.accepted_optimization = True
                optimization.accepted = True
            else:
                result.diagnostics.append("optimizer candidate rejected: no verified improvement or hard validation regressed")
        elif optimization.status == AgentStatus.FAILED:
            result.diagnostics.extend(item.message for item in optimization.diagnostics)

    review = CodeReviewAgent(ai_client).review(
        CodeReviewRequest(
            context=context,
            vi_name=vi_name,
            target=target,
            source=candidate,
            baseline_sha256=baseline_hash,
            interface=interface or {},
            rule_checks=tuple(rule_checks or []),
            quality_report=quality_report or {},
            lowering_report=lowering,
        ),
        use_llm=cfg.review_with_ai,
    )
    result.source = candidate
    result.review = review
    result.degraded = review.verdict in {ReviewVerdict.WARN, ReviewVerdict.FAIL}
    result.blocked = cfg.strict_review and review.verdict == ReviewVerdict.FAIL
    if result.blocked:
        result.source = source
        result.accepted_optimization = False
        result.diagnostics.append("strict review blocked candidate publication; deterministic baseline retained")
    report_dir = Path(output_dir).resolve() / "reports" / "agents"
    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / "{}.code_quality.json".format(_safe_name(vi_name))
    report_path.write_text(
        json.dumps(
            {
                "vi_name": vi_name,
                "target": target,
                "baseline_sha256": baseline_hash,
                "accepted_optimization": result.accepted_optimization,
                "optimization": result.optimization.to_dict() if result.optimization else None,
                "review": result.review.to_dict() if result.review else None,
                "degraded": result.degraded,
                "blocked": result.blocked,
                "diagnostics": result.diagnostics,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    result.report_file = str(report_path)
    return result


def _source_penalty(source: str) -> int:
    penalties = (
        ("ter_", 20),
        (".t", 8),
        ("NotImplementedError", 30),
        ("None[", 30),
        ("# UNLOWERED", 20),
    )
    return sum(source.count(marker) * weight for marker, weight in penalties)


def _report_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    converter = getattr(value, "to_dict", None)
    if callable(converter):
        converted = converter()
        return converted if isinstance(converted, dict) else {}
    return {}


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _safe_name(value: str) -> str:
    return "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in value) or "vi"
