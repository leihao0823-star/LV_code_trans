"""LabVIEW 弹窗守卫：VI 解析报错弹出的对话框自动关闭，避免阻塞批量转换。

实测特征（LabVIEW 2020，损坏 VI 触发 get_labview_vi_content）：
- 弹窗是 LabVIEW 进程内 class='LVDChild' 且 **标题为空** 的顶层可见窗口；
- 正常窗口（前面板/框图/项目浏览器）均有标题，主窗口 class='LVFrame'；
- 弹窗未关闭前，COM 调用一直阻塞（需人工点掉）。

策略：守卫线程周期枚举 LabVIEW 进程顶层窗口，命中"空标题 LVDChild"、
标准 Authentication/Password/Error/Warning 模态窗口（或
LV_TRANS_DIALOG_TITLES 环境变量给出的标题正则）即发 WM_CLOSE，
连续未消失则升级发 ESC / Cancel。所有关闭动作计数并记录日志。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import re
import threading
import time

from ..common.logger import log_event

_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32
_psapi = ctypes.windll.psapi

_EnumWindowsProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

WM_CLOSE = 0x0010
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_COMMAND = 0x0111
VK_ESCAPE = 0x1B
IDCANCEL = 2

_STANDARD_DIALOG_CLASSES = {"#32770", "LVDChild", "LVDialog", "Dialog"}
_STANDARD_MODAL_TITLES = re.compile(
    r"^(?:"
    r"Authentication|Password|Enter Password|"
    r"(?:LabVIEW\s+)?Error(?:\s+\d+)?|"
    r"(?:LabVIEW\s+)?Warning|"
    r"认证|身份验证|密码|错误(?:\s*\d+)?|警告"
    r")(?:\b|[:：\s-]|$)",
    re.IGNORECASE,
)
_ADVISOR_TOOL_TITLES = re.compile(
    r"^(?:"
    r"VI2Python(?:_SubVI)?|"
    r"get_labview_vi_content|get_subvi_info|get_vis_of_a_folder|"
    r"get_labview_example_folder"
    r")\.vi(?:\s|$)",
    re.IGNORECASE,
)


def _proc_name(pid: int) -> str:
    handle = _kernel32.OpenProcess(0x0410, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(260)
        _psapi.GetModuleBaseNameW(handle, None, buf, 260)
        return buf.value
    finally:
        _kernel32.CloseHandle(handle)


def _labview_windows() -> list[tuple[int, str, str]]:
    """LabVIEW 进程的全部可见顶层窗口：(hwnd, class, title)。"""
    rows: list[tuple[int, str, str]] = []

    def _cb(hwnd, _):
        if not _user32.IsWindowVisible(hwnd):
            return True
        pid = wt.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if "LabVIEW" not in _proc_name(pid.value):
            return True
        cls = ctypes.create_unicode_buffer(128)
        _user32.GetClassNameW(hwnd, cls, 128)
        title = ctypes.create_unicode_buffer(256)
        _user32.GetWindowTextW(hwnd, title, 256)
        rows.append((hwnd, cls.value, title.value))
        return True

    _user32.EnumWindows(_EnumWindowsProc(_cb), 0)
    return rows


def close_advisor_tool_windows() -> int:
    """Close only known vi_advisor/VI2Python front panels after Run/Abort."""

    closed = 0
    for hwnd, _cls, title in _labview_windows():
        if not _ADVISOR_TOOL_TITLES.search(title.strip()):
            continue
        _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        closed += 1
        log_event(
            "DialogGuard close advisor tool window: hwnd={:#x} title={!r}".format(
                hwnd,
                title,
            )
        )
    return closed


class DialogGuard:
    """后台守卫线程；用作 context manager 包住 COM 调用，或长期常驻。

    closed_count 记录自动关闭的弹窗数，调用方汇报用。
    """

    def __init__(self, poll_interval: float = 0.25, title_patterns: str | None = None):
        self.poll_interval = poll_interval
        pattern = title_patterns if title_patterns is not None else os.environ.get(
            "LV_TRANS_DIALOG_TITLES", ""
        )
        self._title_re = re.compile(pattern) if pattern else None
        self.closed_count = 0
        self.closed_log: list[str] = []
        self.handled_count = 0
        self.handled_log: list[str] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending: dict[int, int] = {}  # hwnd → 已尝试次数（用于升级 ESC）

    # -- 判定 --------------------------------------------------------------

    def _is_dialog(self, cls: str, title: str) -> bool:
        if cls == "LVDChild" and not title.strip():
            return True  # 实测：报错弹窗无标题
        if cls in _STANDARD_DIALOG_CLASSES and _STANDARD_MODAL_TITLES.search(
            title.strip()
        ):
            return True
        if self._title_re is not None and title and self._title_re.search(title):
            return True
        return False

    # -- 关闭 --------------------------------------------------------------

    def _dismiss(self, hwnd: int, cls: str, title: str) -> None:
        attempts = self._pending.get(hwnd, 0)
        if attempts == 0:
            _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            self.handled_count += 1
            self.handled_log.append(
                "class={} title={}".format(cls, title.strip() or "无标题错误窗口")
            )
        elif attempts == 1:
            # WM_CLOSE 无效则升级：ESC（LabVIEW 对话框默认取消键）
            _user32.PostMessageW(hwnd, WM_KEYDOWN, VK_ESCAPE, 0)
            _user32.PostMessageW(hwnd, WM_KEYUP, VK_ESCAPE, 0)
        else:
            # 标准 Windows 模态框最后发送 IDCANCEL，不点击 Verify/Continue。
            _user32.PostMessageW(hwnd, WM_COMMAND, IDCANCEL, 0)
        self._pending[hwnd] = attempts + 1
        entry = f"hwnd={hwnd:#x} class={cls} title={title!r} attempt={attempts + 1}"
        self.closed_log.append(entry)
        log_event(f"DialogGuard dismiss: {entry}")

    def sweep_once(self) -> int:
        """扫一轮；返回本轮命中的弹窗数。独立可调用（同步清理场景）。"""
        hit = 0
        live = set()
        for hwnd, cls, title in _labview_windows():
            if not self._is_dialog(cls, title):
                continue
            live.add(hwnd)
            hit += 1
            self._dismiss(hwnd, cls, title)
        # 已消失的窗口计入 closed_count 并清理状态
        for hwnd in list(self._pending):
            if hwnd not in live:
                self._pending.pop(hwnd, None)
                self.closed_count += 1
        return hit

    def handled_since(self, index: int) -> list[str]:
        """Return newly handled dialogs for end-of-task reporting."""

        return list(self.handled_log[max(0, int(index)) :])

    # -- 生命周期 ----------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.sweep_once()
            except Exception as exc:  # 守卫绝不能拖垮主流程
                log_event(f"DialogGuard sweep error: {exc}", level="DEBUG")
            self._stop.wait(self.poll_interval)
        # 停止前补扫一轮，结算 closed_count
        try:
            self.sweep_once()
        except Exception:
            pass

    def start(self) -> "DialogGuard":
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name="lv-dialog-guard", daemon=True
            )
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)

    def __enter__(self) -> "DialogGuard":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()
