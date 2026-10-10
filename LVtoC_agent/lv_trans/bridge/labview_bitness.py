"""LabVIEW COM and Python process bitness compatibility checks."""

from __future__ import annotations

import os
import struct
import sys


def current_python_bitness() -> int:
    """Return the current Python process bitness."""

    return struct.calcsize("P") * 8


def requested_labview_bitness() -> int:
    """Return the configured LabVIEW COM bitness (64 by default)."""

    raw = os.environ.get("LV_TRANS_LABVIEW_BITNESS", "64").strip()
    if raw not in {"32", "64"}:
        raise ValueError("LV_TRANS_LABVIEW_BITNESS must be 32 or 64")
    return int(raw)


def labview_com_bitness_problem() -> str:
    """Return a user-facing error when Python would select the wrong COM view."""

    try:
        expected = requested_labview_bitness()
    except ValueError as exc:
        return str(exc)
    actual = current_python_bitness()
    if actual == expected:
        return ""
    return (
        "LabVIEW 自动化目标为 {expected} 位，但当前 Python 为 {actual} 位。\n\n"
        "Windows 会按调用进程位数解析 LabVIEW.Application；在 32/64 位 "
        "LabVIEW 共存时，这会连接到错误的 LabVIEW 实例。\n\n"
        "当前解释器：{executable}\n\n"
        "请使用 {expected} 位 Python 启动，桌面端可执行：\n"
        "py -3.10-{expected} -B scripts\\run_desktop_agent.py\n\n"
        "默认目标为 64 位。若使用 32 位 LabVIEW，请设置 "
        "LV_TRANS_LABVIEW_BITNESS=32，并使用 32 位 Python；"
        "旧工具目录需另行设置 LV_TOOLS_ROOT。"
    ).format(
        expected=expected,
        actual=actual,
        executable=sys.executable,
    )
