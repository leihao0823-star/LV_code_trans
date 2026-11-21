"""Native picker contracts with fake OS boundaries only; no real dialogs/COM."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lv_trans.workbench.picker import LABVIEW_INSTALL_PURPOSE, PickerRequest
from lv_trans.workbench.windows_picker import PyWin32PickerBackend, WindowsDialogRunner


FILE = "C:\\测量工程\\信号 α.vi"
FOLDER = "C:\\测量工程\\数据 α"


def request(kind="file"):
    return PickerRequest("p1", kind, "inspect", "c1", "s1")


class FakeBackend:
    def __init__(self):
        self.calls = []
        self.init_error = None
        self.dialog_error = None
        self.path = FILE

    def record(self, operation):
        self.calls.append((operation, threading.current_thread()))

    def initialize_sta(self):
        self.record("init")
        if self.init_error:
            raise self.init_error

    def uninitialize(self):
        self.record("uninit")

    def choose_file(self):
        self.record("file")
        if self.dialog_error:
            raise self.dialog_error
        return self.path

    def choose_folder(self):
        self.record("folder")
        if self.dialog_error:
            raise self.dialog_error
        return self.path


@pytest.mark.parametrize("kind,path", [("file", FILE), ("folder", FOLDER)])
def test_runner_unicode_success_balances_sta_on_owner(kind, path):
    backend = FakeBackend()
    backend.path = path
    runner = WindowsDialogRunner(backend)
    try:
        assert runner(request(kind)) == path
    finally:
        runner.close()
    runner.close()
    assert [name for name, _ in backend.calls] == ["init", kind, "uninit"]
    assert all(owner is threading.current_thread() for _, owner in backend.calls)


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_runner_cancel_and_errors_do_not_close_sta(kind):
    backend = FakeBackend()
    backend.path = None
    runner = WindowsDialogRunner(backend)
    try:
        assert runner(request(kind)) is None
        backend.dialog_error = OSError("native failure")
        with pytest.raises(OSError) as raised:
            runner(request(kind))
        assert raised.value is backend.dialog_error
        assert [name for name, _ in backend.calls] == ["init", kind, kind]
    finally:
        runner.close()


def test_library_dialog_explains_which_folder_to_enter():
    backend = FakeBackend()
    backend.choose_folder = Mock(return_value=FOLDER)
    runner = WindowsDialogRunner(backend)
    try:
        assert runner(PickerRequest("p1", "folder", LABVIEW_INSTALL_PURPOSE, "", "s1")) == FOLDER
        title = backend.choose_folder.call_args.args[0]
        assert "请输入或选择 LabVIEW 安装目录" in title and "vi.lib" in title
    finally:
        runner.close()


def test_failed_sta_init_does_not_uninitialize():
    backend = FakeBackend()
    backend.init_error = OSError(-2147417850, "RPC_E_CHANGED_MODE")
    with pytest.raises(RuntimeError, match="STA initialization.*conflicting COM apartment") as raised:
        WindowsDialogRunner(backend)
    assert raised.value.__cause__ is backend.init_error
    assert [name for name, _ in backend.calls] == ["init"]


def test_unknown_kind_and_closed_runner_never_open_dialog():
    backend = FakeBackend()
    runner = WindowsDialogRunner(backend)
    try:
        with pytest.raises(ValueError, match="file/folder"):
            runner(request("unknown"))
    finally:
        runner.close()
    with pytest.raises(RuntimeError, match="closed"):
        runner(request())
    assert [name for name, _ in backend.calls] == ["init", "uninit"]


def test_cross_thread_call_and_close_rejected_including_after_close():
    backend = FakeBackend()
    runner = WindowsDialogRunner(backend)
    errors = []

    def wrong_thread():
        for action in (lambda: runner(request()), runner.close):
            try:
                action()
            except RuntimeError as error:
                errors.append(str(error))

    try:
        thread = threading.Thread(target=wrong_thread)
        thread.start()
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert [name for name, _ in backend.calls] == ["init"]
    finally:
        runner.close()
    thread = threading.Thread(target=wrong_thread)
    thread.start()
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert len(errors) == 4
    assert all("owner thread" in error for error in errors)
    assert [name for name, _ in backend.calls] == ["init", "uninit"]


@pytest.mark.parametrize("path", [b"ANSI bytes", "", "C:\\one\0two", 123])
def test_runner_rejects_lossy_or_malformed_paths(path):
    backend = FakeBackend()
    backend.path = path
    runner = WindowsDialogRunner(backend)
    try:
        with pytest.raises(RuntimeError, match="Unicode filesystem path"):
            runner(request())
    finally:
        runner.close()


class NativeError(Exception):
    def __init__(self, winerror):
        self.winerror = winerror
        super().__init__(winerror, "native failure")


@pytest.fixture
def native():
    com = SimpleNamespace(
        COINIT_APARTMENTTHREADED=2, CoInitializeEx=Mock(), CoUninitialize=Mock()
    )
    gui = SimpleNamespace(
        error=NativeError,
        GetForegroundWindow=Mock(return_value=1234), IsIconic=Mock(return_value=False),
        ShowWindow=Mock(), SetForegroundWindow=Mock(),
        GetOpenFileNameW=Mock(return_value=(FILE, None, 0)),
        CommDlgExtendedError=Mock(return_value=0),
    )
    con = SimpleNamespace(
        OFN_FILEMUSTEXIST=0x1000, OFN_PATHMUSTEXIST=0x0800,
        OFN_EXPLORER=0x80000, OFN_NOCHANGEDIR=0x0008, SW_RESTORE=9,
    )
    shell = SimpleNamespace(
        SHBrowseForFolder=Mock(return_value=([b"opaque PIDL"], "display", 0)),
        SHGetPathFromIDListW=Mock(return_value=FOLDER),
        SHGetPathFromIDList=Mock(side_effect=AssertionError("ANSI API must not be called")),
    )
    shellcon = SimpleNamespace(BIF_RETURNONLYFSDIRS=1, BIF_EDITBOX=16)
    backend = PyWin32PickerBackend(
        pythoncom=com, win32gui=gui, win32con=con, shell=shell, shellcon=shellcon
    )
    return SimpleNamespace(backend=backend, com=com, gui=gui, shell=shell, con=con,
                           shellcon=shellcon)


def test_native_wide_file_arguments_and_sta_calls(native):
    runner = WindowsDialogRunner(native.backend)
    try:
        assert runner(request()) == FILE
    finally:
        runner.close()
    native.com.CoInitializeEx.assert_called_once_with(2)
    native.com.CoUninitialize.assert_called_once_with()
    kwargs = native.gui.GetOpenFileNameW.call_args.kwargs
    assert kwargs == {
        "hwndOwner": 1234, "Title": "选择 LabVIEW VI 文件",
        "Filter": "LabVIEW VI\0*.vi\0所有文件\0*.*\0\0", "FilterIndex": 1,
        "Flags": 0x1000 | 0x0800 | 0x80000 | 0x0008,
    }
    native.gui.CommDlgExtendedError.assert_not_called()


@pytest.mark.parametrize("captured,extended,canceled", [(0, 0, True), (12291, 12291, False),
                                                        (12291, 0, False), (0, 12291, False)])
def test_native_file_cancel_distinct_from_failure(native, captured, extended, canceled):
    error = NativeError(captured)
    native.gui.GetOpenFileNameW.side_effect = error
    native.gui.CommDlgExtendedError.return_value = extended
    if canceled:
        assert native.backend.choose_file() is None
    else:
        with pytest.raises(NativeError) as raised:
            native.backend.choose_file()
        assert raised.value is error
    native.gui.CommDlgExtendedError.assert_called_once_with()


def test_file_non_native_failure_is_not_misreported_as_cancel(native):
    native.gui.GetOpenFileNameW.side_effect = TypeError("bad wrapper arguments")
    with pytest.raises(TypeError):
        native.backend.choose_file()
    native.gui.CommDlgExtendedError.assert_not_called()


def test_native_folder_uses_unicode_pidl_conversion_and_sdk_flags(native):
    assert native.backend.choose_folder() == FOLDER
    native.shell.SHBrowseForFolder.assert_called_once_with(
        1234, None, "选择 LabVIEW VI 文件夹", 1 | 16 | 0x0040
    )
    native.shell.SHGetPathFromIDListW.assert_called_once_with([b"opaque PIDL"])
    native.shell.SHGetPathFromIDList.assert_not_called()


def test_native_folder_cancel_tuple_does_not_convert_pidl(native):
    native.shell.SHBrowseForFolder.return_value = (None, None, None)
    assert native.backend.choose_folder() is None
    native.shell.SHGetPathFromIDListW.assert_not_called()


@pytest.mark.parametrize("operation", ["SHBrowseForFolder", "SHGetPathFromIDListW"])
def test_native_folder_failures_propagate(native, operation):
    error = OSError("shell failure")
    getattr(native.shell, operation).side_effect = error
    with pytest.raises(OSError) as raised:
        native.backend.choose_folder()
    assert raised.value is error


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_native_paths_must_not_be_ansi_bytes(native, kind):
    if kind == "file":
        native.gui.GetOpenFileNameW.return_value = (b"lost characters", None, 0)
    else:
        native.shell.SHGetPathFromIDListW.return_value = b"lost characters"
    with pytest.raises(RuntimeError, match="Unicode filesystem path"):
        getattr(native.backend, "choose_" + kind)()


def test_missing_wide_shell_api_fails_before_sta_or_dialog(native):
    del native.shell.SHGetPathFromIDListW
    with pytest.raises(RuntimeError, match="SHGetPathFromIDListW.*update pywin32"):
        PyWin32PickerBackend(
            pythoncom=native.com, win32gui=native.gui, win32con=native.con,
            shell=native.shell, shellcon=native.shellcon,
        )
    native.com.CoInitializeEx.assert_not_called()
    native.shell.SHBrowseForFolder.assert_not_called()
    native.shell.SHGetPathFromIDList.assert_not_called()


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_native_picker_restores_foreground_owner(native, kind):
    native.gui.IsIconic.return_value = True
    getattr(native.backend, "choose_" + kind)()
    native.gui.ShowWindow.assert_called_once_with(1234, 9)
    native.gui.SetForegroundWindow.assert_called_once_with(1234)


def test_focus_denial_does_not_masquerade_as_picker_cancel(native):
    native.gui.SetForegroundWindow.side_effect = NativeError(5)
    assert native.backend.choose_file() == FILE


def test_native_init_conflict_is_not_balanced_with_spurious_uninit(native):
    error = NativeError(-2147417850)
    native.com.CoInitializeEx.side_effect = error
    with pytest.raises(RuntimeError) as raised:
        WindowsDialogRunner(native.backend)
    assert raised.value.__cause__ is error
    native.com.CoUninitialize.assert_not_called()
    native.gui.GetOpenFileNameW.assert_not_called()
    native.shell.SHBrowseForFolder.assert_not_called()
