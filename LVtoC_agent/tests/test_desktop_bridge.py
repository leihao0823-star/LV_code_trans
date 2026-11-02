# Domain split from test_desktop_agent.py; original test bodies and final helper bindings retained.
from __future__ import annotations

import sys

from pathlib import Path

from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.batch.orchestrator import BatchResult

from lv_trans.bridge import labview_bitness

from lv_trans.bridge.client import (
    BlockingDialogError,
    OperationCanceledError,
    run_vi_async_with_polling,
    run_vi_with_timeout,
)

from lv_trans.common.exceptions import (
    ComDisconnectedError,
    ComTimeoutError,
    ExtractError,
    ExtractErrorCode,
)

from lv_trans.common.logger import set_log_file

from lv_trans.desktop_client import (
    CompatibleChatClient,
    MODEL_PROVIDER_PRESETS,
    ModelSettings,
    approval_candidate_vi_paths,
    assistant_message_from_payload,
    compact_messages,
    content_from_payload,
    fallback_conversion_target,
    labview_instability_reason,
    model_provider_preset,
    normalize_anthropic_endpoint,
    normalize_chat_endpoint,
    normalize_model_provider,
    persisted_tool_memory,
    remembered_subvi_paths,
    recently_operated_folder_paths,
    recently_operated_vi_paths,
    requests_complete_vi_analysis,
    tool_calls_from_message,
    upsert_persisted_tool_memory,
)

from lv_trans.desktop_client import (
    _CONTINUATION_TAIL_CHARS,
    _SECTION_STUB_HEADER,
    _collect_artifact_paths,
    _continuation_bridge_message,
    _fit_messages_to_budget,
    _is_refetchable_section,
    agent_may_analyze_discovered_subvis,
    agent_may_self_read,
    pending_subvi_reads,
)

from lv_trans.desktop_client import announces_pending_tool_work

from lv_trans.desktop_client import vi_access_instruction

from lv_trans.desktop_runtime import (
    desktop_runtime_problem,
    missing_desktop_modules,
)

from lv_trans.desktop_tools import (
    DesktopToolRegistry,
    discover_existing_subvi_paths,
    extract_vi_folder_paths,
    extract_vi_paths,
    requested_conversion_target,
    tool_result_text,
)

from lv_trans.desktop_tools import (
    VI_PERMISSION_ASK,
    VI_PERMISSION_AUTO,
    VI_PERMISSION_FULL,
    DesktopToolRegistry,
)

from lv_trans.desktop_tools import (
    VI_PERMISSION_AUTO,
    DesktopToolRegistry,
    _compact_model_value,
    build_pseudocode_outline,
    tool_result_text,
)

from lv_trans.desktop_tools import DesktopToolRegistry, VI_PERMISSION_AUTO

from lv_trans.desktop_tools import discover_existing_subvi_paths

from tempfile import TemporaryDirectory

from types import SimpleNamespace

from unittest.mock import patch

import json

import os

import pytest

import struct

import threading

import time

def test_batch_result_serializes_dialogs_dismissed():
    r = BatchResult(root="X", target="python", dialogs_dismissed=3)
    assert r.to_dict()["dialogs_dismissed"] == 3

def test_default_dialogs_dismissed_zero():
    assert BatchResult(root="X", target="python").to_dict()["dialogs_dismissed"] == 0

def test_dialogs_dismissed_count_no_guard(monkeypatch):
    # 守卫未启动（None）→ 0，不抛
    from lv_trans.bridge.client import ViAdvisorClient
    monkeypatch.setattr(ViAdvisorClient, "_dialog_guard", None, raising=False)
    assert BatchResult._dialogs_dismissed_count() == 0

def test_dialogs_dismissed_count_reads_guard(monkeypatch):
    from lv_trans.bridge.client import ViAdvisorClient

    class _FakeGuard:
        closed_count = 7

    monkeypatch.setattr(ViAdvisorClient, "_dialog_guard", _FakeGuard(), raising=False)
    assert BatchResult._dialogs_dismissed_count() == 7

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

def test_blocking_dialog_invalidates_without_restart_or_retry(monkeypatch):
    from lv_trans.bridge.client import ViAdvisorClient

    advisor = ViAdvisorClient(allow_process_restart=True)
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
    assert restarts == []
    assert not advisor.session_valid

def test_cancel_of_blocked_com_invalidates_without_force_stopping_labview(monkeypatch):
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

    assert cleaned == []
    assert advisor.session_valid is False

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

def test_labview_vi_dispatch_ignores_makepy_default_interface(monkeypatch):
    from lv_trans.bridge import client

    marker = object()

    class _Dynamic:
        @staticmethod
        def Dispatch(raw):
            assert raw is marker
            return raw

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
    assert client._wrap_existing_vi(marker) is marker
    with pytest.raises(client.ViAdvisorError, match="existing COM interface"):
        client._wrap_existing_vi("LabVIEW.Application")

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

def test_connect_probes_pin_one_owning_sta_without_publishing_reference(fake_sta_binding):
    from lv_trans.bridge import client

    class Application:
        Version = "20.0.1f1"

    events = fake_sta_binding(Application())
    advisor = client.ViAdvisorClient()
    try:
        assert advisor.connect() == "20.0.1f1"
        assert advisor.connect() == "20.0.1f1"
        assert advisor.binding_state == "attached"
    finally:
        advisor.close()
    assert [name for name, _ in events] == ["init", "attach", "uninit"]
    assert len({thread for _, thread in events}) == 1
    assert events[0][1] != threading.get_ident()
    assert advisor._lv is None
    assert advisor._com_owner_thread is None
    assert not advisor.session_valid

def test_connect_classfactory_failure_never_restarts_or_retries(monkeypatch, fake_sta_binding):
    from lv_trans.bridge import client, com_binding

    calls, restarts = [], []
    def bind():
        calls.append("attach")
        original = OSError(-2147221231, "ClassFactory 无法供应请求的类")
        raise com_binding.binding_error(ExtractErrorCode.COM_BINDING_FAILED,
                                        "attachment failed", "active_object", original)

    events = fake_sta_binding(binder=bind)
    advisor = client.ViAdvisorClient(allow_process_restart=True)
    monkeypatch.setattr(advisor, "restart_labview", lambda *args, **kwargs: restarts.append(args))
    monkeypatch.setenv("LV_TRANS_AUTO_RESTART", "1")
    monkeypatch.setenv("LV_TRANS_COM_RESTARTS", "3")
    try:
        with pytest.raises(ExtractError) as caught:
            advisor.connect()
        assert caught.value.code == ExtractErrorCode.COM_BINDING_FAILED
        assert caught.value.details["hresult_hex"] == "0x80040111"
        assert not caught.value.session_valid and not advisor.session_valid
        advisor.set_cancel_event(threading.Event())
        with pytest.raises(ExtractError) as second:
            advisor.connect()
        assert second.value.code == ExtractErrorCode.LV_SESSION_UNHEALTHY
    finally:
        advisor.close()
    assert calls == ["attach"] and restarts == []
    assert [name for name, _ in events] == ["init", "attach", "uninit"]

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

def test_isolated_project_mode_is_rejected_before_any_com(monkeypatch):
    from lv_trans.bridge import com_binding

    monkeypatch.setenv("LV_TRANS_ISOLATED_COM", "true")
    monkeypatch.setattr(com_binding, "labview_process_inventory", lambda: pytest.fail("policy must reject before observation/COM"))
    with pytest.raises(ExtractError) as caught:
        com_binding.attach_existing_application()
    assert caught.value.code.value == "COM_BINDING_MISMATCH"
    assert caught.value.details["stage"] == "binding_policy"
    assert not caught.value.session_valid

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
def test_com_failure_never_restarts_or_retries_even_with_legacy_policy(monkeypatch, error):
    from lv_trans.bridge.client import ViAdvisorClient

    advisor = ViAdvisorClient(allow_process_restart=True)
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

    with pytest.raises(type(error)) as caught:
        advisor._invoke_tool("tool", {})
    assert caught.value is error
    assert not advisor.session_valid
    assert len(calls) == 1
    assert restarts == []

def test_auto_restart_can_be_disabled(monkeypatch):
    from lv_trans.bridge.client import ViAdvisorClient

    advisor = ViAdvisorClient(allow_process_restart=True)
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

def test_restart_is_not_attempted_and_original_com_reason_is_reported(monkeypatch):
    from lv_trans.bridge.client import ViAdvisorClient, ViAdvisorError

    advisor = ViAdvisorClient(allow_process_restart=True)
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

    with pytest.raises(ComTimeoutError, match="COM stalled") as caught:
        advisor._invoke_tool("tool", {})
    assert caught.value.code == ExtractErrorCode.COM_TIMEOUT
    assert not advisor.session_valid

def test_second_com_failure_is_not_restarted_forever(monkeypatch):
    from lv_trans.bridge.client import ViAdvisorClient

    advisor = ViAdvisorClient(allow_process_restart=True)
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
    assert len(calls) == 1
    assert restarts == []
    assert not advisor.session_valid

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

def test_target_vi_behavior_probe_never_restarts_or_retries(monkeypatch, tmp_path):
    from lv_trans.bridge.client import ViAdvisorClient

    vi_path = tmp_path / "C to F.vi"
    vi_path.write_bytes(b"")
    advisor = ViAdvisorClient(allow_process_restart=True)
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

    with pytest.raises(ComDisconnectedError, match="RPC server unavailable"):
        advisor.run_vi(vi_path, {"Celsius": 0.0}, ["Fahrenheit"])
    assert len(calls) == 1
    assert restarts == []
    assert not advisor.session_valid

def test_restart_labview_cannot_reset_session_without_verified_process_identity(monkeypatch):
    from lv_trans.bridge import client

    advisor = client.ViAdvisorClient(allow_process_restart=True)
    advisor._session_valid = False
    calls = []

    def restart_process(reason, *, observed_generation=None):
        calls.append((reason, observed_generation))
        return "20.0", True

    monkeypatch.setattr(client, "_restart_labview_process", restart_process)
    with pytest.raises(client.ViAdvisorError, match="identity is unverified"):
        advisor.restart_labview("COM_TIMEOUT", observed_generation=7)
    assert advisor._lv is None
    assert advisor.session_valid is False
    assert advisor.restart_count == 0
    assert advisor.last_restart_reason == ""
    assert calls == []

def test_unsafe_restart_does_not_stop_start_or_schedule_global_guard(monkeypatch):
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

    advisor = client.ViAdvisorClient(allow_process_restart=True)
    monkeypatch.setattr(client.ViAdvisorClient, "_dialog_guard", Guard())
    monkeypatch.setattr(
        client,
        "_restart_labview_process",
        lambda *_args, **_kwargs: ("20.0", True),
    )
    monkeypatch.setattr(client.threading, "Timer", ImmediateTimer)
    monkeypatch.setenv("LV_TRANS_RESTART_GUARD_DELAY", "3")

    with pytest.raises(client.ViAdvisorError, match="identity is unverified"):
        advisor.restart_labview("COM_TIMEOUT")
    advisor._ensure_dialog_guard()
    assert events == []

def test_concurrent_restart_generation_does_not_kill_fresh_process(monkeypatch):
    from lv_trans.bridge import client

    original_generation = client._LABVIEW_RESTART_GENERATION
    monkeypatch.setattr(client, "_LABVIEW_RESTART_GENERATION", original_generation + 1)
    monkeypatch.setattr(
        client,
        "_terminate_labview_process",
        lambda: pytest.fail("fresh LabVIEW process must not be terminated"),
    )
    with pytest.raises(client.ViAdvisorError, match="identity is unverified"):
        client._restart_labview_process("stale worker", observed_generation=original_generation)

def test_labview_executable_override_never_authorizes_launch(monkeypatch, tmp_path):
    from lv_trans.bridge import client

    executable = tmp_path / "LabVIEW.exe"
    executable.write_bytes(b"")
    launched = []

    def popen(args, **kwargs):
        launched.append((args, kwargs))
        return object()

    monkeypatch.setenv("LV_TRANS_LABVIEW_EXE", str(executable))
    monkeypatch.setattr(client.subprocess, "Popen", popen)
    with pytest.raises(client.ViAdvisorError, match="cannot launch"):
        client._launch_labview_process()
    assert launched == []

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

def _load_bridge_config():
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "lv_trans" / "bridge" / "config.py"
    spec = importlib.util.spec_from_file_location("bridge_config_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def test_tools_default_to_ni_x64_even_when_repo_copy_exists(monkeypatch):
    monkeypatch.delenv("LV_TOOLS_ROOT", raising=False)
    # A repository copy (or any other existing path) must not alter the default.
    monkeypatch.setattr(Path, "exists", lambda self: True)
    config = _load_bridge_config()
    root = Path(
        r"C:\Program Files\National Instruments\LabVIEW 2020\examples\VIRobotics\AI Agent\tools"
    )
    assert config.DEFAULT_LV_TOOLS_ROOT == root
    assert config.VI_ADVISOR_ROOT == root / "vi_advisor"
    assert set(config.TOOL_VIS) == {
        "get_labview_vi_content", "get_subvi_info",
        "get_vis_of_a_folder", "get_labview_example_folder",
    }
    for name, path in config.TOOL_VIS.items():
        assert path == root / "vi_advisor" / name / f"{name}.vi"

def test_tools_explicit_client_overrides_environment(monkeypatch, tmp_path):
    from lv_trans.bridge import client

    env_root = tmp_path / "environment_tools"
    monkeypatch.setenv("LV_TOOLS_ROOT", str(env_root))
    # The undocumented legacy variable is not an additional configuration source.
    monkeypatch.setenv("LV_TRANS_LABVIEW_TOOLS_ROOT", str(tmp_path / "ignored"))
    config = _load_bridge_config()
    assert config.DEFAULT_LV_TOOLS_ROOT == env_root
    monkeypatch.setattr(client, "TOOL_VIS", config.TOOL_VIS)
    assert client.ViAdvisorClient()._tool_vis == config.TOOL_VIS
    explicit_root = tmp_path / "explicit_tools"
    advisor = client.ViAdvisorClient(tools_root=explicit_root)
    for name, path in advisor._tool_vis.items():
        assert path == explicit_root / "vi_advisor" / name / f"{name}.vi"
    monkeypatch.delenv("LV_TOOLS_ROOT")
    assert config._resolve_tools_root() == config._NI_TOOLS_ROOT

def test_missing_tools_do_not_fall_back_or_connect_com(monkeypatch, tmp_path):
    from lv_trans.bridge import client

    missing_root = tmp_path / "missing_tools"
    advisor = client.ViAdvisorClient(tools_root=missing_root)
    monkeypatch.setattr(advisor, "_ensure_dialog_guard", lambda: None)
    monkeypatch.setattr(advisor, "_dialog_checkpoint", lambda: None)
    monkeypatch.setattr(
        advisor._sta_session, "call",
        lambda *_args, **_kwargs: pytest.fail("missing tools must fail before COM"),
    )
    with pytest.raises(client.ViAdvisorError, match="Tool VI not found") as error:
        advisor._invoke_tool_once("get_subvi_info", {})
    assert str(missing_root) in str(error.value)
    assert advisor._lv is None

dg = pytest.importorskip(
    "lv_trans.bridge.dialog_guard",
    reason="dialog_guard uses ctypes.windll (Windows only)",
)

@pytest.fixture(autouse=True)
def _isolate_model_io(monkeypatch, tmp_path):
    """No test may use user settings, credentials, or a real model endpoint."""
    class Store:
        def get_api_key(self, *args, **kwargs):
            return ''
        def set_api_key(self, *args, **kwargs):
            pass
    for module in ('lv_trans.llm.secrets', 'lv_trans.llm.model_settings',
                   'lv_trans.desktop_client'):
        monkeypatch.setattr(module + '.get_secret_store', lambda: Store())
    for module in ('lv_trans.llm.model_settings', 'lv_trans.desktop_client'):
        monkeypatch.setattr(module + '.app_data_dir', lambda: tmp_path / 'settings')
    def deny_network(*args, **kwargs):
        raise AssertionError('Real network access forbidden in offline tests')
    monkeypatch.setattr('urllib.request.urlopen', deny_network)

pytestmark = pytest.mark.integration
