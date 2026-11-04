"""Three-level Golden Test + LLM fix loop."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import Callable

from ..contracts.generated_result import GeneratedRunResult, decode_generated_result

from ..common.output import write_output_text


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




@dataclass(frozen=True)
class _PreparedGoldenCase:
    case_json: str
    signature_json: str
    result_format: str
    case_digest: str
    entrypoint: str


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

    def validate_interface(
        self, expected_terminals: list, generated_signature: str, *, expected_entrypoint: str = "",
    ) -> LevelResult:
        """Match explicit interface declarations, without executing source text."""
        try:
            _interface_contract(expected_terminals, generated_signature, expected_entrypoint)
        except (ValueError, TypeError, RecursionError) as exc:
            return LevelResult(ValidationLevel.INTERFACE.value, False, str(exc))
        return LevelResult(ValidationLevel.INTERFACE.value, True, "declared interface matches")

    def validate_functional(self, code_out: dict, expected: dict, tol: float) -> LevelResult:
        """Compare outputs with float tolerance for nested clusters/arrays."""
        ok = _compare(code_out, expected, tol)
        return LevelResult(ValidationLevel.FUNCTIONAL.value, ok, "outputs match" if ok else "output mismatch")

    def validate_state(self, final_state: dict, expected_state: dict) -> LevelResult:
        """Skip when case has no state assertions (stateless VIs)."""
        if type(final_state) is not dict or type(expected_state) is not dict:
            return LevelResult(ValidationLevel.STATE.value, False, "states must be dicts")
        if not expected_state:
            return LevelResult(ValidationLevel.STATE.value, True, "no state assertions")
        ok = _compare(final_state, expected_state, 0, project_keys=False)
        return LevelResult(ValidationLevel.STATE.value, ok, "state match" if ok else "state mismatch")

    def prepare_case(
        self, case: GoldenCase, generated_signature: str, expected_terminals: list | None,
        *, expected_entrypoint: str = "", result_format: str = "flat-v0",
    ) -> _PreparedGoldenCase:
        """Freeze local input and oracle data before any callback."""
        if type(case) is not GoldenCase or type(case.vi_path) is not str or not case.vi_path:
            raise ValueError("invalid GoldenCase identity")
        if any(type(value) is not dict for value in (
            case.inputs, case.initial_state, case.expected_outputs, case.expected_final_state,
        )):
            raise ValueError("case inputs, outputs and states must be dicts")
        if not case.expected_outputs and not case.expected_final_state:
            raise ValueError("no output or state assertions")
        if not _valid_tolerance(case.tolerance):
            raise ValueError("invalid tolerance")
        if type(result_format) is not str or result_format not in ("flat-v0", "envelope-v1"):
            raise ValueError("unsupported result format")
        signature = _interface_contract(expected_terminals, generated_signature, expected_entrypoint)
        data = {name: _copy_json_value(getattr(case, name)) for name in (
            "vi_path", "inputs", "expected_outputs", "initial_state", "expected_final_state", "tolerance",
        )}
        inputs = {t["name"] for t in signature["terminals"] if t["direction"] in ("input", "inout")}
        outputs = {t["name"] for t in signature["terminals"] if t["direction"] in ("output", "inout")}
        if set(data["inputs"]) != inputs or not set(data["expected_outputs"]).issubset(outputs):
            raise ValueError("case terminal names do not match declaration")
        material = {"schema_version": 1, "case": data, "interface": signature, "result_format": result_format}
        return _PreparedGoldenCase(_canonical_json(data), _canonical_json(signature), result_format,
                                  hashlib.sha256(_canonical_json(material).encode("utf-8")).hexdigest(),
                                  expected_entrypoint)

    def validate_all(
        self, case: GoldenCase, run_code_fn: Callable, generated_signature: str = "",
        expected_terminals: list | None = None, *, expected_entrypoint: str = "",
        result_format: str = "flat-v0",
    ) -> GoldenResult:
        try:
            if not callable(run_code_fn):
                raise ValueError("run_code_fn not configured")
            prepared = self.prepare_case(case, generated_signature, expected_terminals,
                                         expected_entrypoint=expected_entrypoint, result_format=result_format)
        except Exception as exc:
            return GoldenResult(_case_id(case), False, message=str(exc))
        return self._run_prepared(prepared, run_code_fn)

    def _run_prepared(self, prepared: _PreparedGoldenCase, run_fn: Callable, *, role: str = "code") -> GoldenResult:
        """Execute an already checked local callback; this is not a qualified runner."""
        case = GoldenCase(**json.loads(prepared.case_json))
        levels = [LevelResult(ValidationLevel.INTERFACE.value, True, "declared interface matches")]
        try:
            out = run_fn(_copy_json_value(case.inputs), _copy_json_value(case.initial_state))
            decoded = _decode_result(out, prepared, case.vi_path, role)
            levels.append(self.validate_functional(decoded.outputs, case.expected_outputs, case.tolerance))
            levels.append(self.validate_state(decoded.state, case.expected_final_state))
            passed = all(item.passed for item in levels)
            return GoldenResult(case.vi_path, passed, levels=levels,
                                code_output=_snapshot_diagnostic(decoded.outputs),
                                message="" if passed else "output or state mismatch")
        except Exception as exc:
            return GoldenResult(case.vi_path, False, levels=levels, message=str(exc))

    def run_with_llm_loop(
        self, case: GoldenCase, run_code_fn: Callable,
        llm_fix_fn: Callable[[str, GoldenResult], str], max_rounds: int = 3, *,
        generated_signature: str = "", expected_terminals: list | None = None,
        expected_entrypoint: str = "", result_format: str = "flat-v0",
    ) -> GoldenResult:
        """Retry only with one frozen local contract; no implicit authorization."""
        try:
            if not callable(run_code_fn) or not callable(llm_fix_fn):
                raise ValueError("code and fix callbacks must be callable")
            if type(max_rounds) is not int or max_rounds < 0:
                raise ValueError("max_rounds must be a nonnegative integer")
            prepared = self.prepare_case(case, generated_signature, expected_terminals,
                                         expected_entrypoint=expected_entrypoint, result_format=result_format)
        except Exception as exc:
            return GoldenResult(_case_id(case), False, message=str(exc))
        result = self._run_prepared(prepared, run_code_fn)
        for i in range(max_rounds):
            if result.passed:
                break
            llm_fix_fn(f"round_{i}", result)
            result = self._run_prepared(prepared, run_code_fn)
        return result

    def save_report(self, results: list[GoldenResult], path: Path) -> None:
        write_output_text(path, json.dumps([asdict(r) for r in results], ensure_ascii=False, indent=2), encoding="utf-8")


def _case_id(case) -> str:
    return case.vi_path if type(case) is GoldenCase and type(case.vi_path) is str else ""


def _mapping(value, message: str) -> dict:
    if type(value) is not dict:
        raise ValueError(message + " must be a dict")
    if any(type(key) is not str for key in value):
        raise ValueError(message + " keys must be strings")
    return value


def _copy_json_value(value):
    kind = type(value)
    if kind is dict:
        return {key: _copy_json_value(item) for key, item in _mapping(value, "value").items()}
    if kind is list:
        return [_copy_json_value(item) for item in value]
    if value is None or kind in (bool, int, str):
        return value
    if kind is float and math.isfinite(value):
        return value
    raise ValueError("unsupported or nonfinite contract value")


def _snapshot_diagnostic(value, memo=None):
    # Legacy projection ignores opaque extra values; do not invoke their hooks.
    if memo is None:
        memo = {}
    if type(value) not in (dict, list):
        return value
    if type(value) is dict and any(type(key) is not str for key in value):
        return value
    if id(value) in memo:
        return memo[id(value)]
    result = {} if type(value) is dict else []
    memo[id(value)] = result
    if type(value) is dict:
        result.update((key, _snapshot_diagnostic(item, memo)) for key, item in value.items())
    else:
        result.extend(_snapshot_diagnostic(item, memo) for item in value)
    return result


def _canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _terminals(value) -> list:
    if type(value) is not list:
        raise ValueError("terminals must be an explicit list")
    seen = set()
    for item in value:
        _mapping(item, "terminal")
        if set(item) != {"name", "dtype", "direction"}:
            raise ValueError("invalid terminal fields")
        if any(type(item[key]) is not str or not item[key] for key in ("name", "dtype", "direction")):
            raise ValueError("invalid terminal values")
        if item["name"] in seen or item["direction"] not in ("input", "output", "inout"):
            raise ValueError("duplicate terminal or invalid direction")
        seen.add(item["name"])
    return value


def _interface_contract(expected_terminals, generated_signature, expected_entrypoint) -> dict:
    if type(expected_entrypoint) is not str or not expected_entrypoint.isidentifier():
        raise ValueError("expected entrypoint must be explicit")
    expected = _terminals(expected_terminals)
    if type(generated_signature) is not str:
        raise ValueError("signature must be schema 1 JSON")
    signature = _mapping(json.loads(generated_signature, object_pairs_hook=_unique_object), "signature")
    if set(signature) != {"schema_version", "entrypoint", "terminals"}:
        raise ValueError("invalid signature fields")
    if type(signature["schema_version"]) is not int or signature["schema_version"] != 1:
        raise ValueError("unsupported signature schema")
    entrypoint = signature["entrypoint"]
    if type(entrypoint) is not str or entrypoint != expected_entrypoint:
        raise ValueError("entrypoint mismatch")
    actual = _terminals(signature["terminals"])
    if actual != expected:
        raise ValueError("terminal declaration mismatch")
    return signature


def _decode_result(out, prepared: _PreparedGoldenCase, case_id: str, role: str) -> GeneratedRunResult:
    return decode_generated_result(out, result_format=prepared.result_format, case_id=case_id,
                                   entrypoint=prepared.entrypoint, case_digest=prepared.case_digest,
                                   role=role)


def _valid_tolerance(tol: float) -> bool:
    if type(tol) not in (int, float):
        return False
    try:
        return math.isfinite(tol) and tol >= 0
    except OverflowError:
        return False


def _values_equal(actual, expected, tol: float, project_keys: bool) -> bool:
    actual_type, expected_type = type(actual), type(expected)
    if actual_type is dict and expected_type is dict:
        if any(type(key) is not str for key in actual) or any(type(key) is not str for key in expected):
            return False
        if not project_keys and actual.keys() != expected.keys():
            return False
        return all(key in actual and _values_equal(actual[key], value, tol, project_keys)
                   for key, value in expected.items())
    if actual_type is list and expected_type is list:
        return len(actual) == len(expected) and all(
            _values_equal(a, e, tol, project_keys) for a, e in zip(actual, expected))
    if actual_type is bool or expected_type is bool:
        return actual_type is expected_type and actual is expected
    if actual_type is int and expected_type is int:
        return actual == expected
    if actual_type in (int, float) and expected_type in (int, float):
        if (actual_type is float and not math.isfinite(actual)) or (
            expected_type is float and not math.isfinite(expected)
        ):
            return False
        return abs(Fraction(actual) - Fraction(expected)) <= Fraction(tol)
    if actual_type is str and expected_type is str:
        return actual == expected
    return actual is None and expected is None


def _compare(actual: dict, expected: dict, tol: float, *, project_keys: bool = True) -> bool:
    if type(actual) is not dict or type(expected) is not dict or not _valid_tolerance(tol):
        return False
    try:
        return _values_equal(actual, expected, tol, project_keys)
    except (OverflowError, RecursionError):
        return False


def _compare_array(actual: list, expected: list, tol: float) -> bool:
    if type(actual) is not list or type(expected) is not list or not _valid_tolerance(tol):
        return False
    try:
        return _values_equal(actual, expected, tol, True)
    except (OverflowError, RecursionError):
        return False


def _compare_cluster(actual: dict, expected: dict, tol: float) -> bool:
    return _compare(actual, expected, tol)


def validate_state_sequence(states: list[dict], expected: list[dict]) -> LevelResult:
    """Shift Register / Action Engine: verify state after N consecutive calls."""
    if type(states) is not list or type(expected) is not list:
        return LevelResult(ValidationLevel.STATE.value, False, "state sequences must be lists")
    if len(states) != len(expected):
        return LevelResult(ValidationLevel.STATE.value, False, "state sequence length mismatch")
    for i, (s, e) in enumerate(zip(states, expected)):
        if not _compare(s, e, 0, project_keys=False):
            return LevelResult(ValidationLevel.STATE.value, False, f"state mismatch at step {i}")
    return LevelResult(ValidationLevel.STATE.value, True, "state sequence match")
