from pathlib import Path
from unittest.mock import patch

from lv_trans.bridge import labview_bitness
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
    ), patch.object(
        labview_bitness,
        "current_python_bitness",
        return_value=32,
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
    assert "struct.calcsize('P') == 4" in content
    assert "where python" in content
    assert "py -%%V-32" in content
    assert "py -%%V -B" not in content


def test_desktop_runtime_rejects_python_labview_bitness_mismatch():
    with patch.object(
        labview_bitness,
        "current_python_bitness",
        return_value=64,
    ), patch.dict(
        "os.environ",
        {"LV_TRANS_LABVIEW_BITNESS": "32"},
        clear=False,
    ):
        problem = desktop_runtime_problem()

    assert "目标为 32 位" in problem
    assert "当前 Python 为 64 位" in problem
    assert "py -3.10-32" in problem


def test_desktop_runtime_accepts_matching_bitness():
    with patch.object(
        labview_bitness,
        "current_python_bitness",
        return_value=32,
    ), patch(
        "lv_trans.desktop_runtime.missing_desktop_modules",
        return_value=[],
    ):
        assert desktop_runtime_problem() == ""


def test_invalid_labview_bitness_is_reported():
    with patch.dict(
        "os.environ",
        {"LV_TRANS_LABVIEW_BITNESS": "auto"},
        clear=False,
    ):
        problem = desktop_runtime_problem()

    assert problem == "LV_TRANS_LABVIEW_BITNESS must be 32 or 64"
