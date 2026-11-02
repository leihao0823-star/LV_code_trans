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


def generate_and_assess(prepared: PreparedCodegen, target: TargetLanguage, *, use_llm=False, ai_client=None, facts_access=None):
    from ..ir.source_ledger import validate_module, verify_generated
    ledger = validate_module(prepared.module)
    if ledger is not None and prepared.subvis:
        raise ValueError('source text profile does not support external generated dependencies')
    if ledger is not None and use_llm:
        raise ValueError('source text profile requires deterministic code generation')
    gen = get_generator(target)
    gen.prepared_context = prepared
    native_method = next((method for kind, members, method, code in _NATIVE_GENERATOR_METHODS
                          if type(gen) is kind and method.__code__ is code
                          and len(vars(kind)) == len(members)
                          and all(vars(kind).get(name) is value for name, value in members)
                          and "generate" not in vars(gen)), None)
    if facts_access is None or native_method is None:
        first, second = gen.generate(prepared.module, prepared.subvis)
    else:
        first, second = native_method(gen, prepared.module, prepared.subvis, facts_access=facts_access)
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
    from ..ir.source_ledger import check_result
    check_result(prepared.module, report, source, header)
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
    facts_access=None,
) -> tuple[str, str | None, dict | None, LoweringReport | None]:
    from ..ir.source_ledger import validate_module
    if validate_module(module) is not None:
        return _producer_native_generate_from_ir(module, subvis, target, use_llm=use_llm,
                                                 ai_client=ai_client, sdk=sdk, facts_access=facts_access)
    from ..application.materials import _producer_call
    return _producer_call('codegen.request',
        lambda: _producer_native_generate_from_ir(module, subvis, target, use_llm=use_llm, ai_client=ai_client, sdk=sdk, facts_access=facts_access),
        lambda: dict(module=module, subvis=subvis, target=target, use_llm=use_llm, sdk=sdk),
        lambda value: dict(result=value, sdk_after=sdk),
    )


def _producer_native_generate_from_ir(
    module: IrModule,
    subvis: list[ConvertedVI],
    target: TargetLanguage,
    *,
    use_llm: bool = False,
    ai_client=None,
    sdk=None,
    facts_access=None,
) -> tuple[str, str | None, dict | None, LoweringReport | None]:
    """Compatibility adapter: (source, header, quality, lowering), including C."""
    options = dict(use_llm=use_llm, ai_client=ai_client)
    if (facts_access is not None and generate_and_assess is _NATIVE_GENERATE_AND_ASSESS
            and generate_and_assess.__code__ is _NATIVE_GENERATE_AND_ASSESS_CODE):
        options["facts_access"] = facts_access
    assessment = generate_and_assess
    prepared = prepare_codegen(module, subvis, sdk=sdk)
    from ..application.materials import _producer_call
    from ..ir.source_ledger import validate_module
    if validate_module(prepared.module) is not None:
        outcome = assessment(prepared, target, **options)
        return outcome.source, outcome.header, outcome.report, outcome.lowering
    outcome = _producer_call(
        "codegen.prepared", lambda: assessment(prepared, target, **options),
        lambda: dict(prepared=prepared, target=target, use_llm=use_llm),
        lambda value: dict(result=value, target=target),
    )
    return outcome.source, outcome.header, outcome.report, outcome.lowering


_NATIVE_GENERATOR_METHODS = tuple((kind, tuple(vars(kind).items()), kind.generate, kind.generate.__code__)
                                  for kind in (PythonGenerator, CGenerator))
_NATIVE_GENERATE_AND_ASSESS = generate_and_assess
_NATIVE_GENERATE_AND_ASSESS_CODE = generate_and_assess.__code__
_NATIVE_GENERATE_FROM_IR = generate_from_ir
_NATIVE_GENERATE_FROM_IR_CODE = generate_from_ir.__code__


from ..common.native_snapshot import capture_native_namespace as _capture_producer_records

_PRODUCER_RECORDS_NATIVE = _capture_producer_records({
    "__name__": __name__,
    "generate_from_ir": generate_from_ir,
    "_producer_native_generate_from_ir": _producer_native_generate_from_ir,
    "generate_and_assess": generate_and_assess,
    "prepare_codegen": prepare_codegen,
    "get_generator": get_generator,
    "TargetLanguage": TargetLanguage,
    "GenerationOutcome": GenerationOutcome,
})
_PRODUCER_RECORDS_NATIVE = (globals(),) + _PRODUCER_RECORDS_NATIVE[1:]
