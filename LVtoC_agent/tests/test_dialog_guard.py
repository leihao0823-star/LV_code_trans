"""DialogGuard 检测/关闭逻辑测试（mock 窗口枚举，不依赖活 LabVIEW）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Windows-only（ctypes.windll）；非 Windows 跳过整个模块
dg = pytest.importorskip(
    "lv_trans.bridge.dialog_guard",
    reason="dialog_guard uses ctypes.windll (Windows only)",
)


def test_detects_empty_title_lvdchild():
    g = dg.DialogGuard()
    assert g._is_dialog("LVDChild", "")
    assert g._is_dialog("LVDChild", "   ")
    # 有标题的正常窗口不误判
    assert not g._is_dialog("LVDChild", "AI_Agent_Full Block Diagram")
    assert not g._is_dialog("LVFrame", "")  # 主窗口空标题也不算弹窗


def test_title_pattern_opt_in():
    g = dg.DialogGuard(title_patterns=r"Error|错误")
    assert g._is_dialog("SomeClass", "Error 1055")
    assert g._is_dialog("X", "运行时错误")
    assert not g._is_dialog("X", "Normal Window")


def test_detects_standard_labview_modal_titles_without_opt_in():
    g = dg.DialogGuard()
    assert g._is_dialog("#32770", "Authentication")
    assert g._is_dialog("#32770", "Password")
    assert g._is_dialog("LVDChild", "Error 1099")
    assert g._is_dialog("#32770", "LabVIEW Warning")
    assert not g._is_dialog("#32770", "Open")
    assert not g._is_dialog("LVFrame", "Authentication")


def test_sweep_closes_and_counts(monkeypatch):
    """两轮：首轮命中弹窗发关闭；次轮弹窗消失 → closed_count 结算。"""
    posted: list[int] = []
    monkeypatch.setattr(dg, "_user32", _FakeUser32(posted))

    windows = [
        [(0x111, "LVDChild", ""), (0x222, "LVFrame", "LabVIEW")],  # 轮1: 一个弹窗
        [(0x222, "LVFrame", "LabVIEW")],  # 轮2: 弹窗已消失
    ]
    calls = {"i": 0}

    def fake_list():
        idx = min(calls["i"], len(windows) - 1)
        calls["i"] += 1
        return windows[idx]

    monkeypatch.setattr(dg, "_labview_windows", fake_list)

    g = dg.DialogGuard()
    hit1 = g.sweep_once()
    assert hit1 == 1
    assert 0x111 in posted  # 发了 WM_CLOSE
    assert g.closed_count == 0  # 尚未确认消失

    hit2 = g.sweep_once()
    assert hit2 == 0
    assert g.closed_count == 1  # 消失后结算


def test_escalates_to_esc_on_persistent_dialog(monkeypatch):
    posted: list[tuple[int, int]] = []
    monkeypatch.setattr(dg, "_user32", _FakeUser32(posted, record_msg=True))
    monkeypatch.setattr(dg, "_labview_windows", lambda: [(0x333, "LVDChild", "")])

    g = dg.DialogGuard()
    g.sweep_once()  # attempt 1 → WM_CLOSE
    g.sweep_once()  # attempt 2 → ESC 升级
    msgs = [m for _, m in posted]
    assert dg.WM_CLOSE in msgs
    assert dg.WM_KEYDOWN in msgs  # 升级发了 ESC


def test_escalates_to_cancel_on_third_attempt(monkeypatch):
    posted: list[tuple[int, int]] = []
    monkeypatch.setattr(dg, "_user32", _FakeUser32(posted, record_msg=True))
    monkeypatch.setattr(
        dg,
        "_labview_windows",
        lambda: [(0x444, "#32770", "Authentication")],
    )

    g = dg.DialogGuard()
    g.sweep_once()
    g.sweep_once()
    g.sweep_once()

    assert (0x444, dg.WM_COMMAND) in posted
    assert g.handled_count == 1
    assert g.handled_log == ["class=#32770 title=Authentication"]


def test_close_advisor_tool_windows_closes_vi2python_but_not_user_vi(monkeypatch):
    posted: list[tuple[int, int]] = []
    monkeypatch.setattr(dg, "_user32", _FakeUser32(posted, record_msg=True))
    monkeypatch.setattr(
        dg,
        "_labview_windows",
        lambda: [
            (0x555, "LVFrame", "VI2Python_SubVI.vi"),
            (0x556, "LVFrame", "StarSim User Model.vi"),
        ],
    )

    assert dg.close_advisor_tool_windows() == 1
    assert (0x555, dg.WM_CLOSE) in posted
    assert all(hwnd != 0x556 for hwnd, _msg in posted)


class _FakeUser32:
    """最小化替身：只实现 sweep 路径用到的 API。"""

    def __init__(self, sink, record_msg=False):
        self._sink = sink
        self._record_msg = record_msg

    def PostMessageW(self, hwnd, msg, wparam, lparam):
        if self._record_msg:
            self._sink.append((hwnd, msg))
        else:
            self._sink.append(hwnd)
        return 1
