"""集成与 SDK 一致性验证（指南 §5.6 / §5.8）。

批量结束后检查：枚举/Cluster 无重复定义、vi_modules 语法（可选 exec）、
sdk/ 四件套齐全。结果写入 reports/integration.json。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..output_layout import sdk_output_dir, vi_modules_dir
from ..sdk import SDKLibrary
from .validate import exec_python_file, validate_python_file

from ..common.output import write_output_text


@dataclass
class IntegrationReport:
    sdk_ok: bool = True
    modules_ok: bool = True
    runtime_ok: bool = True
    checks: list[dict[str, Any]] = field(default_factory=list)
    failed_modules: dict[str, str] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.sdk_ok and self.modules_ok and self.runtime_ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "sdk_ok": self.sdk_ok,
            "modules_ok": self.modules_ok,
            "runtime_ok": self.runtime_ok,
            "checks": self.checks,
            "failed_modules": self.failed_modules,
        }


def validate_sdk_consistency(sdk: SDKLibrary) -> list[dict[str, Any]]:
    """Enum uniqueness + cluster field consistency (guide section 5.6)."""
    checks: list[dict[str, Any]] = []

    enum_values: dict[str, str] = {}
    enum_dupes: list[str] = []
    for name, variants in sdk.enums.items():
        key = json.dumps(variants, sort_keys=True)
        if key in enum_values and enum_values[key] != name:
            enum_dupes.append(f"{enum_values[key]} vs {name}")
        enum_values[key] = name
    checks.append({"item": "enum_unique", "ok": len(enum_dupes) == 0, "dupes": enum_dupes})

    cluster_values: dict[str, str] = {}
    cluster_dupes: list[str] = []
    for name, fields in sdk.clusters.items():
        key = json.dumps(fields, sort_keys=True)
        if key in cluster_values and cluster_values[key] != name:
            cluster_dupes.append(f"{cluster_values[key]} vs {name}")
        cluster_values[key] = name
    checks.append({"item": "cluster_unique", "ok": len(cluster_dupes) == 0, "dupes": cluster_dupes})

    sig_issues: list[str] = []
    for path, sig in sdk.subvi_signatures.items():
        if not sig.params and not sig.returns:
            sig_issues.append(path)
    checks.append({"item": "helper_signatures", "ok": len(sig_issues) == 0, "empty": sig_issues[:10]})

    return checks


def validate_vi_modules(
    output_dir: Path,
    *,
    run_exec: bool = False,
    exec_timeout: int = 30,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Syntax-check (and optionally exec) every file under vi_modules/."""
    checks: list[dict[str, Any]] = []
    failed: dict[str, str] = {}
    mod_dir = vi_modules_dir(output_dir)
    if not mod_dir.is_dir():
        checks.append({"item": "vi_modules_exist", "ok": True, "count": 0})
        return checks, failed

    py_files = sorted(mod_dir.glob("*.py"))
    checks.append({"item": "vi_modules_exist", "ok": True, "count": len(py_files)})

    syntax_fail = 0
    runtime_fail = 0
    for fp in py_files:
        syn = validate_python_file(fp)
        if not syn.get("syntax_ok"):
            failed[str(fp)] = syn.get("error", "syntax error")
            syntax_fail += 1
            continue
        if run_exec:
            run = exec_python_file(fp, working_directory=output_dir, timeout=exec_timeout)
            if not run.get("run_ok"):
                failed[str(fp)] = run.get("stderr") or run.get("error") or "runtime error"
                runtime_fail += 1

    checks.append({"item": "module_syntax", "ok": syntax_fail == 0, "failed": syntax_fail})
    if run_exec:
        checks.append({"item": "module_runtime", "ok": runtime_fail == 0, "failed": runtime_fail})
    return checks, failed


def run_integration_suite(
    output_dir: Path,
    sdk: SDKLibrary,
    *,
    run_exec: bool = False,
) -> IntegrationReport:
    report = IntegrationReport()
    sdk_checks = validate_sdk_consistency(sdk)
    report.checks.extend(sdk_checks)
    report.sdk_ok = all(c["ok"] for c in sdk_checks)

    mod_checks, failed = validate_vi_modules(output_dir, run_exec=run_exec)
    report.checks.extend(mod_checks)
    report.failed_modules = failed
    report.modules_ok = all(c["ok"] for c in mod_checks if c["item"] in ("module_syntax", "vi_modules_exist"))
    report.runtime_ok = all(c["ok"] for c in mod_checks if c["item"] == "module_runtime") if run_exec else True
    return report


def write_integration_report(output_dir: Path, report: IntegrationReport) -> Path:
    from ..output_layout import ensure_reports_dir

    ensure_reports_dir(output_dir)
    path = output_dir / "reports" / "integration.json"
    write_output_text(path, json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def sdk_bundle_complete(output_dir: Path) -> bool:
    sdk_dir = sdk_output_dir(output_dir)
    required = ("__init__.py", "enums.py", "dataclasses.py", "helpers.py")
    return sdk_dir.is_dir() and all((sdk_dir / name).is_file() for name in required)
