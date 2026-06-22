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


def test_resolve_report_legacy_fallback(tmp_path):
    legacy = tmp_path / "metrics.json"
    legacy.write_text("{}", encoding="utf-8")
    assert resolve_report_file(tmp_path, "metrics.json") == legacy
