"""Windows native picker boundary, independent of the LabVIEW COM broker.

The launcher constructs, calls and closes the runner on its owner thread. Native
modal dialogs pump their own messages; no GUI toolkit event loop is needed.
"""

from __future__ import annotations

import importlib
import threading
from typing import Any, Optional, Protocol

from .picker import LABVIEW_INSTALL_PURPOSE, PickerRequest


class PickerBackend(Protocol):
    """Injectable OS boundary; fake implementations never need pywin32."""

    def initialize_sta(self) -> None: ...

    def uninitialize(self) -> None: ...

    def choose_file(self) -> Optional[str]: ...

    def choose_folder(self, title: str = "选择 LabVIEW VI 文件夹") -> Optional[str]: ...


def _unicode_path(value: Any) -> str:
    # Never stringify/decode ANSI bytes: lost Unicode cannot be recovered there.
    if not isinstance(value, str) or not value or "\0" in value:
        raise RuntimeError("Windows picker did not return a Unicode filesystem path")
    return value


class PyWin32PickerBackend:
    """Thin pywin32 adapter; keyword injection is also useful for API tests."""

    def __init__(
        self,
        *,
        pythoncom: Any = None,
        win32gui: Any = None,
        win32con: Any = None,
        shell: Any = None,
        shellcon: Any = None,
    ) -> None:
        self._com = pythoncom if pythoncom is not None else importlib.import_module("pythoncom")
        self._gui = win32gui if win32gui is not None else importlib.import_module("win32gui")
        self._con = win32con if win32con is not None else importlib.import_module("win32con")
        self._shell = shell if shell is not None else importlib.import_module("win32com.shell.shell")
        self._shellcon = shellcon if shellcon is not None else importlib.import_module("win32com.shell.shellcon")
        # pywin32 shell.cpp explicitly uses SHGetPathFromIDListA for the
        # unsuffixed function (bytes), but SHGetPathFromIDListW returns str.
        self._path_from_id_list = getattr(self._shell, "SHGetPathFromIDListW", None)
        if not callable(self._path_from_id_list):
            raise RuntimeError("Windows picker requires pywin32 SHGetPathFromIDListW; update pywin32")

    def initialize_sta(self) -> None:
        self._com.CoInitializeEx(self._com.COINIT_APARTMENTTHREADED)

    def uninitialize(self) -> None:
        self._com.CoUninitialize()

    def _dialog_owner(self) -> int:
        # The browser is the user's foreground window when they click Attach.
        # An ownerless common dialog can open behind it or on the taskbar only.
        owner = self._gui.GetForegroundWindow()
        if owner:
            if self._gui.IsIconic(owner):
                self._gui.ShowWindow(owner, self._con.SW_RESTORE)
            try:
                self._gui.SetForegroundWindow(owner)
            except self._gui.error:
                # Windows may deny focus stealing; ownership still establishes
                # the correct modal stacking without globally topmost windows.
                pass
        return owner

    def choose_file(self) -> Optional[str]:
        flags = (
            self._con.OFN_FILEMUSTEXIST
            | self._con.OFN_PATHMUSTEXIST
            | self._con.OFN_EXPLORER
            | self._con.OFN_NOCHANGEDIR
        )
        try:
            result = self._gui.GetOpenFileNameW(
                hwndOwner=self._dialog_owner(),
                Title="选择 LabVIEW VI 文件",
                Filter="LabVIEW VI\0*.vi\0所有文件\0*.*\0\0",
                FilterIndex=1,
                Flags=flags,
            )
        except self._gui.error as error:
            # win32gui.i raises on both cancellation and failure, capturing
            # CommDlgExtendedError in winerror. Preserve that captured failure
            # even if a subsequent query reports zero.
            extended_error = self._gui.CommDlgExtendedError()
            if extended_error == 0 and getattr(error, "winerror", None) == 0:
                return None
            raise
        return _unicode_path(result[0])

    def choose_folder(self, title: str = "选择 LabVIEW VI 文件夹") -> Optional[str]:
        # BIF_NEWDIALOGSTYLE = 0x0040 from the Windows SDK; some pywin32
        # shellcon versions do not export this flag. It requires an STA.
        flags = self._shellcon.BIF_RETURNONLYFSDIRS | self._shellcon.BIF_EDITBOX | 0x0040
        pidl, _display_name, _image_index = self._shell.SHBrowseForFolder(
            self._dialog_owner(), None, title, flags
        )
        # pywin32 returns (None, None, None) for a null/canceled PIDL.
        if pidl is None:
            return None
        return _unicode_path(self._path_from_id_list(pidl))


class WindowsDialogRunner:
    """Owner-thread callable with an explicitly balanced picker STA lifetime."""

    def __init__(self, backend: Optional[PickerBackend] = None) -> None:
        self._owner_thread = threading.current_thread()
        self._closed = True
        self._backend = backend if backend is not None else PyWin32PickerBackend()
        try:
            self._backend.initialize_sta()
        except Exception as error:
            raise RuntimeError(
                "Windows picker STA initialization failed; launch on a thread "
                "without a conflicting COM apartment (RPC_E_CHANGED_MODE)"
            ) from error
        self._closed = False

    def _check_owner(self) -> None:
        if threading.current_thread() is not self._owner_thread:
            raise RuntimeError("Windows picker must be used and closed on its owner thread")

    def __call__(self, request: PickerRequest) -> Optional[str]:
        self._check_owner()
        if self._closed:
            raise RuntimeError("Windows picker is closed")
        if request.kind == "file":
            path = self._backend.choose_file()
        elif request.kind == "folder" and request.purpose == LABVIEW_INSTALL_PURPOSE:
            path = self._backend.choose_folder("未定位 <vilib>。请输入或选择 LabVIEW 安装目录或 vi.lib 文件夹")
        elif request.kind == "folder":
            path = self._backend.choose_folder()
        else:
            raise ValueError("picker kind must be file/folder")
        return None if path is None else _unicode_path(path)

    def close(self) -> None:
        self._check_owner()
        if not self._closed:
            self._closed = True
            self._backend.uninitialize()
