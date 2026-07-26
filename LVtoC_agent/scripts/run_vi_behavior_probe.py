#!/usr/bin/env python3
"""Run a real LabVIEW VI with named inputs and read named outputs."""

from __future__ import annotations

import argparse
import importlib.util
import inspect
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.bridge.client import ViAdvisorClient


def _parse_assignment(raw: str) -> tuple[str, Any]:
    name, sep, value = raw.partition("=")
    if not sep or not name.strip():
        raise argparse.ArgumentTypeError("expected NAME=JSON_VALUE")
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid JSON value for {name.strip()}: {exc}") from exc
    return name.strip(), parsed


def _parse_case(raw: str) -> dict[str, Any]:
    if "=" in raw and not raw.lstrip().startswith("{"):
        name, value = _parse_assignment(raw)
        return {name: value}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid case JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("each --case must be a JSON object")
    return {str(key): value for key, value in parsed.items()}


def _normalized_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _load_generated_function(module_path: Path, function_name: str):
    spec = importlib.util.spec_from_file_location("lv_trans_behavior_target", module_path.resolve())
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load generated module: {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fn = getattr(module, function_name, None)
    if not callable(fn):
        raise RuntimeError(f"generated function not found: {function_name}")
    return fn


def _run_generated(fn, inputs: dict[str, Any], output_names: list[str]) -> dict[str, Any]:
    by_normalized = {_normalized_name(name): value for name, value in inputs.items()}
    kwargs: dict[str, Any] = {}
    for name in inspect.signature(fn).parameters:
        key = _normalized_name(name)
        if key not in by_normalized:
            raise RuntimeError(f"no LabVIEW input matches generated parameter: {name}")
        kwargs[name] = by_normalized[key]
    value = fn(**kwargs)
    if len(output_names) == 1:
        return {output_names[0]: value}
    if not isinstance(value, (tuple, list)) or len(value) != len(output_names):
        raise RuntimeError(
            f"generated output arity mismatch: expected {len(output_names)}, got {type(value).__name__}"
        )
    return dict(zip(output_names, value))


def _values_match(left: Any, right: Any, *, rel_tol: float, abs_tol: float) -> bool:
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return math.isclose(float(left), float(right), rel_tol=rel_tol, abs_tol=abs_tol)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _values_match(a, b, rel_tol=rel_tol, abs_tol=abs_tol)
            for a, b in zip(left, right)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _values_match(left[key], right[key], rel_tol=rel_tol, abs_tol=abs_tol)
            for key in left
        )
    return left == right


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Run a real VI for behavior validation")
    parser.add_argument("vi_path", type=Path)
    parser.add_argument(
        "--input",
        action="append",
        default=[],
        type=_parse_assignment,
        metavar="NAME=JSON",
        help="Base named input; repeatable",
    )
    parser.add_argument(
        "--case",
        action="append",
        default=[],
        type=_parse_case,
        metavar="JSON_OBJECT|NAME=JSON",
        help="Input case merged over --input; repeatable",
    )
    parser.add_argument(
        "--output",
        action="append",
        required=True,
        metavar="NAME",
        help="Named indicator to read; repeatable",
    )
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("--report", type=Path, default=None, help="Optional JSON report path")
    parser.add_argument("--python-module", type=Path, default=None)
    parser.add_argument("--function", default=None, help="Generated Python function to compare")
    parser.add_argument("--rel-tol", type=float, default=1e-9)
    parser.add_argument("--abs-tol", type=float, default=1e-12)
    args = parser.parse_args()
    if (args.python_module is None) != (args.function is None):
        parser.error("--python-module and --function must be supplied together")

    def emit(payload: dict[str, Any]) -> None:
        rendered = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        if args.report is not None:
            report = args.report.resolve()
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(rendered + "\n", encoding="utf-8")
        print(rendered)

    base_inputs = dict(args.input)
    cases = args.case or [{}]
    generated_fn = (
        _load_generated_function(args.python_module, args.function)
        if args.python_module is not None
        else None
    )
    client = ViAdvisorClient()
    rows: list[dict[str, Any]] = []
    try:
        for case in cases:
            inputs = {**base_inputs, **case}
            outputs = client.run_vi(
                args.vi_path,
                inputs,
                args.output,
                timeout_seconds=args.timeout,
            )
            row: dict[str, Any] = {"inputs": inputs, "labview_outputs": outputs}
            if generated_fn is not None:
                generated = _run_generated(generated_fn, inputs, args.output)
                row["generated_outputs"] = generated
                row["match"] = _values_match(
                    outputs,
                    generated,
                    rel_tol=args.rel_tol,
                    abs_tol=args.abs_tol,
                )
            rows.append(row)
        payload = {
            "vi": str(args.vi_path.resolve()),
            "cases": rows,
            "restart_count": client.restart_count,
            "last_restart_reason": client.last_restart_reason,
        }
        if generated_fn is not None:
            payload["python_module"] = str(args.python_module.resolve())
            payload["function"] = args.function
            payload["all_match"] = all(row["match"] for row in rows)
        emit(payload)
        return 0 if payload.get("all_match", True) else 2
    except Exception as exc:
        emit(
            {
                "vi": str(args.vi_path.resolve()),
                "error": str(exc),
                "restart_count": client.restart_count,
                "last_restart_reason": client.last_restart_reason,
            }
        )
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
