"""COM Run timeout — abort hung vi_advisor calls."""

from __future__ import annotations

import struct
import sys
import time

import pytest

from lv_trans.bridge.client import (
    BlockingDialogError,
    OperationCanceledError,
    run_vi_async_with_polling,
    run_vi_with_timeout,
)
from lv_trans.common.exceptions import (
    ComDisconnectedError,
    ComTimeoutError,
    ExtractErrorCode,
)


class _SlowVi:
    def __init__(self, sleep_s: float):
        self.sleep_s = sleep_s
        self.aborted = False

    def Run(self, _async: bool = False) -> None:
        time.sleep(self.sleep_s)

    def Abort(self) -> None:
        self.aborted = True


def test_run_vi_with_timeout_raises_and_aborts():
    vi = _SlowVi(2.0)
    with pytest.raises(ComTimeoutError) as ei:
        run_vi_with_timeout(vi, 0.3)
    assert ei.value.code == ExtractErrorCode.COM_TIMEOUT
    assert vi.aborted is True


def test_run_vi_with_timeout_success():
    vi = _SlowVi(0.05)
    run_vi_with_timeout(vi, 2.0)
    assert vi.aborted is False


def test_call_with_timeout_covers_pre_run_hang():
    from lv_trans.bridge.client import call_with_timeout

    def hang():
        time.sleep(2.0)
        return "ok"

    with pytest.raises(ComTimeoutError):
        call_with_timeout(hang, 0.25, label="connect")


class _AsyncVi:
    def __init__(self, states: list[int]):
        self.states = states
        self.index = 0
        self.async_arg = None
        self.aborted = False

    def Run(self, async_arg: bool = False) -> None:
        self.async_arg = async_arg

    @property
    def ExecState(self) -> int:
        state = self.states[min(self.index, len(self.states) - 1)]
        self.index += 1
        return state

    def Abort(self) -> None:
        self.aborted = True


def test_async_polling_finishes_without_cross_thread_abort():
    vi = _AsyncVi([2, 3, 1])
    run_vi_async_with_polling(vi, 1.0, poll_interval=0.001)
    assert vi.async_arg is True
    assert vi.aborted is False


def test_async_polling_aborts_in_owning_thread_on_timeout():
    vi = _AsyncVi([2])
    with pytest.raises(ComTimeoutError):
        run_vi_async_with_polling(vi, 0.01, poll_interval=0.001)
    assert vi.async_arg is True
    assert vi.aborted is True


def test_async_polling_aborts_immediately_when_stop_event_is_set():
    vi = _AsyncVi([2])

    class CancelAfterStart:
        calls = 0

        def is_set(self):
            self.calls += 1
            return self.calls >= 3

    with pytest.raises(OperationCanceledError):
        run_vi_async_with_polling(
            vi,
            10.0,
            poll_interval=0.001,
            cancel_event=CancelAfterStart(),
        )

    assert vi.async_arg is True
    assert vi.aborted is True


def test_async_polling_aborts_when_dialog_guard_closed_blocking_modal():
    vi = _AsyncVi([2])

    with pytest.raises(BlockingDialogError) as exc:
        run_vi_async_with_polling(
            vi,
            10.0,
            poll_interval=0.001,
            abort_condition=lambda: "class=#32770 title=Authentication",
        )

    assert "Authentication" in str(exc.value)
    assert vi.aborted is True


def test_call_with_timeout_observes_cancel_while_pre_run_com_is_blocked():
    from lv_trans.bridge.client import call_with_timeout

    class CancelSoon:
        calls = 0

        def is_set(self):
            self.calls += 1
            return self.calls >= 3

    started = time.monotonic()
    with pytest.raises(OperationCanceledError) as exc:
        call_with_timeout(
            lambda: time.sleep(2),
            10,
            label="blocked dispatch",
            cancel_event=CancelSoon(),
        )

    assert time.monotonic() - started < 1
    assert exc.value.session_valid is False


def test_call_with_timeout_detects_dialog_during_pre_run_com_block():
    from lv_trans.bridge.client import call_with_timeout

    class DialogSoon:
        calls = 0

        def __call__(self):
            self.calls += 1
            return "Authentication" if self.calls >= 2 else ""

    started = time.monotonic()
    with pytest.raises(BlockingDialogError) as exc:
        call_with_timeout(
            lambda: time.sleep(2),
            10,
            label="blocked GetVIReference",
            abort_condition=DialogSoon(),
        )

    assert time.monotonic() - started < 1
    assert exc.value.session_valid is False


def test_blocking_dialog_restarts_invalid_session_without_retrying_vi(monkeypatch):
    from lv_trans.bridge.client import ViAdvisorClient

    advisor = ViAdvisorClient()
    calls = []
    restarts = []

    def blocked(*_args, **_kwargs):
        calls.append(1)
        raise BlockingDialogError("Authentication", session_valid=False)

    monkeypatch.setattr(advisor, "_invoke_tool_once", blocked)
    monkeypatch.setattr(
        advisor,
        "restart_labview",
        lambda reason, **_kwargs: restarts.append(reason),
    )
    monkeypatch.setenv("LV_TRANS_AUTO_RESTART", "1")

    with pytest.raises(BlockingDialogError):
        advisor._invoke_tool("tool", {})

    assert len(calls) == 1
    assert restarts == ["Authentication"]


def test_cancel_of_blocked_com_force_cleans_invalid_labview_session(monkeypatch):
    from lv_trans.bridge.client import ViAdvisorClient

    advisor = ViAdvisorClient()
    cleaned = []
    monkeypatch.setattr(
        advisor,
        "_invoke_tool_once",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OperationCanceledError(session_valid=False)
        ),
    )
    monkeypatch.setattr(advisor, "force_cancel", lambda: cleaned.append(True))

    with pytest.raises(OperationCanceledError):
        advisor._invoke_tool("tool", {})

    assert cleaned == [True]


def test_agent_stops_current_vi_after_dialog_guard_aborts_subvi_tool(tmp_path):
    from lv_trans.bridge.agent import ConversionTask, LvTransAgent

    vi_path = tmp_path / "Password Protected.vi"
    vi_path.write_bytes(b"")

    class Client:
        cancel_requested = False
        content_calls = 0

        @staticmethod
        def connect():
            return "20.0"

        @staticmethod
        def get_subvi_info(_path, _need_pic):
            raise BlockingDialogError(
                "LabVIEW 阻塞窗口已自动关闭：Authentication"
            )

        def get_vi_content(self, _path, _need_pic):
            self.content_calls += 1
            return "must not run"

    client = Client()
    result = LvTransAgent(client=client).extract(ConversionTask(vi_path=vi_path))

    assert not result.pseudo_code
    assert "Authentication" in result.errors[0]
    assert client.content_calls == 0


def test_labview_dispatch_ignores_makepy_default_interface(monkeypatch):
    from lv_trans.bridge import client

    marker = object()

    class _Dynamic:
        @staticmethod
        def Dispatch(progid: str):
            assert progid == "LabVIEW.Application"
            return marker

    class _Client:
        dynamic = _Dynamic()

        @staticmethod
        def Dispatch(_progid: str):
            raise AssertionError("makepy-sensitive Dispatch must not be used")

    monkeypatch.setattr(client, "_win32com_client", lambda: _Client())
    monkeypatch.setenv(
        "LV_TRANS_LABVIEW_BITNESS",
        str(struct.calcsize("P") * 8),
    )
    assert client._dispatch_labview_application() is marker


def test_labview_dispatch_rejects_wrong_python_bitness(monkeypatch):
    from lv_trans.bridge import client

    class _Dynamic:
        @staticmethod
        def Dispatch(_progid: str):
            raise AssertionError("COM must not dispatch with the wrong bitness")

    class _Client:
        dynamic = _Dynamic()

    monkeypatch.setattr(client, "_win32com_client", lambda: _Client())
    monkeypatch.setattr(
        client.labview_bitness,
        "current_python_bitness",
        lambda: 64,
    )
    monkeypatch.setenv("LV_TRANS_LABVIEW_BITNESS", "32")

    with pytest.raises(client.ViAdvisorError, match="当前 Python 为 64 位"):
        client._dispatch_labview_application()


def test_connect_initializes_and_close_balances_current_com_apartment(monkeypatch):
    from lv_trans.bridge import client

    events = []

    class PythonCom:
        @staticmethod
        def CoInitialize():
            events.append("init")

        @staticmethod
        def CoUninitialize():
            events.append("uninit")

    class Application:
        Version = "20.0.1f1"

    monkeypatch.setitem(sys.modules, "pythoncom", PythonCom)
    monkeypatch.setattr(client, "_dispatch_labview_application", Application)
    advisor = client.ViAdvisorClient()

    assert advisor.connect() == "20.0.1f1"
    assert advisor.connect() == "20.0.1f1"
    advisor.close()
    assert events == ["init", "uninit"]


def test_connect_classfactory_failure_restarts_and_retries_once(monkeypatch):
    from lv_trans.bridge import client

    events = []
    dispatch_calls = []
    restarts = []

    class PythonCom:
        @staticmethod
        def CoInitialize():
            events.append("init")

        @staticmethod
        def CoUninitialize():
            events.append("uninit")

    class Application:
        Version = "20.0.1f1"

    def dispatch():
        dispatch_calls.append(1)
        if len(dispatch_calls) <= 2:
            raise OSError(
                -2147221231,
                "ClassFactory 无法供应请求的类",
            )
        return Application()

    advisor = client.ViAdvisorClient()

    def restart(reason, **_kwargs):
        restarts.append(reason)
        advisor._session_valid = True
        return "20.0.1f1"

    monkeypatch.setitem(sys.modules, "pythoncom", PythonCom)
    monkeypatch.setattr(client, "_dispatch_labview_application", dispatch)
    monkeypatch.setattr(advisor, "restart_labview", restart)
    monkeypatch.setenv("LV_TRANS_AUTO_RESTART", "1")
    monkeypatch.setenv("LV_TRANS_COM_RESTARTS", "1")
    monkeypatch.setenv("LV_TRANS_CONNECT_SETTLE_TIMEOUT", "2")

    assert advisor.connect() == "20.0.1f1"
    advisor.close()

    assert len(dispatch_calls) == 3
    assert len(restarts) == 1
    assert "COM_DISCONNECTED during connect" in restarts[0]
    assert events == [
        "init",
        "uninit",
        "init",
        "uninit",
        "init",
        "uninit",
    ]


def test_agent_records_structured_code_after_connection_recovery_exhausted(
    tmp_path,
):
    from lv_trans.bridge.agent import ConversionTask, LvTransAgent

    vi_path = tmp_path / "connect failure.vi"
    vi_path.write_bytes(b"")

    class Client:
        @staticmethod
        def connect():
            raise ComDisconnectedError("ClassFactory still unavailable")

    result = LvTransAgent(client=Client()).extract(
        ConversionTask(vi_path=vi_path)
    )

    assert not result.pseudo_code
    assert result.error_codes == [ExtractErrorCode.COM_DISCONNECTED.value]
    assert "ClassFactory still unavailable" in result.errors[0]


def test_isolated_com_defaults_off_and_can_be_enabled(monkeypatch):
    from lv_trans.bridge import client

    monkeypatch.delenv("LV_TRANS_ISOLATED_COM", raising=False)
    assert client._isolated_com_enabled() is False
    monkeypatch.setenv("LV_TRANS_ISOLATED_COM", "true")
    assert client._isolated_com_enabled() is True


def test_isolated_project_has_independent_target_and_vi_server():
    from lv_trans.bridge.client import _ISOLATED_PROJECT_XML

    assert 'Type="My Computer"' in _ISOLATED_PROJECT_XML
    assert 'Name="server.vi.callsEnabled"' in _ISOLATED_PROJECT_XML
    assert 'Name="server.tcp.enabled"' in _ISOLATED_PROJECT_XML


def test_rpc_failures_are_classified_as_com_disconnects():
    from lv_trans.bridge.client import _is_com_disconnect_error

    assert _is_com_disconnect_error(OSError("The remote procedure call failed"))
    assert _is_com_disconnect_error(OSError("远程过程调用失败。"))
    assert _is_com_disconnect_error(OSError("0x80010108 RPC_E_DISCONNECTED"))
    assert _is_com_disconnect_error(OSError("Call was rejected by callee"))
    assert _is_com_disconnect_error(OSError("ClassFactory 无法供应请求的类"))
    assert _is_com_disconnect_error(AttributeError("LabVIEW.Application.Version"))
    assert not _is_com_disconnect_error(ValueError("ordinary VI error"))


def test_auto_restart_defaults_on_and_retries_are_bounded(monkeypatch):
    from lv_trans.bridge import client

    monkeypatch.delenv("LV_TRANS_AUTO_RESTART", raising=False)
    monkeypatch.delenv("LV_TRANS_COM_RESTARTS", raising=False)
    assert client._auto_restart_enabled() is True
    assert client._com_restart_attempts() == 1

    monkeypatch.setenv("LV_TRANS_AUTO_RESTART", "off")
    assert client._auto_restart_enabled() is False
    monkeypatch.setenv("LV_TRANS_COM_RESTARTS", "99")
    assert client._com_restart_attempts() == 3


@pytest.mark.parametrize(
    "error",
    [
        ComTimeoutError("COM stalled", timeout_seconds=1),
        ComDisconnectedError("RPC server unavailable"),
    ],
)
def test_com_failure_restarts_labview_and_retries_once(monkeypatch, error):
    from lv_trans.bridge.client import ViAdvisorClient

    advisor = ViAdvisorClient()
    calls = []
    restarts = []

    def invoke_once(*_args, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise error
        return "recovered"

    def restart(reason, **_kwargs):
        restarts.append(reason)
        advisor._session_valid = True
        return "20.0"

    monkeypatch.setattr(advisor, "_invoke_tool_once", invoke_once)
    monkeypatch.setattr(advisor, "restart_labview", restart)
    monkeypatch.setenv("LV_TRANS_AUTO_RESTART", "1")
    monkeypatch.setenv("LV_TRANS_COM_RESTARTS", "1")

    assert advisor._invoke_tool("tool", {}) == "recovered"
    assert len(calls) == 2
    assert len(restarts) == 1


def test_auto_restart_can_be_disabled(monkeypatch):
    from lv_trans.bridge.client import ViAdvisorClient

    advisor = ViAdvisorClient()
    restarts = []
    monkeypatch.setattr(
        advisor,
        "_invoke_tool_once",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ComDisconnectedError("RPC server unavailable")
        ),
    )
    monkeypatch.setattr(
        advisor,
        "restart_labview",
        lambda reason, **_kwargs: restarts.append(reason),
    )
    monkeypatch.setenv("LV_TRANS_AUTO_RESTART", "0")

    with pytest.raises(ComDisconnectedError):
        advisor._invoke_tool("tool", {})
    assert restarts == []


def test_restart_failure_is_reported_with_original_com_reason(monkeypatch):
    from lv_trans.bridge.client import ViAdvisorClient, ViAdvisorError

    advisor = ViAdvisorClient()
    monkeypatch.setattr(
        advisor,
        "_invoke_tool_once",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ComTimeoutError("COM stalled", timeout_seconds=1)
        ),
    )
    monkeypatch.setattr(
        advisor,
        "restart_labview",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ViAdvisorError("taskkill denied")
        ),
    )
    monkeypatch.setenv("LV_TRANS_AUTO_RESTART", "1")
    monkeypatch.setenv("LV_TRANS_COM_RESTARTS", "1")

    with pytest.raises(ViAdvisorError, match="Automatic LabVIEW restart failed.*COM_TIMEOUT"):
        advisor._invoke_tool("tool", {})


def test_second_com_failure_is_not_restarted_forever(monkeypatch):
    from lv_trans.bridge.client import ViAdvisorClient

    advisor = ViAdvisorClient()
    calls = []
    restarts = []

    def fail(*_args, **_kwargs):
        calls.append(1)
        raise ComDisconnectedError("RPC server unavailable")

    monkeypatch.setattr(advisor, "_invoke_tool_once", fail)
    monkeypatch.setattr(
        advisor,
        "restart_labview",
        lambda reason, **_kwargs: restarts.append(reason),
    )
    monkeypatch.setenv("LV_TRANS_AUTO_RESTART", "1")
    monkeypatch.setenv("LV_TRANS_COM_RESTARTS", "1")

    with pytest.raises(ComDisconnectedError):
        advisor._invoke_tool("tool", {})
    assert len(calls) == 2
    assert len(restarts) == 1


def test_target_vi_behavior_body_sets_inputs_and_reads_named_outputs(monkeypatch, tmp_path):
    from lv_trans.bridge import client

    vi_path = tmp_path / "C to F.vi"
    vi_path.write_bytes(b"")

    class TargetVI:
        def __init__(self):
            self.values = {}
            self.aborted = False
            self.flags = []

        def _FlagAsMethod(self, name):
            self.flags.append(name)

        def SetControlValue(self, name, value):
            self.values[name] = value

        def GetControlValue(self, name):
            return self.values[name]

        def Abort(self):
            self.aborted = True

        def Run(self, async_arg=False):
            self.values["Fahrenheit"] = self.values["Celsius"] * 9.0 / 5.0 + 32.0

        @property
        def ExecState(self):
            return 1

    target = TargetVI()

    class Application:
        @staticmethod
        def GetVIReference(path):
            assert path == str(vi_path)
            return target

    class Dynamic:
        @staticmethod
        def Dispatch(raw):
            return raw

    class Win32:
        dynamic = Dynamic()

    monkeypatch.setattr(client, "_win32com_client", lambda: Win32())
    advisor = client.ViAdvisorClient()
    result = advisor._run_target_vi_body(
        vi_path,
        {"Celsius": 100.0},
        ("Fahrenheit",),
        lv=Application(),
        run_timeout_seconds=1.0,
    )
    assert result == {"Fahrenheit": 212.0}
    assert target.aborted is True
    assert {"Run", "GetControlValue", "SetControlValue", "Abort"} <= set(target.flags)


def test_target_vi_behavior_probe_restarts_and_retries_once(monkeypatch, tmp_path):
    from lv_trans.bridge.client import ViAdvisorClient

    vi_path = tmp_path / "C to F.vi"
    vi_path.write_bytes(b"")
    advisor = ViAdvisorClient()
    calls = []
    restarts = []

    def run_once(*_args, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ComDisconnectedError("RPC server unavailable")
        return {"Fahrenheit": 32.0}

    def restart(reason, **_kwargs):
        restarts.append(reason)
        advisor._session_valid = True
        return "20.0"

    monkeypatch.setattr(advisor, "_run_target_vi_once", run_once)
    monkeypatch.setattr(advisor, "restart_labview", restart)
    monkeypatch.setenv("LV_TRANS_AUTO_RESTART", "1")
    monkeypatch.setenv("LV_TRANS_COM_RESTARTS", "1")

    assert advisor.run_vi(
        vi_path,
        {"Celsius": 0.0},
        ["Fahrenheit"],
    ) == {"Fahrenheit": 32.0}
    assert len(calls) == 2
    assert len(restarts) == 1


def test_restart_labview_clears_cached_com_and_records_restart(monkeypatch):
    from lv_trans.bridge import client

    advisor = client.ViAdvisorClient()
    advisor._lv = object()
    calls = []

    def restart_process(reason, *, observed_generation=None):
        calls.append((reason, observed_generation))
        return "20.0", True

    monkeypatch.setattr(client, "_restart_labview_process", restart_process)
    version = advisor.restart_labview("COM_TIMEOUT", observed_generation=7)

    assert version == "20.0"
    assert advisor._lv is None
    assert advisor.session_valid is True
    assert advisor.restart_count == 1
    assert advisor.last_restart_reason == "COM_TIMEOUT"
    assert calls == [("COM_TIMEOUT", 7)]


def test_restart_pauses_dialog_guard_during_labview_startup(monkeypatch):
    from lv_trans.bridge import client

    events = []

    class Guard:
        def stop(self):
            events.append("stop")

        def start(self):
            events.append("start")

    class ImmediateTimer:
        def __init__(self, delay, callback):
            events.append(("delay", delay))
            self.callback = callback
            self.daemon = False

        def start(self):
            self.callback()

    advisor = client.ViAdvisorClient()
    monkeypatch.setattr(client.ViAdvisorClient, "_dialog_guard", Guard())
    monkeypatch.setattr(
        client,
        "_restart_labview_process",
        lambda *_args, **_kwargs: ("20.0", True),
    )
    monkeypatch.setattr(client.threading, "Timer", ImmediateTimer)
    monkeypatch.setenv("LV_TRANS_RESTART_GUARD_DELAY", "3")

    advisor.restart_labview("COM_TIMEOUT")
    assert events == ["stop", ("delay", 3.0), "start"]


def test_concurrent_restart_generation_does_not_kill_fresh_process(monkeypatch):
    from lv_trans.bridge import client

    original_generation = client._LABVIEW_RESTART_GENERATION
    monkeypatch.setattr(client, "_LABVIEW_RESTART_GENERATION", original_generation + 1)
    monkeypatch.setattr(
        client,
        "_terminate_labview_process",
        lambda: pytest.fail("fresh LabVIEW process must not be terminated"),
    )
    version, restarted = client._restart_labview_process(
        "stale worker",
        observed_generation=original_generation,
    )
    assert version == ""
    assert restarted is False


def test_labview_executable_override_is_launched_persistently(monkeypatch, tmp_path):
    from lv_trans.bridge import client

    executable = tmp_path / "LabVIEW.exe"
    executable.write_bytes(b"")
    launched = []

    def popen(args, **kwargs):
        launched.append((args, kwargs))
        return object()

    monkeypatch.setenv("LV_TRANS_LABVIEW_EXE", str(executable))
    monkeypatch.setattr(client.subprocess, "Popen", popen)
    client._launch_labview_process()

    assert launched[0][0] == [str(executable)]
    assert launched[0][1]["cwd"] == str(tmp_path)
    assert launched[0][1]["close_fds"] is True

def test_labview_executable_matches_requested_bitness(monkeypatch, tmp_path):
    from lv_trans.bridge import client

    x86_root = tmp_path / "Program Files (x86)"
    x64_root = tmp_path / "Program Files"
    x86_executable = (
        x86_root / "National Instruments" / "LabVIEW 2020" / "LabVIEW.exe"
    )
    x64_executable = (
        x64_root / "National Instruments" / "LabVIEW 2020" / "LabVIEW.exe"
    )
    x86_executable.parent.mkdir(parents=True)
    x64_executable.parent.mkdir(parents=True)
    x86_executable.write_bytes(b"")
    x64_executable.write_bytes(b"")

    monkeypatch.delenv("LV_TRANS_LABVIEW_EXE", raising=False)
    monkeypatch.setattr(client, "TOOL_VIS", {})
    monkeypatch.setenv("ProgramFiles(x86)", str(x86_root))
    monkeypatch.setenv("ProgramW6432", str(x64_root))
    monkeypatch.setenv("ProgramFiles", str(x64_root))

    monkeypatch.setenv("LV_TRANS_LABVIEW_BITNESS", "32")
    assert client._labview_executable() == x86_executable

    monkeypatch.setenv("LV_TRANS_LABVIEW_BITNESS", "64")
    assert client._labview_executable() == x64_executable

