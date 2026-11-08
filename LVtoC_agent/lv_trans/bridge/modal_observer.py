"""Read-only observations of blocking windows on the LabVIEW installation."""

from __future__ import annotations

import ctypes
import os
import re
import time
from ctypes import wintypes
from pathlib import Path


_DIALOG_CLASSES = {"#32770", "LVDChild", "LVDialog", "Dialog"}
_SAVE_TITLE = re.compile(r"^(?:save changes(?:\?| before closing)|保存更改|保存修改|是否保存)", re.I)
_ERROR_74 = re.compile(r"\berror\s+74\b|错误\s*74\b", re.I)


def classify_blocker(title: str, text: str = "", *, disabled_owner: bool = False) -> str:
    if _SAVE_TITLE.search(title.strip()):
        return "save_changes"
    value = (title + "\n" + text).casefold()
    if "resetting vi:" in value or "正在重置 vi" in value:
        return "advisor_resetting"
    if _ERROR_74.search(value) and ("unflatten from string" in value or "get_subvi_info" in value):
        return "advisor_error_74"
    if disabled_owner and not title.strip():
        return "untitled_modal"
    return ""


def observe_labview_blocker(executable: Path) -> str:
    """Inspect visible candidates by executable path, without a COM call or UI action."""
    if os.name != "nt":
        return ""
    import win32gui
    import win32process

    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    user.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                        wintypes.LPARAM, wintypes.UINT, wintypes.UINT,
                                        ctypes.POINTER(ctypes.c_size_t)]
    user.SendMessageTimeoutW.restype = wintypes.LPARAM

    expected = os.path.normcase(os.path.normpath(str(executable)))
    matching = {}
    candidates = []

    def visit(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd)
        known_title = classify_blocker(title)
        if not known_title and win32gui.GetClassName(hwnd) not in _DIALOG_CLASSES:
            return True
        owner = win32gui.GetWindow(hwnd, 4)  # GW_OWNER
        if title.strip() and not known_title and not _ERROR_74.search(title) and not owner:
            return True
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid not in matching:
            handle = kernel.OpenProcess(0x1000, False, pid)  # limited image query only
            matching[pid] = False
            if handle:
                try:
                    image = ctypes.create_unicode_buffer(32768)
                    size = wintypes.DWORD(len(image))
                    if kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size)):
                        matching[pid] = os.path.normcase(os.path.normpath(image.value)) == expected
                finally:
                    kernel.CloseHandle(handle)
        if matching[pid]:
            candidates.append((hwnd, pid, title, owner))
        return True

    win32gui.EnumWindows(visit, None)
    deadline = time.monotonic() + 0.12
    for _, _, title, _ in candidates:
        kind = classify_blocker(title)
        if kind:
            return kind
    for hwnd, pid, title, owner in candidates:
        disabled_owner = bool(owner and win32process.GetWindowThreadProcessId(owner)[1] == pid
                              and not win32gui.IsWindowEnabled(owner))
        fragments = []

        def read_child(child, _):
            if time.monotonic() >= deadline or len(fragments) >= 12:
                return True
            if win32gui.GetClassName(child) not in {"Static", "LVDChild"}:
                return True
            buffer = ctypes.create_unicode_buffer(512)
            result = ctypes.c_size_t()
            # WM_GETTEXT only. A hung UI thread cannot hold this observer indefinitely.
            if user.SendMessageTimeoutW(child, 0x000D, len(buffer), ctypes.addressof(buffer),
                                        0x0003, 15, ctypes.byref(result)):
                fragments.append(buffer.value)
            return True

        if time.monotonic() < deadline:
            win32gui.EnumChildWindows(hwnd, read_child, None)
        kind = classify_blocker(title, "\n".join(fragments), disabled_owner=disabled_owner)
        if kind:
            return kind
    return ""
