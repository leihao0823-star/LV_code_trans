"""Integration validation tests — guide section 5.6 / 5.8."""

from pathlib import Path

from lv_trans.output_layout import ensure_guide_output_tree, vi_modules_dir
from lv_trans.pipeline.integration_validate import (
    run_integration_suite,
    sdk_bundle_complete,
    validate_sdk_consistency,
)
from lv_trans.sdk import SDKLibrary


def test_validate_sdk_consistency_dupes():
    sdk = SDKLibrary()
    sdk.enums["A"] = {"X": 1}
    sdk.enums["B"] = {"X": 1}
    checks = validate_sdk_consistency(sdk)
    enum_check = next(c for c in checks if c["item"] == "enum_unique")
    assert not enum_check["ok"]


def test_integration_suite_empty_modules(tmp_path: Path):
    ensure_guide_output_tree(tmp_path)
    sdk = SDKLibrary()
    sdk.write_python_bundle(tmp_path)
    report = run_integration_suite(tmp_path, sdk)
    assert report.sdk_ok
    assert report.modules_ok
    assert sdk_bundle_complete(tmp_path)


def test_integration_syntax_check(tmp_path: Path):
    ensure_guide_output_tree(tmp_path)
    mod = vi_modules_dir(tmp_path) / "good.py"
    mod.write_text("def f():\n    return 1\n", encoding="utf-8")
    bad = vi_modules_dir(tmp_path) / "bad.py"
    bad.write_text("def f(\n", encoding="utf-8")
    report = run_integration_suite(tmp_path, SDKLibrary())
    assert not report.modules_ok
    assert str(bad) in report.failed_modules
