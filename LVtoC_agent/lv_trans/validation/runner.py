"""Run Golden Test: LabVIEW COM vs generated code (when available)."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from .golden import GoldenCase, GoldenResult, GoldenValidator


def run_golden_for_vi(
    case: GoldenCase,
    *,
    run_lv_fn: Optional[Callable] = None,
    run_code_fn: Optional[Callable] = None,
    generated_signature: str = "",
) -> GoldenResult:
    """
    Level 1 Interface — always if signature provided.
    Level 2/3 Functional/State — require run_code_fn; LV compare if run_lv_fn set.
    """
    validator = GoldenValidator(Path("__noop__"))

    if run_code_fn is None:
        return GoldenResult(
            case_id=case.vi_path,
            passed=False,
            message="run_code_fn not configured",
        )

    result = validator.validate_all(
        case,
        run_code_fn,
        generated_signature=generated_signature,
    )

    if run_lv_fn is not None:
        try:
            lv_out = run_lv_fn(case.inputs, case.initial_state)
            from .golden import LevelResult
            functional = validator.validate_functional(
                lv_out if isinstance(lv_out, dict) else lv_out.get("outputs", {}),
                case.expected_outputs,
                case.tolerance,
            )
            if not functional.passed:
                result.passed = False
                result.message = "LabVIEW output mismatch"
        except Exception as exc:
            result.passed = False
            result.message = f"LabVIEW run failed: {exc}"

    return result


def noop_code_runner(_inputs: dict, _state: dict | None = None) -> dict:
    return {"outputs": {}, "state": {}}
