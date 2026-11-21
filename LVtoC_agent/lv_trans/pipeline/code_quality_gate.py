"""Post-codegen optimization and review gate with baseline preservation."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..codegen.artifact_contract import candidate_violations
from ..codegen.readability_plan import readability_penalty, measure_readability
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
from ..common.output import write_output_text


@dataclass(frozen=True)
class CodeQualityGateConfig:
    optimize_with_ai: bool = False
    review_with_ai: bool = True
    strict_review: bool = False
    max_changed_lines: int = 120

    @classmethod
    def from_env(cls, *, strict_default=False) -> "CodeQualityGateConfig":
        return cls(
            optimize_with_ai=_env_flag("LV_AGENT_CODE_OPTIMIZER", False),
            review_with_ai=_env_flag("LV_AGENT_CODE_REVIEWER", True),
            strict_review=_env_flag("LV_AGENT_STRICT_REVIEW", strict_default),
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
    readability: dict = field(default_factory=dict)
    policy: CodeQualityGateConfig | None = None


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
    ai_runtime: Any = None,
    config: CodeQualityGateConfig | None = None,
    vi_path: str | Path | None = None,
    stage_attempt=None,
    write_report: bool = True,
) -> CodeQualityGateResult:
    """Use the caller's stage boundary; standalone callers retain direct execution."""
    def evaluate():
        return _run_code_quality_gate(
            vi_name=vi_name, target=target, source=source, output_dir=output_dir,
            interface=interface, rule_checks=rule_checks, quality_report=quality_report,
            lowering_report=lowering_report, ai_client=ai_client, ai_runtime=ai_runtime,
            config=config, vi_path=vi_path, write_report=write_report,
        )

    if stage_attempt is None:
        return evaluate()
    return stage_attempt(
        "review", evaluate,
        lambda gate: "failed" if gate.blocked else "degraded" if gate.degraded else "success",
    )


def _run_code_quality_gate(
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
    ai_runtime: Any = None,
    config: CodeQualityGateConfig | None = None,
    vi_path: str | Path | None = None,
    write_report: bool = True,
) -> CodeQualityGateResult:
    cfg = config or CodeQualityGateConfig.from_env()
    # A caller's immutable run decision wins over mutable/default client state.
    if ai_runtime is not None:
        ai_client = ai_runtime.client
    effective_ai = bool(ai_runtime.effective) if ai_runtime is not None else bool(getattr(ai_client, "enabled", False))
    def compute():
        baseline_hash = sha256_text(source)
        context = AgentTaskContext(
            run_id=baseline_hash[:12],
            task_id="code-quality-{}".format(vi_name),
            output_root=str(Path(output_dir).resolve()),
        )
        lowering = _report_dict(lowering_report)
        result = CodeQualityGateResult(source=source, baseline_sha256=baseline_hash, policy=cfg)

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
        baseline_contract = (quality_report or {}).get("readability", {}).get("contract", {})
        contract_failed = baseline_contract.get("status") == "failed"
        if baseline_review.verdict != ReviewVerdict.FAIL and not contract_failed and cfg.optimize_with_ai and effective_ai:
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
                from ..types.type_system import sanitize_py_identifier
                locked_names = [sanitize_py_identifier(t.get("name", "")) for t in (interface or {}).get("terminals", [])]
                violations = candidate_violations(source, optimization.candidate_source, target, locked_names)
                result.diagnostics.extend(violations)
                if (
                    candidate_review.verdict != ReviewVerdict.FAIL
                    and not violations
                    and optimization.changed_lines <= cfg.max_changed_lines
                    and readability_penalty(optimization.candidate_source, target) < readability_penalty(source, target)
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
            use_llm=cfg.review_with_ai and effective_ai,
        )
        result.source = candidate
        result.review = review
        result.degraded = review.verdict in {ReviewVerdict.WARN, ReviewVerdict.FAIL}
        result.blocked = contract_failed or (cfg.strict_review and review.verdict == ReviewVerdict.FAIL)
        if contract_failed:
            result.degraded = True
            result.diagnostics.extend(baseline_contract.get("violations", []))
        if result.blocked:
            result.source = source
            result.accepted_optimization = False
            result.diagnostics.append("strict review blocked candidate publication; deterministic baseline retained")
        prior_readability = (quality_report or {}).get("readability", {})
        result.readability = measure_readability(
            result.source, target, passes=prior_readability.get("passes"),
            contract=baseline_contract,
            planned_naming=prior_readability.get("planned_naming", prior_readability.get("naming", {})),
        )
        # IR plan provenance and final source measurements are separate facts.
        result.readability["name_plan_fingerprint"] = prior_readability.get("name_plan_fingerprint")
        measured_naming = result.readability["naming"]
        result.readability["naming"] = {
            **prior_readability.get("naming", measured_naming),
            "generated_identifier_references": measured_naming["generated_identifier_references"],
            "fallback": measured_naming["fallback"],
            "max_identifier_length": measured_naming["max_identifier_length"],
        }
        result.readability["states"]["lowering"] = lowering.get("status", "not_verified")
        if quality_report is not None:
            quality_report["readability"] = result.readability
        if not write_report:
            return result
        report_dir = Path(output_dir).resolve() / "reports" / "agents"
        report_dir.mkdir(parents=True, exist_ok=True)
        from ..output_layout import internal_artifact_key
        report_key = internal_artifact_key(Path(vi_path)) + "." + target if vi_path else _safe_name(vi_name)
        report_path = report_dir / "{}.code_quality.json".format(report_key)
        if os.name == "nt" and len(str(report_path).encode("utf-16-le")) // 2 >= 260:
            report_path = report_dir / "{}.{}.code_quality.json".format(sha256_text(report_key)[:16], target)
        write_output_text(report_path,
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
                    "readability": result.readability,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        result.report_file = str(report_path)
        return result

    from ..application.materials import _producer_call, _producer_locator
    return _producer_call(
        "quality.post-codegen", compute,
        lambda: dict(vi_name=vi_name, target=target, source=source,
                     output_dir=_producer_locator(output_dir), vi_path=_producer_locator(vi_path),
                     interface=interface, rule_checks=rule_checks,
                     quality_report=quality_report, lowering=lowering_report,
                      config=cfg, effective_ai=effective_ai, write_report=write_report),
        lambda value: dict(result=value, quality_report=quality_report, baseline_source=source, target=target),
    )


def _source_penalty(source: str):
    """Legacy private adapter; degradation evidence is never a readability penalty."""
    return readability_penalty(source, "python")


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


from ..common.native_snapshot import capture_native_namespace as _capture_producer_records


_PRODUCER_RECORDS_NATIVE = _capture_producer_records({
    "__name__": __name__,
    "_run_code_quality_gate": _run_code_quality_gate,
    "run_code_quality_gate": run_code_quality_gate,
    "CodeQualityGateConfig": CodeQualityGateConfig,
    "CodeQualityGateResult": CodeQualityGateResult,
})
_PRODUCER_RECORDS_NATIVE = (globals(),) + _PRODUCER_RECORDS_NATIVE[1:]

_RETRY_POLICY_NATIVE = _capture_producer_records(globals())
