"""Output directory layout."""

from pathlib import Path

from lv_trans.bridge.agent import TargetLanguage
from lv_trans.output_layout import (
    code_dir,
    report_path,
    reports_dir,
    resolve_report_file,
)


def test_reports_separate_from_code():
    run = Path("output/run1")
    assert code_dir(run, TargetLanguage.PYTHON) == run / "python"
    assert reports_dir(run) == run / "reports"
    assert report_path(run, "metrics.json") == run / "reports" / "metrics.json"


def test_guide_output_layout(tmp_path):
    from lv_trans.output_layout import (
        ensure_guide_output_tree,
        guide_ir_dir,
        sdk_output_dir,
        tests_dir,
        vi_modules_dir,
    )

    ensure_guide_output_tree(tmp_path)
    assert vi_modules_dir(tmp_path).is_dir()
    assert sdk_output_dir(tmp_path).is_dir()
    assert tests_dir(tmp_path).is_dir()
    assert guide_ir_dir(tmp_path).is_dir()


def test_resolve_report_legacy_fallback(tmp_path):
    legacy = tmp_path / "metrics.json"
    legacy.write_text("{}", encoding="utf-8")
    assert resolve_report_file(tmp_path, "metrics.json") == legacy
