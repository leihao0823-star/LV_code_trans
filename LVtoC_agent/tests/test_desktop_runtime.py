from pathlib import Path
from unittest.mock import patch

from lv_trans.desktop_runtime import (
    desktop_runtime_problem,
    missing_desktop_modules,
)


def test_missing_com_modules_reports_failed_imports():
    def import_module(name):
        if name == "pythoncom":
            raise ModuleNotFoundError(name)
        return object()

    with patch(
        "lv_trans.desktop_runtime.importlib.import_module",
        side_effect=import_module,
    ):
        assert missing_desktop_modules() == ["pythoncom"]
        problem = desktop_runtime_problem()

    assert "pythoncom" in problem
    assert "run_lv_agent.bat" in problem
    assert "requirements.txt" in problem


def test_desktop_batch_launcher_selects_a_pywin32_runtime():
    launcher = Path(__file__).resolve().parents[1] / "run_lv_agent.bat"
    content = launcher.read_text(encoding="utf-8")
    assert 'import pythoncom, win32com.client, tkinterdnd2' in content
    assert "where python" in content
    assert "for %%V in (3.13 3.12 3.11 3.10 3.9 3.8)" in content
