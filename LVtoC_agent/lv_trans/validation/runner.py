"""Run Golden Test: LabVIEW COM vs generated code (when available)."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from .golden import GoldenCase, GoldenResult, GoldenValidator, LevelResult, _case_id


def run_golden_for_vi(
    case: GoldenCase,
    *,
    run_lv_fn: Optional[Callable] = None,
    run_code_fn: Optional[Callable] = None,
    generated_signature: str = "",
    expected_terminals: list | None = None,
    expected_entrypoint: str = "",
    result_format: str = "flat-v0",
) -> GoldenResult:
    """Check one frozen local contract before either callback; no runner qualification."""
    validator = GoldenValidator(Path("__noop__"))
    try:
        if not callable(run_code_fn):
            raise ValueError("run_code_fn not configured")
        if run_lv_fn is not None and not callable(run_lv_fn):
            raise ValueError("run_lv_fn must be callable")
        prepared = validator.prepare_case(case, generated_signature, expected_terminals,
                                          expected_entrypoint=expected_entrypoint, result_format=result_format)
    except Exception as exc:
        return GoldenResult(_case_id(case), False, message=str(exc))
    result = validator._run_prepared(prepared, run_code_fn)
    if not result.passed or run_lv_fn is None:
        return result
    reference = validator._run_prepared(prepared, run_lv_fn, role="labview")
    result.lv_output = reference.code_output
    result.levels.extend(LevelResult("labview." + item.level, item.passed, item.message)
                         for item in reference.levels)
    if not reference.passed:
        result.passed = False
        result.message = "LabVIEW validation failed: " + reference.message
    return result


def noop_code_runner(_inputs: dict, _state: dict | None = None) -> dict:
    return {"outputs": {}, "state": {}}
