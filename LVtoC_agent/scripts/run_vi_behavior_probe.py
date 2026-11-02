#!/usr/bin/env python3
"""Run a real LabVIEW VI with named inputs and read named outputs."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lv_trans.bridge.client import ViAdvisorClient
from lv_trans.validation.behavior import (
    _copy_behavior_value,
    _behavior_run_identity as _prepare_run_identity,
    _behavior_outputs_match as _compare_run_outputs,
    load_generated_function as _load_generated_function,
    parse_assignment as _parse_assignment,
    parse_case as _parse_case,
    prepare_behavior_cases as _prepare_behavior_cases,
    run_generated as _run_generated,
    validate_generated_inputs as _validate_generated_inputs,
    values_match as _values_match,
)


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
    cases = [{**base_inputs, **case} for case in args.case or [{}]]
    if args.python_module is not None:
        if not args.function.isidentifier():
            parser.error("behavior function name must be an identifier")
        try:
            cases = _prepare_behavior_cases(output_names=args.output, cases=cases,
                                            rel_tol=args.rel_tol, abs_tol=args.abs_tol)
        except ValueError as exc:
            parser.error(str(exc))
    generated_fn = (
        _load_generated_function(args.python_module, args.function)
        if args.python_module is not None
        else None
    )
    if generated_fn is not None:
        try:
            _validate_generated_inputs(generated_fn, cases)
        except (RuntimeError, TypeError, ValueError) as exc:
            parser.error(str(exc))
    comparison_identities = ([
        _prepare_run_identity(str(args.vi_path) + "#" + str(index), args.function,
                              inputs, args.output, args.rel_tol, args.abs_tol)
        for index, inputs in enumerate(cases)
    ] if generated_fn is not None else [])
    client = ViAdvisorClient()
    rows: list[dict[str, Any]] = []
    try:
        for case_index, case in enumerate(cases):
            inputs = case
            outputs = client.run_vi(
                args.vi_path,
                _copy_behavior_value(inputs) if generated_fn is not None else inputs,
                list(args.output) if generated_fn is not None else args.output,
                timeout_seconds=args.timeout,
            )
            row: dict[str, Any] = {"inputs": inputs, "labview_outputs": outputs}
            if generated_fn is not None:
                generated = _run_generated(generated_fn, _copy_behavior_value(inputs), args.output)
                row["generated_outputs"] = generated
                row["match"] = _compare_run_outputs(
                    outputs,
                    generated,
                    comparison_identities[case_index],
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
