"""Shared preparation, deterministic baseline and fail-closed candidate assessment."""
from __future__ import annotations

from dataclasses import dataclass

from ..bridge.agent import TargetLanguage
from ..ir.nodes import IrModule
from ..lowering.report import LoweringReport
from ..registry import ConvertedVI
from .artifact_contract import candidate_violations, digest
from .readability_plan import PreparedCodegen, prepare_codegen, measure_readability, readability_penalty
from .c_gen import CGenerator
from .python_gen import PythonGenerator


@dataclass
class GenerationOutcome:
    source: str
    header: object
    report: dict
    lowering: object
    baseline_source: str
    baseline_sha256: str
    prepared: PreparedCodegen


def get_generator(target: TargetLanguage):
    if target == TargetLanguage.PYTHON:
        return PythonGenerator()
    if target == TargetLanguage.C:
        return CGenerator()
    raise ValueError("Unsupported target: {}".format(target))


def generate_and_assess(prepared: PreparedCodegen, target: TargetLanguage, *, use_llm=False, ai_client=None):
    gen = get_generator(target)
    gen.prepared_context = prepared
    first, second = gen.generate(prepared.module, prepared.subvis)
    source, header = (first, second) if target == TargetLanguage.PYTHON else (second, first)
    baseline = source
    report = dict(getattr(gen, "last_quality_report", None) or {})
    lowering = getattr(gen, "last_lowering_report", None)
    report["baseline_sha256"] = digest(baseline)
    trace = {"outcome": "disabled"}
    if use_llm:
        trace = {"outcome": "fallback", "reason": "unavailable"}
        if target != TargetLanguage.PYTHON:
            trace["reason"] = "target_not_supported"
        elif ai_client is not None and getattr(ai_client, "enabled", False):
            from ..ai.codegen_adapter import llm_generate_python
            adapter_trace = {}
            try:
                candidate = llm_generate_python(prepared.module, prepared.subvis, ai_client, trace=adapter_trace)
                if candidate is None:
                    reason = adapter_trace.get("reason")
                    trace["reason"] = reason if reason in {"disabled", "chat_error", "non_dict", "empty_source", "syntax", "rule"} else "empty_or_invalid_candidate"
                else:
                    candidate_source, _meta, _candidate_lowering = candidate
                    violations = candidate_violations(baseline, candidate_source, "python", prepared.contract.outputs)
                    violations.extend(prepared.contract.assess_execution(candidate_source, "python", prepared.module)["violations"])
                    trace["violations"] = violations
                    if violations:
                        trace["reason"] = "contract_rejected"
                    elif readability_penalty(candidate_source, "python") >= readability_penalty(baseline, "python"):
                        trace["reason"] = "no_verified_improvement"
                    else:
                        source = candidate_source
                        trace = {"outcome": "used", "equivalence": "restricted_ast_alpha"}
                        report["readability"] = measure_readability(
                            source, "python", prepared.name_plan, prepared.pass_diagnostics,
                            prepared.contract.assess_execution(source, "python", prepared.module))
            except Exception:
                # Provider details may contain URLs, request material or credentials.
                trace["reason"] = "failed"
    report["llm"] = trace
    if "readability" in report:
        report["readability"]["states"]["lowering"] = lowering.status if lowering else "not_verified"
    return GenerationOutcome(source, header, report, lowering, baseline, digest(baseline), prepared)


def generate_from_ir(
    module: IrModule,
    subvis: list[ConvertedVI],
    target: TargetLanguage,
    *,
    use_llm: bool = False,
    ai_client=None,
    sdk=None,
) -> tuple[str, str | None, dict | None, LoweringReport | None]:
    """Compatibility adapter: (source, header, quality, lowering), including C."""
    outcome = generate_and_assess(prepare_codegen(module, subvis, sdk=sdk), target,
                                  use_llm=use_llm, ai_client=ai_client)
    return outcome.source, outcome.header, outcome.report, outcome.lowering
