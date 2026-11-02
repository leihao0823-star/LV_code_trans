"""Run explicit test layers with the existing process audit guard.

Markers describe verification targets; they do not qualify an OS runner or
sandbox arbitrary native code. Real environment execution is deliberately absent.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import traceback
from typing import Any, Dict, List, Optional


ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = {
    "labview": [
        "Explicit authorization for an existing LabVIEW version/bitness and named VI",
        "Attach-only scope and W1 memory/disk source identity receipt",
    ],
    "qualified_runner": [
        "Existing qualified immutable OS-isolated profile and pinned compiler/interpreter",
        "Network denial, timeout/cancellation and actual process exit evidence",
    ],
    "model_service": [
        "Explicit authorization for a limited service/profile and frozen configuration",
        "Ephemeral credential lease handled outside this offline entry; no secret values in receipts",
    ],
    "native_gui": [
        "Explicit machine/UI authorization and named native GUI scope",
        "Actual native UI evidence; fake widgets/jsdom do not qualify",
    ],
}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write(path: Path, value: Dict[str, Any]) -> None:
    path.write_bytes((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


class LayerReporter:
    def __init__(self) -> None:
        self.config = None
        self.selected: List[str] = []
        self.deselected: List[str] = []
        self.collection_reports: List[Dict[str, Any]] = []
        self.outcomes: List[Dict[str, Any]] = []
        self.blocked: List[str] = []

    def pytest_configure(self, config):
        self.config = config

    def pytest_collection_finish(self, session):
        self.selected = [item.nodeid for item in session.items]

    def pytest_deselected(self, items):
        self.deselected.extend(item.nodeid for item in items)

    def pytest_collectreport(self, report):
        if report.failed or report.skipped:
            self.collection_reports.append({
                "nodeid": report.nodeid, "outcome": report.outcome,
                "longrepr": str(report.longrepr),
            })

    def pytest_runtest_logreport(self, report):
        self.outcomes.append({
            "nodeid": report.nodeid, "when": report.when, "outcome": report.outcome,
            "longrepr": str(report.longrepr) if report.failed or report.skipped else None,
        })

    def pytest_runtest_makereport(self, item, call):
        if getattr(item, "_lv_real_blocked", False) and item.nodeid not in self.blocked:
            self.blocked.append(item.nodeid)

    def record(self) -> Dict[str, Any]:
        return {
            "inventory": getattr(self.config, "_lv_layer_inventory", []),
            "metadata_errors": getattr(self.config, "_lv_layer_errors", []),
            "selected_nodeids": self.selected,
            "deselected_nodeids": self.deselected,
            "collection_reports": self.collection_reports,
            "outcomes": self.outcomes,
            "blocked_real_nodeids": self.blocked,
        }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--layer", choices=("all", "unit", "contract", "integration", "real_environment"),
                        default="all")
    parser.add_argument("--collect-only", action="store_true")
    parser.add_argument("tests", nargs="*")
    args = parser.parse_args(argv)
    if not sys.flags.isolated or not sys.flags.dont_write_bytecode:
        parser.error("Run this entry with python -I -B")
    output_root = (ROOT / "output").resolve()
    output = (args.out if args.out.is_absolute() else ROOT / args.out).resolve()
    try:
        relative = output.relative_to(output_root)
    except ValueError:
        parser.error("--out must be a new directory below application output/")
    if not relative.parts:
        parser.error("--out must be a new directory below application output/")
    for name in args.tests:
        path = Path(name)
        if (len(path.parts) != 2 or path.parts[0] != "tests" or
                not path.name.startswith("test_") or path.suffix != ".py" or
                ":" in name or "\\" in name or not (ROOT / path).is_file()):
            parser.error("Only canonical tests/test_*.py modules are permitted")
    output.mkdir(parents=True, exist_ok=False)
    record: Dict[str, Any] = {
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "layer": args.layer, "collect_only": args.collect_only,
        "requested_modules": args.tests,
        "real_qualification": "not_verified",
        "real_execution": "not_run",
        "real_entry_requirements": REQUIREMENTS,
        "python": list(sys.version_info[:3]), "bits": struct.calcsize("P") * 8,
        "python_isolated": bool(sys.flags.isolated),
        "scope": "process audit only; markers grant no IO; not an OS sandbox or qualified runner",
    }
    if args.layer == "real_environment":
        record.update(status="blocked", reason="No real environment authorization/executor in offline entry",
                      pytest_imported="pytest" in sys.modules, exit_code=2,
                      finished_utc=datetime.now(timezone.utc).isoformat())
        _write(output / "summary.json", record)
        print(json.dumps({"summary": str(output / "summary.json"), "exit_code": 2}))
        return 2

    # Ignore inherited pytest control inputs before importing any pytest/test code.
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_CURRENT_TEST", "PYTEST_DEBUG"):
        os.environ.pop(name, None)
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    sys.dont_write_bytecode = True
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    from scripts.run_architecture_benchmark import OfflinePolicy
    policy = OfflinePolicy(ROOT, output)
    # No fixture child, compiler, process-pool or loopback exception in this entry.
    policy.install(allow_lock_child=False, protect_ai_config=True)
    reporter = LayerReporter()
    exit_code = 1
    try:
        with (output / "stdout.log").open("w", encoding="utf-8") as stdout, (
                output / "stderr.log").open("w", encoding="utf-8") as stderr, (
                redirect_stdout(stdout)), redirect_stderr(stderr):
            import pytest
            arguments = [
                "-q", "-rs", "-p", "no:cacheprovider", "--capture=sys",
                "-c", str(ROOT / "pyproject.toml"), "--rootdir=" + str(ROOT),
                "--confcutdir=" + str(ROOT), "--basetemp=" + str(output / "pytest"),
            ]
            if args.collect_only:
                arguments.append("--collect-only")
            if args.layer != "all":
                arguments.extend(("-m", args.layer))
            arguments.extend(args.tests)
            record["test_arguments"] = arguments
            record["pytest_exit_code"] = int(pytest.main(arguments, plugins=[reporter]))
            exit_code = record["pytest_exit_code"]
    except Exception as exc:
        record["error"] = type(exc).__name__
        with (output / "stderr.log").open("a", encoding="utf-8") as stderr:
            traceback.print_exc(file=stderr)
    data = reporter.record()
    record.update(data)
    loaded = []
    for name, module in sorted(sys.modules.items()):
        if (name == "lv_trans" or name.startswith("lv_trans.")) and getattr(module, "__file__", None):
            path = Path(module.__file__).resolve()
            try:
                path.relative_to(ROOT / "lv_trans")
                approved = True
            except ValueError:
                approved = False
            loaded.append({"module": name, "path": str(path), "sha256": _sha(path),
                           "from_selected_source": approved})
    source_bound = bool(loaded) and all(row["from_selected_source"] for row in loaded)
    if not source_bound:
        exit_code = 1
    if policy.violations:
        exit_code = 1
    skipped = any(row["outcome"] == "skipped" for row in data["outcomes"] + data["collection_reports"])
    record.update(
        exit_code=exit_code, guard_violations=policy.violations,
        guard_denial_sites=policy.denial_sites,
        status=(("collection_with_skips" if skipped else "collection_ok") if args.collect_only else
                ("completed_with_skips" if skipped else "selected_tests_passed")) if exit_code == 0 else "failed",
        full_suite_complete=(not args.collect_only and args.layer == "all" and not args.tests and
                             exit_code == 0 and not data["deselected_nodeids"] and not skipped),
        source_pins={name: _sha(ROOT / name) for name in (
            "pyproject.toml", "tests/conftest.py", "scripts/run_test_layers.py",
            "scripts/run_architecture_benchmark.py")},
        loaded_project_modules=loaded, all_project_imports_from_selected_source=source_bound,
        finished_utc=datetime.now(timezone.utc).isoformat(),
    )
    _write(output / "summary.json", record)
    print(json.dumps({"summary": str(output / "summary.json"), "exit_code": exit_code}))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
