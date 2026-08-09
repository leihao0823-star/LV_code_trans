"""Reusable LabVIEW/generated-Python behavior comparison helpers."""

from __future__ import annotations

import argparse
import importlib.util
import inspect
import json
import math
import re
from pathlib import Path
from typing import Any, Callable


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

    by_normalized = {normalized_name(name): value for name, value in inputs.items()}
    kwargs: dict[str, Any] = {}
    for name in inspect.signature(fn).parameters:
        key = normalized_name(name)
        if key not in by_normalized:
            raise RuntimeError(f"no LabVIEW input matches generated parameter: {name}")
        kwargs[name] = by_normalized[key]
    value = fn(**kwargs)
    if len(output_names) == 1:
        return {output_names[0]: value}
    if not isinstance(value, (tuple, list)) or len(value) != len(output_names):
        raise RuntimeError(
            f"generated output arity mismatch: expected {len(output_names)}, "
            f"got {type(value).__name__}"
        )
    return dict(zip(output_names, value))


def values_match(
    left: Any,
    right: Any,
    *,
    rel_tol: float = 1e-9,
    abs_tol: float = 1e-12,
) -> bool:
    """Recursively compare scalar, sequence, and cluster-like values."""

    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return math.isclose(float(left), float(right), rel_tol=rel_tol, abs_tol=abs_tol)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            values_match(a, b, rel_tol=rel_tol, abs_tol=abs_tol)
            for a, b in zip(left, right)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            values_match(left[key], right[key], rel_tol=rel_tol, abs_tol=abs_tol)
            for key in left
        )
    return left == right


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

    fn = load_generated_function(python_module, function_name)
    rows: list[dict[str, Any]] = []
    for case in cases or [{}]:
        inputs = {str(name): value for name, value in case.items()}
        labview_outputs = client.run_vi(
            vi_path,
            inputs,
            output_names,
            timeout_seconds=timeout_seconds,
        )
        generated_outputs = run_generated(fn, inputs, output_names)
        rows.append(
            {
                "inputs": inputs,
                "labview_outputs": labview_outputs,
                "generated_outputs": generated_outputs,
                "match": values_match(
                    labview_outputs,
                    generated_outputs,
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
