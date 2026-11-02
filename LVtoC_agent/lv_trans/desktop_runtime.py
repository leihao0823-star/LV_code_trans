"""Desktop startup checks for the LabVIEW COM runtime."""

from __future__ import annotations

import importlib
import sys
from typing import List

from .bridge import labview_bitness



def missing_desktop_modules() -> List[str]:
    missing: List[str] = []
    for name in ("pythoncom", "win32com.client"):
        try:
            importlib.import_module(name)
        except (ImportError, ModuleNotFoundError):
            missing.append(name)
    return missing


def desktop_runtime_problem() -> str:
    """Return a user-facing startup error, or an empty string when ready."""

    bitness_problem = labview_bitness.labview_com_bitness_problem()
    if bitness_problem:
        return bitness_problem
    missing = missing_desktop_modules()
    if not missing:
        return ""
    if getattr(sys, "frozen", False):
        return "应用发行包缺少桌面运行组件：{}；请更换完整发行包。".format("、".join(missing))
    return (
        "当前启动 LV Agent 的 Python 缺少桌面运行依赖：{}\n\n"
        "当前解释器：{}\n\n"
        "请关闭窗口并执行：\n"
        '"{}" -B -m pip install -r requirements.txt\n\n'
        "也可以直接双击 run_lv_agent.bat；它会按 LV_TRANS_LABVIEW_BITNESS "
        "选择位数匹配且依赖完整的 Python（默认 64 位）。"
    ).format("、".join(missing), sys.executable, sys.executable)
