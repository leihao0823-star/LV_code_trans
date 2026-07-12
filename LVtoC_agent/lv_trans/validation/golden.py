"""Three-level Golden Test + LLM fix loop."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable


class ValidationLevel(str, Enum):
    """Escalating checks: signature → I/O values → persistent state."""

    INTERFACE = "interface"    # connector-pane / generated signature present
    FUNCTIONAL = "functional"  # outputs match expected for given inputs
    STATE = "state"            # shift-register / feedback / action-engine state


@dataclass
class GoldenCase:
    """One VI regression fixture: inputs, expected I/O, optional state."""

    vi_path: str
    inputs: dict
    expected_outputs: dict
    initial_state: dict = field(default_factory=dict)       # seed before run
    expected_final_state: dict = field(default_factory=dict)  # after run
    tolerance: float = 1e-9  # float compare slack for DBL noise


@dataclass
class LevelResult:
    """Pass/fail for a single ValidationLevel."""

    level: str
    passed: bool
    message: str = ""


@dataclass
class GoldenResult:
    """Aggregated result across all levels for one case."""

    case_id: str
    passed: bool
    levels: list[LevelResult] = field(default_factory=list)
    lv_output: dict = field(default_factory=dict)    # LabVIEW reference (optional)
    code_output: dict = field(default_factory=dict)  # generated-code run result
    message: str = ""


class GoldenValidator:
    """
    Level 1 — Interface: connector pane signature match
    Level 2 — Functional: outputs match expected for given inputs
    Level 3 — State: shift register / feedback / action-engine state match

    Exists so codegen regressions are caught before LLM patching burns tokens.
    """

    def __init__(self, cases_path: Path):
        self.cases_path = cases_path

    def load_cases(self) -> list[GoldenCase]:
        """Load golden cases from JSON; missing file → empty (skip, don't crash)."""
        if not self.cases_path.exists():
            return []
        data = json.loads(self.cases_path.read_text(encoding="utf-8"))
        return [GoldenCase(**c) for c in data.get("cases", [])]

    def validate_interface(self, expected_terminals: list, generated_signature: str) -> LevelResult:
        """Cheap gate: ensure a signature string was produced at all."""
        ok = bool(generated_signature) and len(expected_terminals) >= 0
        return LevelResult(ValidationLevel.INTERFACE.value, ok, "signature present" if ok else "missing signature")

    def validate_functional(self, code_out: dict, expected: dict, tol: float) -> LevelResult:
        """Compare outputs with float tolerance for nested clusters/arrays."""
        ok = _compare(code_out, expected, tol)
        return LevelResult(ValidationLevel.FUNCTIONAL.value, ok, "outputs match" if ok else "output mismatch")

    def validate_state(self, final_state: dict, expected_state: dict) -> LevelResult:
        """Skip when case has no state assertions (stateless VIs)."""
        if not expected_state:
            return LevelResult(ValidationLevel.STATE.value, True, "no state assertions")
        ok = final_state == expected_state
        return LevelResult(ValidationLevel.STATE.value, ok, "state match" if ok else "state mismatch")

    def validate_all(
        self,
        case: GoldenCase,
        run_code_fn: Callable,
        generated_signature: str = "",
        expected_terminals: list | None = None,
    ) -> GoldenResult:
        levels: list[LevelResult] = []
        try:
            levels.append(self.validate_interface(expected_terminals or [], generated_signature))
            out = run_code_fn(case.inputs, case.initial_state)
            code_out = out if isinstance(out, dict) else out.get("outputs", {})
            state = out.get("state", {}) if isinstance(out, dict) else {}
            levels.append(self.validate_functional(code_out, case.expected_outputs, case.tolerance))
            levels.append(self.validate_state(state, case.expected_final_state))
            passed = all(l.passed for l in levels)
            return GoldenResult(
                case_id=case.vi_path,
                passed=passed,
                levels=levels,
                code_output=code_out,
            )
        except Exception as exc:
            return GoldenResult(case_id=case.vi_path, passed=False, message=str(exc), levels=levels)

    def run_with_llm_loop(
        self,
        case: GoldenCase,
        run_code_fn: Callable,
        llm_fix_fn: Callable[[str, GoldenResult], str],
        max_rounds: int = 3,
    ) -> GoldenResult:
        """Generator → Golden → LLM Fix → Golden Re-Test."""
        result = self.validate_all(case, run_code_fn)
        for i in range(max_rounds):
            if result.passed:
                break
            fix_hint = llm_fix_fn(f"round_{i}", result)
            result.message = f"llm_fix applied: {fix_hint[:80]}"
            result = self.validate_all(case, run_code_fn)
        return result

    def save_report(self, results: list[GoldenResult], path: Path) -> None:
        path.write_text(json.dumps([asdict(r) for r in results], ensure_ascii=False, indent=2), encoding="utf-8")


def _compare(actual: dict, expected: dict, tol: float) -> bool:
    for k, v in expected.items():
        if k not in actual:
            return False
        a = actual[k]
        if isinstance(v, dict) and isinstance(a, dict):
            if not _compare_cluster(a, v, tol):
                return False
        elif isinstance(v, list) and isinstance(a, list):
            if not _compare_array(a, v, tol):
                return False
        elif isinstance(v, (int, float)) and isinstance(a, (int, float)):
            if abs(a - v) > tol:
                return False
        elif a != v:
            return False
    return True


def _compare_array(actual: list, expected: list, tol: float) -> bool:
    if len(actual) != len(expected):
        return False
    for av, ev in zip(actual, expected):
        if isinstance(ev, (int, float)) and isinstance(av, (int, float)):
            if abs(av - ev) > tol:
                return False
        elif av != ev:
            return False
    return True


def _compare_cluster(actual: dict, expected: dict, tol: float) -> bool:
    return _compare(actual, expected, tol)


def validate_state_sequence(states: list[dict], expected: list[dict]) -> LevelResult:
    """Shift Register / Action Engine: verify state after N consecutive calls."""
    if len(states) != len(expected):
        return LevelResult(ValidationLevel.STATE.value, False, "state sequence length mismatch")
    for i, (s, e) in enumerate(zip(states, expected)):
        if s != e:
            return LevelResult(ValidationLevel.STATE.value, False, f"state mismatch at step {i}")
    return LevelResult(ValidationLevel.STATE.value, True, "state sequence match")
