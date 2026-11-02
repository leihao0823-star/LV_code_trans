"""Reusable LabVIEW/generated-Python behavior comparison helpers."""

from __future__ import annotations

import argparse
import importlib.util
import hashlib
import inspect
import json
import math
import re
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

from ..contracts.generated_result import decode_generated_result


def parse_assignment(raw: str) -> tuple[str, Any]:
    """Parse one CLI ``NAME=JSON_VALUE`` assignment."""

    name, separator, value = raw.partition("=")
    if not separator or not name.strip():
        raise argparse.ArgumentTypeError("expected NAME=JSON_VALUE")
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid JSON value for {name.strip()}: {exc}"
        ) from exc
    return name.strip(), parsed


def parse_case(raw: str) -> dict[str, Any]:
    """Parse a behavior case from a JSON object or one assignment."""

    if "=" in raw and not raw.lstrip().startswith("{"):
        name, value = parse_assignment(raw)
        return {name: value}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid case JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("each --case must be a JSON object")
    return {str(key): value for key, value in parsed.items()}


def normalized_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def load_generated_function(module_path: Path, function_name: str) -> Callable[..., Any]:
    """Import one generated module and return the named callable."""

    spec = importlib.util.spec_from_file_location(
        "lv_trans_behavior_target", module_path.resolve()
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load generated module: {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fn = getattr(module, function_name, None)
    if not callable(fn):
        raise RuntimeError(f"generated function not found: {function_name}")
    return fn


def run_generated(
    fn: Callable[..., Any],
    inputs: dict[str, Any],
    output_names: list[str],
) -> dict[str, Any]:
    """Call generated Python using normalized LabVIEW input names."""

    value = fn(**_generated_kwargs(fn, inputs))
    if len(output_names) == 1:
        return {output_names[0]: value}
    kind = type(value)
    if kind is not tuple and kind is not list:
        raise RuntimeError(
            f"generated output arity mismatch: expected {len(output_names)}, got unsupported value"
        )
    if len(value) != len(output_names):
        raise RuntimeError(
            f"generated output arity mismatch: expected {len(output_names)}, "
            f"got {type(value).__name__}"
        )
    return dict(zip(output_names, value))


def _generated_kwargs(fn: Callable[..., Any], inputs: dict[str, Any]) -> dict[str, Any]:
    by_normalized = {normalized_name(name): value for name, value in inputs.items()}
    kwargs: dict[str, Any] = {}
    for name in inspect.signature(fn).parameters:
        key = normalized_name(name)
        if key not in by_normalized:
            raise RuntimeError(f"no LabVIEW input matches generated parameter: {name}")
        kwargs[name] = by_normalized[key]
    return kwargs


def validate_generated_inputs(fn: Callable[..., Any], cases: list[dict[str, Any]]) -> None:
    """Bind every prepared case before any host call; not a LabVIEW ABI proof."""
    signature = inspect.signature(fn)
    for inputs in cases:
        signature.bind(**_generated_kwargs(fn, inputs))


def _valid_tolerance(value: Any) -> bool:
    return (type(value) is int and value >= 0) or (
        type(value) is float and math.isfinite(value) and value >= 0)


def _copy_behavior_value(value: Any) -> Any:
    kind = type(value)
    if kind is dict:
        if any(type(key) is not str for key in value):
            raise ValueError("behavior mapping keys must be strings")
        return {key: _copy_behavior_value(item) for key, item in value.items()}
    if kind is list or kind is tuple:
        copied = [_copy_behavior_value(item) for item in value]
        return tuple(copied) if kind is tuple else copied
    if value is None or kind is bool or kind is int or kind is str:
        return value
    if kind is float and math.isfinite(value):
        return value
    raise ValueError("unsupported or nonfinite behavior value")


def prepare_behavior_cases(
    *, output_names: list[str], cases: list[dict[str, Any]],
    rel_tol: float = 1e-9, abs_tol: float = 1e-12,
) -> list[dict[str, Any]]:
    """Validate and copy comparison configuration without loading or calling code."""
    if (type(output_names) is not list or not output_names
            or any(type(name) is not str or not name.strip() for name in output_names)
            or len(set(output_names)) != len(output_names)):
        raise ValueError("behavior outputs must be nonempty unique names")
    if not _valid_tolerance(rel_tol) or not _valid_tolerance(abs_tol):
        raise ValueError("behavior tolerances must be finite nonnegative numbers")
    if type(cases) is not list or any(type(case) is not dict for case in cases):
        raise ValueError("behavior cases must be a list of input dictionaries")
    try:
        prepared = _copy_behavior_value(cases or [{}])
    except RecursionError as exc:
        raise ValueError("recursive behavior input") from exc
    for inputs in prepared:
        names = [normalized_name(name) for name in inputs]
        if any(not name for name in names) or len(set(names)) != len(names):
            raise ValueError("behavior input names must normalize uniquely")
    return prepared


def values_match(
    left: Any,
    right: Any,
    *,
    rel_tol: float = 1e-9,
    abs_tol: float = 1e-12,
) -> bool:
    """Compare finite built-in values without bool/integer identity coercion."""
    if not _valid_tolerance(rel_tol) or not _valid_tolerance(abs_tol):
        return False
    try:
        return _values_match(left, right, Fraction(rel_tol), Fraction(abs_tol))
    except RecursionError:
        return False


def _values_match(left: Any, right: Any, rel_tol: Fraction, abs_tol: Fraction) -> bool:
    left_type, right_type = type(left), type(right)
    if left_type is bool or right_type is bool:
        return left_type is right_type and left is right
    if left_type is int and right_type is int:
        return left == right
    if (left_type is int or left_type is float) and (right_type is int or right_type is float):
        if (left_type is float and not math.isfinite(left)) or (
                right_type is float and not math.isfinite(right)):
            return False
        if left_type is float and right_type is float:
            try:
                return math.isclose(left, right, rel_tol=rel_tol, abs_tol=abs_tol)
            except OverflowError:
                # Exact integer tolerances can exceed the float conversion range.
                pass
        a, b = Fraction(left), Fraction(right)
        return abs(a - b) <= max(abs_tol, rel_tol * max(abs(a), abs(b)))
    if (left_type is list or left_type is tuple) and (right_type is list or right_type is tuple):
        return len(left) == len(right) and all(
            _values_match(a, b, rel_tol, abs_tol)
            for a, b in zip(left, right)
        )
    if left_type is dict and right_type is dict:
        if any(type(key) is not str for key in left) or any(type(key) is not str for key in right):
            return False
        return left.keys() == right.keys() and all(
            _values_match(left[key], right[key], rel_tol, abs_tol)
            for key in left
        )
    if left_type is str and right_type is str:
        return left == right
    return left is None and right is None


def run_behavior_cases(
    *,
    client: Any,
    vi_path: Path,
    python_module: Path,
    function_name: str,
    output_names: list[str],
    cases: list[dict[str, Any]],
    timeout_seconds: float | None = None,
    rel_tol: float = 1e-9,
    abs_tol: float = 1e-12,
) -> dict[str, Any]:
    """Run curated inputs in LabVIEW and generated Python, preserving evidence."""

    if type(function_name) is not str or not function_name.isidentifier():
        raise ValueError("behavior function name must be an identifier")
    prepared = prepare_behavior_cases(output_names=output_names, cases=cases,
                                      rel_tol=rel_tol, abs_tol=abs_tol)
    output_names = list(output_names)
    identities = [_behavior_run_identity(str(vi_path) + "#" + str(index), function_name,
                    inputs, output_names, rel_tol, abs_tol)
                  for index, inputs in enumerate(prepared)]
    fn = load_generated_function(python_module, function_name)
    validate_generated_inputs(fn, prepared)
    rows: list[dict[str, Any]] = []
    for index, inputs in enumerate(prepared):
        labview_outputs = client.run_vi(
            vi_path,
            _copy_behavior_value(inputs),
            list(output_names),
            timeout_seconds=timeout_seconds,
        )
        generated_outputs = run_generated(fn, _copy_behavior_value(inputs), output_names)
        rows.append(
            {
                "inputs": inputs,
                "labview_outputs": labview_outputs,
                "generated_outputs": generated_outputs,
                "match": _behavior_outputs_match(
                    labview_outputs,
                    generated_outputs,
                    identities[index],
                    rel_tol=rel_tol,
                    abs_tol=abs_tol,
                ),
            }
        )
    return {
        "status": "passed" if all(row["match"] for row in rows) else "mismatch",
        "vi": str(vi_path.resolve()),
        "python_module": str(python_module.resolve()),
        "function": function_name,
        "outputs": list(output_names),
        "cases": rows,
        "all_match": all(row["match"] for row in rows),
    }


def _behavior_run_identity(case_id, entrypoint, inputs, output_names, rel_tol, abs_tol):
    """Bind prepared comparison data before either callback; no source authority."""
    def material(value):
        kind = type(value)
        if kind is dict:
            if any(type(key) is not str for key in value):
                raise ValueError("behavior mapping keys must be strings")
            return ["dict", [[key, material(child)] for key, child in value.items()]]
        if kind is list or kind is tuple:
            return ["list" if kind is list else "tuple", [material(child) for child in value]]
        if value is None:
            return ["none"]
        if kind is bool:
            return ["bool", value]
        if kind is int:
            return ["int", format(value, "x")]
        if kind is str:
            return ["str", value]
        if kind is float and math.isfinite(value):
            return ["float", value.hex()]
        raise ValueError("unsupported or nonfinite behavior value")

    payload = ["named-outputs-v0", case_id, entrypoint, material(inputs),
               list(output_names), material(rel_tol), material(abs_tol)]
    raw = json.dumps(payload, ensure_ascii=True, allow_nan=False,
                     separators=(",", ":")).encode("utf-8")
    return case_id, entrypoint, hashlib.sha256(raw).hexdigest()


def _behavior_outputs_match(labview_outputs, generated_outputs, identity, *, rel_tol, abs_tol):
    """Use the declared legacy named-output ABI in both behavior consumers."""
    case_id, entrypoint, case_digest = identity
    try:
        reference = decode_generated_result(labview_outputs, result_format="named-outputs-v0",
            case_id=case_id, entrypoint=entrypoint, case_digest=case_digest, role="labview")
        generated = decode_generated_result(generated_outputs, result_format="named-outputs-v0",
            case_id=case_id, entrypoint=entrypoint, case_digest=case_digest, role="code")
    except ValueError:
        return False
    return values_match(reference.outputs, generated.outputs, rel_tol=rel_tol, abs_tol=abs_tol)
