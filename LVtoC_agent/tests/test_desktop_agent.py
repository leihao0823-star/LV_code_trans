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
    ExtractErrorCode,
)
from lv_trans.common.logger import set_log_file
from lv_trans.desktop_app import (
    LVAgentDesktop,
    SettingsDialog,
    VI_PERMISSION_ASK,
    VI_PERMISSION_AUTO,
    VI_PERMISSION_FULL,
    ViPermissionDialog,
    project_request_history,
)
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
from lv_trans.desktop_drop import (
    TkFileDrop,
    discover_vi_files,
    merge_attachments,
    supported_attachment,
)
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


# ===== tests/test_agent_initiated_access.py =====

@pytest.fixture
def never_named(tmp_path):
    """A real VI that appears in no message and no tool memory."""

    vi_path = tmp_path / "Never Named.vi"
    vi_path.write_bytes(b"RSRC")
    return vi_path


def _registry(mode, output_root):
    registry = DesktopToolRegistry(output_root=output_root)
    registry.set_user_approved_paths([], [])
    registry.authorize_from_messages([])
    registry.set_permission_mode(mode)
    return registry


def test_ask_mode_still_refuses_an_unnamed_vi(never_named, tmp_path):
    registry = _registry(VI_PERMISSION_ASK, tmp_path / "out")

    with pytest.raises(PermissionError):
        registry._validated_vi_path(str(never_named))

    assert registry.auto_grants_since(0) == []


@pytest.mark.parametrize("mode", [VI_PERMISSION_AUTO, VI_PERMISSION_FULL])
def test_elevated_modes_grant_and_record_an_unnamed_vi(mode, never_named, tmp_path):
    registry = _registry(mode, tmp_path / "out")
    checkpoint = registry.auto_grant_checkpoint()

    assert registry._validated_vi_path(str(never_named)) == never_named.resolve()

    grants = registry.auto_grants_since(checkpoint)
    assert len(grants) == 1
    assert str(never_named.resolve()) in grants[0]
    assert "代理自行发起" in grants[0]


def test_grant_is_reported_back_in_the_tool_result(never_named, tmp_path):
    registry = _registry(VI_PERMISSION_AUTO, tmp_path / "out")
    checkpoint = registry.auto_grant_checkpoint()
    registry._validated_vi_path(str(never_named))

    result = registry._attach_auto_grant_summary({}, checkpoint)

    assert result["vi_paths_auto_granted"] == 1
    assert "自动放行" in result["vi_access_notices"][0]


def test_missing_file_is_never_granted(tmp_path):
    """A typo must not widen the approved set or leave a bogus audit entry."""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    ghost = tmp_path / "Does Not Exist.vi"

    with pytest.raises(FileNotFoundError):
        registry._validated_vi_path(str(ghost))

    assert registry.auto_grants_since(0) == []
    assert registry.authorized_vi_paths() == []


def test_non_vi_files_stay_out_of_reach(tmp_path):
    """Elevated access covers .vi only — it is not a general file reader."""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    secret = tmp_path / "secrets.txt"
    secret.write_text("token", encoding="utf-8")

    with pytest.raises(ValueError):
        registry._validated_vi_path(str(secret))

    assert registry.auto_grants_since(0) == []


def test_folders_are_not_reachable_without_the_picker(tmp_path):
    """Folder tools stay gated: batch conversion is not a read the agent starts."""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    folder = tmp_path / "somewhere"
    folder.mkdir()

    with pytest.raises(PermissionError):
        registry._validated_vi_folder(str(folder))


def test_unknown_mode_falls_back_to_asking(never_named, tmp_path):
    registry = _registry("nonsense", tmp_path / "out")

    assert registry.permission_mode == VI_PERMISSION_ASK
    with pytest.raises(PermissionError):
        registry._validated_vi_path(str(never_named))


@pytest.mark.parametrize(
    "mode,expected",
    [
        (VI_PERMISSION_ASK, "真实依赖关系发现的子 VI 属于同一解析任务"),
        (VI_PERMISSION_AUTO, "自动同意"),
        (VI_PERMISSION_FULL, "无需申请"),
    ],
)
def test_model_is_told_how_far_it_may_reach(mode, expected):
    """Without this the model refuses work the policy already allows."""

    assert expected in vi_access_instruction(mode)


def test_unknown_mode_instruction_is_the_restrictive_one():
    assert vi_access_instruction(None) == vi_access_instruction(VI_PERMISSION_ASK)


def test_subvi_prompts_keep_child_array_logic_agent_owned():
    from lv_trans.desktop_client import DEFAULT_SYSTEM_PROMPT, _pending_read_prompt

    instruction = vi_access_instruction(VI_PERMISSION_ASK)
    pending = _pending_read_prompt([r"D:\project\Append Array.vi"])
    assert "不要要求用户再次提供子 VI 路径" in instruction
    assert "不能\n要求用户补交子 VI 代码" in DEFAULT_SYSTEM_PROMPT
    assert "数组追加" in DEFAULT_SYSTEM_PROMPT
    assert "数组追加" in pending
    assert "不要把补充分析转交用户" in pending


def test_grants_and_tool_calls_reach_a_log_file(never_named, tmp_path):
    """The desktop app has no console; a stdout-only record is no record."""

    log_path = tmp_path / "logs" / "agent.log"
    assert set_log_file(log_path) == log_path
    try:
        registry = _registry(VI_PERMISSION_AUTO, tmp_path / "out")
        registry._validated_vi_path(str(never_named))
        with pytest.raises(ValueError):
            registry.execute("no_such_tool", {})
    finally:
        set_log_file(None)

    written = log_path.read_text(encoding="utf-8")
    assert str(never_named.resolve()) in written
    assert "代理自行发起" in written
    # Paired begin/fail lines are what localize a hang to one tool call.
    assert "tool begin no_such_tool" in written
    assert "tool fail  no_such_tool" in written


def test_log_file_failure_never_breaks_the_operation(tmp_path, never_named):
    """A bad log target must not take down the read it was describing."""

    set_log_file(tmp_path / "logs" / "agent.log")
    try:
        # Point the sink at a directory: every write will fail.
        blocked = tmp_path / "as_dir"
        blocked.mkdir()
        set_log_file(blocked)
        registry = _registry(VI_PERMISSION_AUTO, tmp_path / "out")

        assert registry._validated_vi_path(str(never_named)) == never_named.resolve()
    finally:
        set_log_file(None)

def test_unique_discovered_subvi_repairs_a_fabricated_parent_path(tmp_path):
    actual = tmp_path / "AIOCalibration" / "SHIL_AOCalibration.vi"
    actual.parent.mkdir()
    actual.write_bytes(b"RSRC")
    wrong = tmp_path / "Trans" / actual.name
    registry = _registry(VI_PERMISSION_AUTO, tmp_path / "out")
    registry._discovered_subvi_paths.append(str(actual.resolve()))
    payload = {
        "tool": "inspect_vi",
        "vi_path": str(actual.resolve()),
        "ok": True,
        "subvi_paths": [],
    }

    with patch.object(registry, "_inspect_vi", return_value=payload) as inspect:
        result = registry.execute("inspect_vi", {"vi_path": str(wrong)})

    inspect.assert_called_once_with(actual.resolve())
    assert result["vi_path"] == str(actual.resolve())
    assert result["vi_paths_resolved_from_subvi_memory"] == 1
    assert str(wrong.resolve()) in result["vi_path_resolution_notices"][0]
    assert str(actual.resolve()) in result["vi_path_resolution_notices"][0]


def test_persisted_tool_memory_rehydrates_the_subvi_path_index(tmp_path):
    actual = tmp_path / "Interfaces" / "6020_hw_AI_cal_scale_offset.vi"
    actual.parent.mkdir()
    actual.write_bytes(b"RSRC")
    wrong = tmp_path / "Trans" / actual.name
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    registry.authorize_from_messages(
        [
            {
                "role": "system",
                "kind": "tool_memory",
                "subvi_paths": [str(actual)],
                "content": "saved tool result",
            }
        ]
    )

    assert registry._validated_vi_path(str(wrong)) == actual.resolve()


def test_ambiguous_discovered_subvi_name_is_never_guessed(tmp_path):
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    first = tmp_path / "one" / "Same.vi"
    second = tmp_path / "two" / "Same.vi"
    for vi_path in (first, second):
        vi_path.parent.mkdir()
        vi_path.write_bytes(b"RSRC")
        registry._discovered_subvi_paths.append(str(vi_path.resolve()))

    with pytest.raises(FileNotFoundError, match="多个同名子 VI"):
        registry._validated_vi_path(str(tmp_path / "wrong" / "Same.vi"))

    assert registry.auto_grants_since(0) == []


def test_path_repair_does_not_bypass_ask_mode_approval(tmp_path):
    actual = tmp_path / "real" / "Child.vi"
    actual.parent.mkdir()
    actual.write_bytes(b"RSRC")
    registry = _registry(VI_PERMISSION_ASK, tmp_path / "out")
    registry._discovered_subvi_paths.append(str(actual.resolve()))

    with pytest.raises(PermissionError):
        registry._validated_vi_path(str(tmp_path / "wrong" / "Child.vi"))


# ===== tests/test_batch_dialog_report.py =====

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


# ===== tests/test_com_timeout.py =====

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


# ===== tests/test_desktop_client.py =====

def test_normalize_chat_endpoint_accepts_glm_root_and_complete_url():
    assert normalize_chat_endpoint("https://open.bigmodel.cn/api/paas/v4") == (
        "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    )
    complete = "https://example.test/v1/chat/completions"
    assert normalize_chat_endpoint(complete) == complete


def test_model_provider_presets_use_canonical_official_endpoints():
    assert tuple(MODEL_PROVIDER_PRESETS) == ("GLM", "GPT", "DeepSeek")
    assert model_provider_preset("GLM").base_url == (
        "https://open.bigmodel.cn/api/paas/v4"
    )
    assert model_provider_preset("OpenAI").base_url == "https://api.openai.com/v1"
    assert model_provider_preset("DeepSeek").base_url == "https://api.deepseek.com"
    assert model_provider_preset("DeepSeek").default_model == "deepseek-v4-flash"
    assert normalize_model_provider(
        "通用兼容",
        "https://api.openai.com/v1",
    ) == "GPT"


def test_glm_coding_plan_endpoint_is_preserved():
    from lv_trans.desktop_client import canonical_provider_base_url

    coding = "https://open.bigmodel.cn/api/coding/paas/v4/chat/completions"
    assert canonical_provider_base_url("GLM", coding) == (
        "https://open.bigmodel.cn/api/coding/paas/v4"
    )
    assert canonical_provider_base_url(
        "GLM",
        "https://open.bigmodel.cn/api/paas/v4",
    ) == "https://open.bigmodel.cn/api/paas/v4"
    assert canonical_provider_base_url(
        "GLM",
        "https://user-controlled.invalid/v1",
    ) == "https://open.bigmodel.cn/api/paas/v4"


def test_internal_forwarding_endpoint_is_preserved():
    from lv_trans.desktop_client import canonical_provider_base_url

    internal = "http://192.168.20.3:7000/chat/completions"
    assert canonical_provider_base_url("GLM", internal) == "http://192.168.20.3:7000"
    assert canonical_provider_base_url("GPT", "http://localhost:7000/") == (
        "http://localhost:7000"
    )
    assert canonical_provider_base_url(
        "GLM", "https://user-controlled.invalid/v1"
    ) == "https://open.bigmodel.cn/api/paas/v4"


def test_nested_anthropic_env_config_selects_messages_protocol():
    from lv_trans.ai.client import AiConfig

    with TemporaryDirectory() as folder, patch.dict("os.environ", {}, clear=True):
        path = Path(folder) / "ai_config.json"
        path.write_text(
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_AUTH_TOKEN": "gateway-token",
                        "ANTHROPIC_BASE_URL": "http://192.168.20.3:7000",
                        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.2",
                        "ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-5.2",
                        "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-5.2",
                        "ANTHROPIC_MODEL": "glm-5.2",
                        "ANTHROPIC_REASONING_MODEL": "glm-5.2",
                    }
                }
            ),
            encoding="utf-8",
        )
        loaded = AiConfig.load(path)

    assert loaded.enabled is True
    assert loaded.provider_hint == "glm"
    assert loaded.api_protocol == "anthropic"
    assert loaded.base_url == "http://192.168.20.3:7000"
    assert loaded.model == "glm-5.2"
    assert loaded.api_key == "gateway-token"
    assert normalize_anthropic_endpoint(loaded.base_url) == (
        "http://192.168.20.3:7000/v1/messages"
    )

def test_model_settings_load_keeps_internal_forwarder_from_settings():
    from lv_trans.desktop_client import ModelSettings, protect_secret

    with TemporaryDirectory() as folder:
        settings_path = Path(folder) / "settings.json"
        settings_path.write_text(
            json.dumps(
                {
                    "provider": "GLM",
                    "base_url": "http://192.168.20.3:7000",
                    "model": "glm-5.2",
                    "api_key_encrypted": protect_secret("internal-key"),
                }
            ),
            encoding="utf-8",
        )
        with patch(
            "lv_trans.desktop_client.app_data_dir",
            return_value=Path(folder),
        ):
            loaded = ModelSettings.load()

    assert loaded.provider == "GLM"
    assert loaded.base_url == "http://192.168.20.3:7000"
    assert normalize_chat_endpoint(loaded.base_url) == (
        "http://192.168.20.3:7000/chat/completions"
    )
    assert loaded.api_key == "internal-key"

def test_model_settings_load_keeps_coding_endpoint_from_settings():
    from lv_trans.desktop_client import ModelSettings, protect_secret

    with TemporaryDirectory() as folder:
        settings_path = Path(folder) / "settings.json"
        settings_path.write_text(
            json.dumps(
                {
                    "provider": "GLM",
                    "base_url": "https://open.bigmodel.cn/api/coding/paas/v4/chat/completions",
                    "model": "glm-5.2",
                    "api_key_encrypted": protect_secret("coding-key"),
                }
            ),
            encoding="utf-8",
        )
        with patch(
            "lv_trans.desktop_client.app_data_dir",
            return_value=Path(folder),
        ):
            loaded = ModelSettings.load()

    assert loaded.base_url == "https://open.bigmodel.cn/api/coding/paas/v4"
    assert loaded.api_key == "coding-key"



def test_desktop_settings_ignore_stored_user_defined_service_address():
    with TemporaryDirectory() as folder:
        settings = ModelSettings(
            provider="DeepSeek",
            base_url="https://user-controlled.invalid/v1",
            model="deepseek-v4-pro",
        )
        with patch(
            "lv_trans.desktop_client.app_data_dir",
            return_value=Path(folder),
        ):
            path = settings.save_local()
            loaded = ModelSettings.load()

        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["base_url"] == "https://api.deepseek.com"
        assert loaded.provider == "DeepSeek"
        assert loaded.base_url == "https://api.deepseek.com"
        assert loaded.model == "deepseek-v4-pro"


def test_content_from_payload_handles_stream_and_message_shapes():
    assert content_from_payload(
        {"choices": [{"delta": {"content": "你好"}}]}
    ) == "你好"
    assert content_from_payload(
        {"choices": [{"message": {"content": "完成"}}]}
    ) == "完成"


def test_tool_call_payload_is_preserved_and_parsed():
    payload = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "convert_vi",
                                "arguments": '{"vi_path":"D:\\\\demo.vi","target":"c"}',
                            },
                        }
                    ],
                }
            }
        ]
    }
    message = assistant_message_from_payload(payload)
    calls = tool_calls_from_message(message)
    assert len(calls) == 1
    assert calls[0].id == "call-1"
    assert calls[0].name == "convert_vi"
    assert calls[0].arguments == {"vi_path": r"D:\demo.vi", "target": "c"}


def test_anthropic_complete_payload_preserves_text_and_tool_use():
    payload = {
        "content": [
            {"type": "text", "text": "先读取。"},
            {
                "type": "tool_use",
                "id": "toolu-1",
                "name": "inspect_vi",
                "input": {"vi_path": r"D:\demo.vi"},
            },
        ],
        "stop_reason": "tool_use",
    }

    message = assistant_message_from_payload(payload)
    calls = tool_calls_from_message(message)

    assert message["content"] == "先读取。"
    assert message["finish_reason"] == "tool_calls"
    assert calls[0].id == "toolu-1"
    assert calls[0].name == "inspect_vi"
    assert calls[0].arguments == {"vi_path": r"D:\demo.vi"}

def test_fallback_conversion_target_detects_python_c_and_inspection_only():
    assert fallback_conversion_target("转换为 Python") == "python"
    assert fallback_conversion_target("请生成 C 语言代码") == "c"
    assert fallback_conversion_target("转换为 Python 或 C") == "c"
    assert fallback_conversion_target("只读取并解释这个 VI") is None
    assert fallback_conversion_target("请转换这个 VI") is None
    assert fallback_conversion_target(
        r"解析 C:\Project\Parameter Convert.vi"
    ) is None
    assert fallback_conversion_target("解析这个 C 语言转换逻辑") is None


def test_desktop_settings_persist_only_dpapi_encrypted_api_key():
    with TemporaryDirectory() as folder:
        settings = ModelSettings(api_key="top-secret", model="glm-test")
        with patch(
            "lv_trans.desktop_client.app_data_dir",
            return_value=Path(folder),
        ):
            path = settings.save_local()
            loaded = ModelSettings.load()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "api_key" not in data
        assert "top-secret" not in path.read_text(encoding="utf-8")
        assert data["api_key_encrypted"]
        assert data["model"] == "glm-test"
        assert loaded.api_key == "top-secret"


class _FakeResponse:
    headers = {"Content-Type": "text/event-stream"}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def __iter__(self):
        yield b'data: {"choices":[{"delta":{"content":"GLM"}}]}\n'
        yield b'data: {"choices":[{"delta":{"content":" ready"}}]}\n'
        yield b"data: [DONE]\n"


def test_compatible_client_streams_provider_text():
    settings = ModelSettings(
        base_url="https://provider.example/v1",
        model="glm-test",
        api_key="session-only",
    )
    client = CompatibleChatClient(settings)
    with patch(
        "lv_trans.desktop_client.urllib.request.urlopen",
        return_value=_FakeResponse(),
    ):
        chunks = list(
            client.stream(
                [{"role": "user", "content": "ping"}],
                threading.Event(),
            )
        )
    assert "".join(chunks) == "GLM ready"


def test_anthropic_gateway_stream_uses_messages_endpoint_and_headers():
    response = _LinesResponse(
        [
            ("data: " + json.dumps({"type": "message_start", "message": {}}) + "\n").encode(),
            (
                "data: "
                + json.dumps(
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {"type": "text", "text": ""},
                    }
                )
                + "\n"
            ).encode(),
            (
                "data: "
                + json.dumps(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": "GLM ready"},
                    }
                )
                + "\n"
            ).encode(),
            (
                "data: "
                + json.dumps(
                    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}
                )
                + "\n"
            ).encode(),
            b'data: {"type":"message_stop"}\n',
        ]
    )
    settings = ModelSettings(
        base_url="http://192.168.20.3:7000",
        model="glm-5.2",
        api_key="gateway-token",
        api_protocol="anthropic",
    )
    client = CompatibleChatClient(settings)
    captured = {}

    def urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["headers"] = {
            key.lower(): value for key, value in request.header_items()
        }
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        return response

    with patch(
        "lv_trans.desktop_client.urllib.request.urlopen",
        side_effect=urlopen,
    ):
        chunks = list(
            client.stream(
                [{"role": "user", "content": "ping"}],
                threading.Event(),
            )
        )

    assert "".join(chunks) == "GLM ready"
    assert captured["url"] == "http://192.168.20.3:7000/v1/messages"
    assert captured["headers"]["authorization"] == "Bearer gateway-token"
    assert captured["headers"]["anthropic-version"] == "2023-06-01"
    assert captured["payload"]["model"] == "glm-5"
    assert captured["payload"]["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "ping"}]}
    ]
    assert "system" in captured["payload"]
    assert "thinking" not in captured["payload"]


def test_anthropic_payload_converts_parallel_tool_results():
    client = CompatibleChatClient(
        ModelSettings(api_key="gateway-token", api_protocol="anthropic")
    )
    assistant = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "toolu-1",
                "type": "function",
                "function": {
                    "name": "inspect_vi",
                    "arguments": '{"vi_path":"D:\\\\a.vi"}',
                },
            },
            {
                "id": "toolu-2",
                "type": "function",
                "function": {
                    "name": "inspect_vi",
                    "arguments": '{"vi_path":"D:\\\\b.vi"}',
                },
            },
        ],
    }
    payload = client._chat_payload(
        [
            assistant,
            {"role": "tool", "tool_call_id": "toolu-1", "content": "A"},
            {"role": "tool", "tool_call_id": "toolu-2", "content": "B"},
        ],
        stream=True,
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "inspect_vi",
                    "description": "Inspect a VI",
                    "parameters": {
                        "type": "object",
                        "properties": {"vi_path": {"type": "string"}},
                    },
                },
            }
        ],
    )

    assert payload["tool_choice"] == {"type": "auto"}
    assert payload["tools"][0]["input_schema"]["properties"]["vi_path"] == {
        "type": "string"
    }
    assert [block["type"] for block in payload["messages"][0]["content"]] == [
        "tool_use",
        "tool_use",
    ]
    assert [block["type"] for block in payload["messages"][1]["content"]] == [
        "tool_result",
        "tool_result",
    ]


def test_chat_payload_normalizes_deepseek_display_name_to_wire_id():
    # deepseek-v4-flash 是显示名，DeepSeek 官方 API 只认 wire_id deepseek-chat。
    settings = ModelSettings(
        base_url="https://api.deepseek.com",
        provider="DeepSeek",
        model="deepseek-v4-flash",
        api_key="session-only",
    )
    client = CompatibleChatClient(settings)
    payload = client._chat_payload(
        [{"role": "user", "content": "ping"}],
        stream=False,
    )
    assert payload["model"] == "deepseek-chat"


def test_chat_payload_omits_thinking_for_gpt_model():
    # thinking 是 GLM 专属参数；GPT 模型（即便 provider 字段滞后成 GLM）
    # 不应携带 thinking 键，否则 OpenAI 严格模式会以 unknown parameter 拒绝。
    settings = ModelSettings(
        base_url="http://192.168.20.3:7000/v1",
        provider="GLM",  # 故意滞后：模拟切模型时 UI 只改 model 没联动 provider
        model="gpt-5.6-sol",
        api_key="session-only",
        thinking_enabled=True,
    )
    client = CompatibleChatClient(settings)
    payload = client._chat_payload(
        [{"role": "user", "content": "ping"}],
        stream=False,
    )
    assert "thinking" not in payload


def test_anthropic_stream_assembles_incremental_tool_input():
    events = [
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {
                "type": "tool_use",
                "id": "toolu-1",
                "name": "inspect_vi",
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {
                "type": "input_json_delta",
                "partial_json": '{"vi_path":"D:\\\\demo.vi"}',
            },
        },
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
        {"type": "message_stop"},
    ]
    response = _LinesResponse(
        [("data: " + json.dumps(event) + "\n").encode() for event in events]
    )
    client = CompatibleChatClient(
        ModelSettings(api_key="gateway-token", api_protocol="anthropic")
    )

    with patch(
        "lv_trans.desktop_client.urllib.request.urlopen",
        return_value=response,
    ):
        chunks, assistant = _drain_generator(
            client._stream_turn(
                [{"role": "user", "content": "inspect"}],
                threading.Event(),
            )
        )

    calls = tool_calls_from_message(assistant)
    assert chunks == []
    assert assistant["finish_reason"] == "tool_calls"
    assert calls[0].id == "toolu-1"
    assert calls[0].name == "inspect_vi"
    assert calls[0].arguments == {"vi_path": r"D:\demo.vi"}

def test_compatible_client_cancel_closes_active_stream_response():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))

    class Response:
        closed = False

        def close(self):
            self.closed = True

    response = Response()
    client._active_response = response
    client.cancel()

    assert response.closed is True


def test_model_stop_does_not_wait_for_urlopen_before_sse_response():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    stop_event = threading.Event()
    release = threading.Event()

    class Response:
        def close(self):
            pass

    def slow_open(*_args, **_kwargs):
        release.wait(2)
        return Response()

    timer = threading.Timer(0.1, stop_event.set)
    timer.start()
    started = time.monotonic()
    try:
        with patch(
            "lv_trans.desktop_client.urllib.request.urlopen",
            side_effect=slow_open,
        ), pytest.raises(RuntimeError, match="模型请求已停止"):
            client._open_response(
                client._request(
                    {"model": "demo", "messages": []},
                    "text/event-stream",
                ),
                stop_event,
            )
    finally:
        release.set()
        timer.cancel()

    assert time.monotonic() - started < 1


class _LinesResponse:
    headers = {"Content-Type": "text/event-stream"}

    def __init__(self, lines):
        self.lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def __iter__(self):
        return iter(self.lines)


def _drain_generator(generator):
    chunks = []
    while True:
        try:
            chunks.append(next(generator))
        except StopIteration as exc:
            return chunks, exc.value


def test_stream_turn_assembles_reasoning_and_incremental_tool_arguments():
    first_chunk = {
        "choices": [
            {
                "delta": {
                    "reasoning_content": "think-",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "convert_vi",
                                "arguments": '{"vi_',
                            },
                        }
                    ],
                }
            }
        ]
    }
    second_chunk = {
        "choices": [
            {
                "delta": {
                    "reasoning_content": "more",
                    "tool_calls": [
                        {
                            "index": 0,
                            "function": {
                                "arguments": 'path":"D:\\\\demo.vi"}',
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    response = _LinesResponse(
        [
            ("data: " + json.dumps(first_chunk) + "\n").encode("utf-8"),
            ("data: " + json.dumps(second_chunk) + "\n").encode("utf-8"),
            b"data: [DONE]\n",
        ]
    )
    settings = ModelSettings(
        api_key="session-only",
        model="glm-5.2",
        max_output_tokens=1234,
    )
    client = CompatibleChatClient(settings)
    reasoning = []
    captured_payload = {}

    def urlopen(request, timeout=None):
        captured_payload.update(json.loads(request.data.decode("utf-8")))
        return response

    with patch(
        "lv_trans.desktop_client.urllib.request.urlopen",
        side_effect=urlopen,
    ):
        chunks, assistant = _drain_generator(
            client._stream_turn(
                [{"role": "user", "content": "convert"}],
                threading.Event(),
                tools=_FakeToolRegistry().schemas(),
                on_reasoning=reasoning.append,
            )
        )

    assert chunks == []
    assert "".join(reasoning) == "think-more"
    calls = tool_calls_from_message(assistant)
    assert calls[0].arguments == {"vi_path": r"D:\demo.vi"}
    assert assistant["reasoning_content"] == "think-more"
    assert captured_payload["stream"] is True
    assert captured_payload["tool_stream"] is True
    assert captured_payload["thinking"] == {"type": "enabled"}
    assert captured_payload["max_tokens"] == 1234


def test_compact_messages_bounds_old_history_and_large_tool_content():
    messages = [
        {"role": "system", "content": "rules"},
        *[
            {"role": "user", "content": "old-{}-".format(index) + "x" * 5000}
            for index in range(8)
        ],
        {"role": "tool", "content": "result-" + "y" * 20000},
        {"role": "user", "content": "latest request"},
    ]
    compacted = compact_messages(messages, 8000)
    serialized = json.dumps(compacted, ensure_ascii=False)
    assert len(serialized) < 10000
    assert "rules" in serialized
    assert "latest request" in serialized
    assert "对话记忆摘要" in serialized


def test_compact_messages_memory_keeps_old_constraints_and_local_paths():
    messages = [
        {"role": "system", "content": "rules"},
        {
            "role": "user",
            "content": (
                "必须保留 LabVIEW 错误线语义，目标 VI 是 "
                r"D:\Project\Critical Transform.vi"
                "\n```python\n"
                + "x = 1\n" * 5000
                + "```"
            ),
        },
        {"role": "assistant", "content": "已完成第一阶段。" + "a" * 12000},
        {"role": "user", "content": "继续下一步，只输出结论。"},
    ]

    compacted = compact_messages(messages, 6000)
    serialized = json.dumps(compacted, ensure_ascii=False)

    assert len(serialized) < 6500
    assert "错误线语义" in serialized
    assert r"D:\\Project\\Critical Transform.vi" in serialized
    assert "继续下一步" in serialized
    assert "x = 1\n" * 100 not in serialized


def test_compact_messages_returns_fitting_conversation_verbatim():
    # 批处理分析轮的形状：单条 user 提示词内联 ~29k 伪代码（真实案例两个
    # DCDC 映射 VI 各 29014/28951 字符），整轮序列化后仍在 48000 预算内。
    # 回归：旧实现不查总预算就按 budget//2 逐条砍半，尾部约 40% 伪代码被删
    # 并插入省略标记，模型只能如实拒答“伪代码已被移出上下文”。
    pseudo = "HEAD_MARKER 框图开始\n" + "伪代码行；\n" * 4800 + "TAIL_MARKER 框图结束"
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "system", "content": "宿主工具指令"},
        {
            "role": "user",
            "content": "任务元数据：略\n当前 VI 完整伪代码：\n" + pseudo,
        },
    ]

    compacted = compact_messages(messages, 48000)

    total = sum(
        len(json.dumps(message, ensure_ascii=False, default=str))
        for message in compacted
    )
    assert total <= 48000
    user = next(m for m in compacted if m.get("role") == "user")
    content = str(user["content"])
    assert len(content) == len(str(messages[2]["content"]))
    assert "HEAD_MARKER" in content
    assert "TAIL_MARKER" in content
    assert "中间内容已按上下文预算省略" not in content


def test_stream_turn_stops_and_marks_overlong_output():
    long_chunk = {
        "choices": [
            {
                "delta": {"content": "x" * 800},
                "finish_reason": None,
            }
        ]
    }
    response = _LinesResponse(
        [
            ("data: " + json.dumps(long_chunk) + "\n").encode("utf-8"),
            b"data: [DONE]\n",
        ]
    )
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    with patch(
        "lv_trans.desktop_client.urllib.request.urlopen",
        return_value=response,
    ):
        chunks, assistant = _drain_generator(
            client._stream_turn(
                [{"role": "user", "content": "long"}],
                threading.Event(),
                output_char_limit=500,
            )
        )

    text = "".join(chunks)
    assert text.startswith("x" * 500)
    assert "输出已达到桌面端长度上限" in text
    assert assistant["truncated"] is True


class _FakeToolRegistry:
    def __init__(self):
        self.executed = []
        self.authorized = False

    def authorize_from_messages(self, _messages):
        self.authorized = True

    def schemas(self):
        return [{"type": "function", "function": {"name": "convert_vi"}}]

    def execute(self, name, arguments):
        self.executed.append((name, arguments))
        return {"tool": name, "ok": True, "source_file": "generated.py"}


def _fake_stream_turn(responses, captured=None):
    iterator = iter(responses)

    def stream_turn(messages, _stop_event, **kwargs):
        if captured is not None:
            captured.extend(messages)
        assistant = next(iterator)

        def generate():
            content = str(assistant.get("content", ""))
            if content and kwargs.get("emit_content", True):
                yield content
            return assistant

        return generate()

    return stream_turn


def test_agent_stream_executes_native_tool_call_and_returns_final_text():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    assistants = [
        {
            "role": "assistant",
            "content": "",
            "reasoning_content": "需要调用转换工具",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "convert_vi",
                        "arguments": '{"vi_path":"D:\\\\demo.vi"}',
                    },
                }
            ],
        },
        {"role": "assistant", "content": "转换完成"},
    ]
    events = []
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        chunks = list(
            client.agent_stream(
                [{"role": "user", "content": "继续"}],
                threading.Event(),
                registry,
                on_tool=lambda phase, name, value: events.append((phase, name, value)),
            )
        )

    assert "".join(chunks) == "转换完成"
    assert registry.authorized
    assert registry.executed == [("convert_vi", {"vi_path": r"D:\demo.vi"})]
    assert [item[:2] for item in events] == [
        ("start", "convert_vi"),
        ("done", "convert_vi"),
    ]


def test_agent_stream_silently_executes_plaintext_section_calls():
    class PagingRegistry(_FakeToolRegistry):
        def schemas(self):
            return [
                {"type": "function", "function": {"name": "inspect_vi"}},
                {"type": "function", "function": {"name": "read_vi_section"}},
            ]

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            if name == "inspect_vi":
                return {
                    "tool": name,
                    "ok": True,
                    "vi_path": arguments["vi_path"],
                    "pseudo_code": "x" * 52000,
                }
            return {
                "tool": name,
                "ok": True,
                "vi_path": arguments["vi_path"],
                "section_text": "真实逻辑片段",
            }

    vi_path = r"C:\Project\Long Logic.vi"
    internal = (
        "我需要读取关键区间。\n\n"
        "read_vi_section\n"
        "vi_path: {}\n"
        "offset: 41017\n"
        "length: 4000\n\n"
        "read_vi_section\n"
        "vi_path: {}\n"
        "offset: 45017\n"
        "length: 3600"
    ).format(vi_path, vi_path)
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = PagingRegistry()
    assistants = [
        {"role": "assistant", "content": internal},
        {"role": "assistant", "content": "这是完整解析结论"},
    ]

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "完整解析 `{}`".format(vi_path)}],
                threading.Event(),
                registry,
            )
        )

    assert text == "这是完整解析结论"
    assert "read_vi_section" not in text
    assert "offset" not in text
    assert registry.executed == [
        ("inspect_vi", {"vi_path": vi_path}),
        (
            "read_vi_section",
            {"vi_path": vi_path, "offset": 41017, "max_chars": 4000},
        ),
        (
            "read_vi_section",
            {"vi_path": vi_path, "offset": 45017, "max_chars": 3600},
        ),
    ]


def test_agent_stream_forces_summary_after_tool_round_budget():
    class BudgetRegistry(_FakeToolRegistry):
        def schemas(self):
            return [
                {"type": "function", "function": {"name": "inspect_vi"}},
                {"type": "function", "function": {"name": "read_vi_section"}},
            ]

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            return {
                "tool": name,
                "ok": True,
                "vi_path": arguments["vi_path"],
                "section_text": "缓存中的逻辑片段" if name == "read_vi_section" else "",
            }

    vi_path = r"C:\Project\Recursive Main.vi"
    assistants = []
    for index in range(6):
        assistants.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "page-{}".format(index),
                        "type": "function",
                        "function": {
                            "name": "read_vi_section",
                            "arguments": json.dumps(
                                {
                                    "vi_path": vi_path,
                                    "offset": 41017,
                                    "max_chars": 4000,
                                }
                            ),
                        },
                    }
                ],
            }
        )
    assistants.append({"role": "assistant", "content": "预算后完整总结"})
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = BudgetRegistry()

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [
                    {
                        "role": "user",
                        "content": "解析 `{}` 及子 VI".format(vi_path),
                    }
                ],
                threading.Event(),
                registry,
            )
        )

    assert text == "预算后完整总结"
    assert registry.executed == [
        ("inspect_vi", {"vi_path": vi_path}),
        (
            "read_vi_section",
            {"vi_path": vi_path, "offset": 41017, "max_chars": 4000},
        ),
    ]

def test_agent_stream_continues_once_after_provider_length_finish():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    assistants = [
        {
            "role": "assistant",
            "content": "第一部分",
            "finish_reason": "length",
        },
        {
            "role": "assistant",
            "content": "补充结论",
            "finish_reason": "stop",
        },
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "给出结论"}],
                threading.Event(),
                registry,
            )
        )

    assert "第一部分" in text
    assert "补充结论" in text
    assert "达到输出长度限制" not in text


def test_agent_stream_continues_multiple_rounds_until_model_finishes():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    assistants = [
        {"role": "assistant", "content": "第一段", "finish_reason": "length"},
        {"role": "assistant", "content": "第二段", "finish_reason": "length"},
        {"role": "assistant", "content": "收尾", "finish_reason": "stop"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "输出完整逻辑"}],
                threading.Event(),
                registry,
            )
        )

    assert "第一段" in text
    assert "第二段" in text
    assert "收尾" in text
    assert "长度上限" not in text


def test_agent_stream_length_notice_lists_artifact_paths():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    record_file = r"D:\out\extract\000_demo.vi.json"
    memory = (
        "LV Agent 本地工具记忆：\n"
        + json.dumps({"record_file": record_file}, ensure_ascii=False)
    )
    assistants = [
        {"role": "assistant", "content": "长回答", "finish_reason": "length"},
        {"role": "assistant", "content": "续写一", "finish_reason": "length"},
        {"role": "assistant", "content": "续写二", "finish_reason": "length"},
        {"role": "assistant", "content": "续写三", "finish_reason": "length"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [
                    {
                        "role": "system",
                        "content": memory,
                        "kind": "tool_memory",
                        "hidden": True,
                    },
                    {"role": "user", "content": "输出完整逻辑"},
                ],
                threading.Event(),
                registry,
            )
        )

    assert "自动续写后仍未完成" in text
    assert record_file in text


def test_collect_artifact_paths_unescapes_json_windows_paths():
    content = json.dumps(
        {"record_file": r"D:\out\extract\000.vi.json", "report_file": ""}
    )

    assert _collect_artifact_paths(
        [{"role": "tool", "content": content}]
    ) == [r"D:\out\extract\000.vi.json"]


def test_stream_batch_reports_length_notice_lists_record_file(tmp_path):
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    record_file = str(tmp_path / "extract" / "000_demo.vi.json")
    report_file = str(tmp_path / "batch_inspect_report.json")
    report = {
        "tool": "inspect_vi_batch",
        "ok": True,
        "succeeded": 1,
        "degraded_files": 0,
        "failed": 0,
        "results": [
            {
                "vi_path": r"C:\demo.vi",
                "ok": True,
                "degraded": False,
                "pseudo_chars": 100,
                "record_file": record_file,
            }
        ],
        "report_file": report_file,
    }
    assistants = [
        {"role": "assistant", "content": "VI 说明前半段", "finish_reason": "length"},
        {"role": "assistant", "content": "续写一", "finish_reason": "length"},
        {"role": "assistant", "content": "续写二", "finish_reason": "length"},
        {"role": "assistant", "content": "续写三", "finish_reason": "length"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client._stream_batch_reports(
                [report],
                "解析这个 VI",
                threading.Event(),
                None,
            )
        )

    assert "VI 1/1" in text
    assert "VI 说明前半段" in text
    assert "续写三" in text
    assert "长度上限被截断" in text
    assert record_file in text
    assert report_file in text
    assert "已压缩" not in text


def test_stream_batch_reports_continues_vi_explanation_until_complete(tmp_path):
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    report = {
        "tool": "inspect_vi_batch",
        "ok": True,
        "succeeded": 1,
        "degraded_files": 0,
        "failed": 0,
        "results": [
            {
                "vi_path": r"C:\demo.vi",
                "ok": True,
                "degraded": False,
                "pseudo_chars": 100,
                "record_file": str(tmp_path / "extract" / "000_demo.vi.json"),
            }
        ],
        "report_file": str(tmp_path / "batch_inspect_report.json"),
    }
    assistants = [
        {"role": "assistant", "content": "执行流程前半段。", "finish_reason": "length"},
        {"role": "assistant", "content": "执行流程后半段，说明完毕。", "finish_reason": "stop"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ) as fake_turn:
        text = "".join(
            client._stream_batch_reports(
                [report],
                "解析这个 VI，整理代码逻辑",
                threading.Event(),
                None,
            )
        )

    assert "执行流程前半段" in text
    assert "执行流程后半段" in text
    assert "长度上限被截断" not in text
    assert "已压缩" not in text
    # 续写轮必须收到上一轮的半截回答与续写指令
    second_messages = fake_turn.call_args_list[1][0][0]
    assert second_messages[-1]["role"] == "user"
    assert "剩余代码逻辑" in second_messages[-1]["content"]


def test_stream_batch_reports_inlines_full_pseudo_from_record_file(tmp_path):
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    record_file = tmp_path / "extract" / "00001_demo.vi.json"
    record_file.parent.mkdir(parents=True)
    pseudo = "HEAD_MARKER 框图开始\n" + "伪代码行；\n" * 9000 + "TAIL_MARKER 框图结束"
    record_file.write_text(
        json.dumps(
            {"vi_path": r"C:\demo.vi", "ok": True, "pseudo_code": pseudo},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    report = {
        "tool": "inspect_vi_batch",
        "ok": True,
        "succeeded": 1,
        "degraded_files": 0,
        "failed": 0,
        "results": [
            {
                "vi_path": r"C:\demo.vi",
                "ok": True,
                "degraded": False,
                "pseudo_chars": len(pseudo),
                "pseudo_preview": "HEAD_MARKER 框图开始\n…（预览）",
                "record_file": str(record_file),
            }
        ],
        "report_file": str(tmp_path / "batch_inspect_report.json"),
    }
    captured: List[Dict[str, object]] = []
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "完整逻辑说明。", "finish_reason": "stop"}],
            captured,
        ),
    ):
        text = "".join(
            client._stream_batch_reports(
                [report],
                "解析这个 VI，整理代码逻辑",
                threading.Event(),
                None,
            )
        )

    assert "完整逻辑说明" in text
    assert len(captured) >= 2
    prompt = str(captured[1]["content"])
    # record_file 全文内联：两端都要在（中段超预算时由 _trim_middle 保头保尾）
    assert "HEAD_MARKER" in prompt
    assert "TAIL_MARKER" in prompt
    assert "当前 VI 完整伪代码" in prompt
    # 没有工具可调：必须一次讲完，禁止“继续读取”式收尾
    assert "本轮没有任何工具" in prompt
    assert "继续读取" in prompt
    # 预览让位给全文，同一内容不重复占预算
    assert "（完整伪代码已附于提示词末尾）" in prompt
    assert prompt.count("HEAD_MARKER") == 1
    # 共享总结规则附于指令部分且位于伪代码全文之前，模型先按语义阶段组织，
    # 再读取编号密集的原文，避免退回逐节点翻译。
    from lv_trans.desktop_client import _VI_FINAL_SUMMARY_RULES

    assert prompt.count(_VI_FINAL_SUMMARY_RULES) == 1
    assert prompt.index(_VI_FINAL_SUMMARY_RULES) < prompt.index("当前 VI 完整伪代码")
    assert "语义阶段" in prompt
    assert "不得把每条伪代码或每个节点翻译成独立步骤" in prompt
    assert "按顺序的执行流程" not in prompt


def test_stream_batch_reports_prompt_survives_compaction(tmp_path):
    # 回归“提示词构建 → _chat_payload 前置 system → compact_messages”整条链：
    # 旧实现按 budget//2 逐条砍半，~29k 伪代码在预算内也会被截去尾部，
    # 模型随即以“伪代码已被移出上下文”拒答。构建层（动态预留）与压缩层
    # （预算内原样放行）需同时成立，HEAD/TAIL 才都能到达模型。
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    record_file = tmp_path / "extract" / "00001_demo.vi.json"
    record_file.parent.mkdir(parents=True)
    pseudo = "HEAD_MARKER 框图开始\n" + "伪代码行；\n" * 4800 + "TAIL_MARKER 框图结束"
    record_file.write_text(
        json.dumps(
            {"vi_path": r"C:\demo.vi", "ok": True, "pseudo_code": pseudo},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    report = {
        "tool": "inspect_vi_batch",
        "ok": True,
        "succeeded": 1,
        "degraded_files": 0,
        "failed": 0,
        "results": [
            {
                "vi_path": r"C:\demo.vi",
                "ok": True,
                "degraded": False,
                "pseudo_chars": len(pseudo),
                "pseudo_preview": "HEAD_MARKER 框图开始\n…（预览）",
                "record_file": str(record_file),
            }
        ],
        "report_file": str(tmp_path / "batch_inspect_report.json"),
    }
    captured: List[Dict[str, object]] = []
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "完整逻辑说明。", "finish_reason": "stop"}],
            captured,
        ),
    ):
        text = "".join(
            client._stream_batch_reports(
                [report],
                "解析这几个vi，整理代码逻辑",
                threading.Event(),
                None,
            )
        )

    assert "完整逻辑说明" in text
    prepared = compact_messages(
        [{"role": "system", "content": client.settings.system_prompt}, *captured],
        client.settings.max_input_chars,
    )
    prompt = str(
        next(m for m in reversed(prepared) if m.get("role") == "user")["content"]
    )
    assert "当前 VI 完整伪代码" in prompt
    assert "HEAD_MARKER" in prompt
    assert "TAIL_MARKER" in prompt
    assert "中间内容已按上下文预算省略" not in prompt


def test_continuation_bridge_message_bounds_partial_and_drops_reasoning():
    partial = {
        "role": "assistant",
        "content": "分" * 5000 + "TAIL_ANCHOR_END",
        "reasoning_content": "思考" * 4000,
        "finish_reason": "length",
        "truncated": False,
    }

    bridge = _continuation_bridge_message(partial)

    assert bridge["content"].endswith("TAIL_ANCHOR_END")
    assert "衔接提示" in bridge["content"]
    assert len(str(bridge["content"])) <= _CONTINUATION_TAIL_CHARS + 200
    assert "reasoning_content" not in bridge
    assert "finish_reason" not in bridge
    assert "truncated" not in bridge
    # 原消息不被就地改动
    assert len(partial["content"]) == 5000 + len("TAIL_ANCHOR_END")
    assert "reasoning_content" in partial

    # 短输出原样透传，不给衔接提示加噪音
    short = {"role": "assistant", "content": "执行流程前半段。", "finish_reason": "length"}
    assert _continuation_bridge_message(short) == {
        "role": "assistant",
        "content": "执行流程前半段。",
    }


def test_stream_batch_reports_continuation_never_compacts_away_pseudo(tmp_path):
    # 回归线上“VI 1/2 无法从中断处续写”：续写轮曾把整段半截输出全文回传，
    # 多轮累计把整轮推过 max_input_chars，compact_messages 把携带伪代码的
    # 提示词整组换成记忆摘要，模型只能以“伪代码已被移出上下文”拒答。
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    record_file = tmp_path / "extract" / "00001_demo.vi.json"
    record_file.parent.mkdir(parents=True)
    pseudo = "HEAD_MARKER 框图开始\n" + "伪代码行；" * 7000 + "TAIL_MARKER 框图结束"
    record_file.write_text(
        json.dumps(
            {"vi_path": r"C:\demo.vi", "ok": True, "pseudo_code": pseudo},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    report = {
        "tool": "inspect_vi_batch",
        "ok": True,
        "succeeded": 1,
        "degraded_files": 0,
        "failed": 0,
        "results": [
            {
                "vi_path": r"C:\demo.vi",
                "ok": True,
                "degraded": False,
                "pseudo_chars": len(pseudo),
                "pseudo_preview": "HEAD_MARKER 框图开始\n…（预览）",
                "record_file": str(record_file),
            }
        ],
        "report_file": str(tmp_path / "batch_inspect_report.json"),
    }
    long_partial = {
        "role": "assistant",
        "content": "很长的逐段逻辑分析。" * 300 + "停在这里",
        "reasoning_content": "推导" * 3000,
        "finish_reason": "length",
    }
    assistants = [
        dict(long_partial),
        dict(long_partial),
        dict(long_partial),
        {"role": "assistant", "content": "逻辑说明收尾。", "finish_reason": "stop"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ) as fake_turn:
        text = "".join(
            client._stream_batch_reports(
                [report],
                "解析这个 VI，整理代码逻辑",
                threading.Event(),
                None,
            )
        )

    assert "逻辑说明收尾" in text
    assert len(fake_turn.call_args_list) == 4
    final_messages = list(fake_turn.call_args_list[3][0][0])
    # 伪代码提示词整轮保留：续写三轮后 HEAD/TAIL 仍原样在场
    prompt = str(next(m for m in final_messages if m.get("role") == "user")["content"])
    assert "HEAD_MARKER" in prompt
    assert "TAIL_MARKER" in prompt
    # 回传的半截输出全部压成有界衔接消息，思维链不再占用输入预算
    bridged = [
        m
        for m in final_messages
        if m.get("role") == "assistant"
    ]
    assert len(bridged) == 3
    for message in bridged:
        content = str(message["content"])
        assert content.endswith("停在这里")
        assert len(content) <= _CONTINUATION_TAIL_CHARS + 200
        assert "reasoning_content" not in message
    # 整轮仍落在输入预算内：compact_messages 走“预算内原样放行”路径，
    # 不产生记忆摘要，也不中段截断伪代码提示词。
    prepared = compact_messages(
        [{"role": "system", "content": client.settings.system_prompt}, *final_messages],
        client.settings.max_input_chars,
    )
    serialized = sum(len(json.dumps(m, ensure_ascii=False)) for m in prepared)
    assert serialized <= client.settings.max_input_chars
    assert not any(
        str(m.get("content", "")).startswith("对话记忆摘要")
        for m in prepared
    )
    kept_prompt = str(
        next(m for m in prepared if m.get("role") == "user")["content"]
    )
    assert "HEAD_MARKER" in kept_prompt
    assert "TAIL_MARKER" in kept_prompt


def test_agent_stream_continuation_bridges_long_partial():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    assistants = [
        {
            "role": "assistant",
            "content": "逻辑" * 3000 + "停在这里",
            "reasoning_content": "推导" * 2000,
            "finish_reason": "length",
        },
        {"role": "assistant", "content": "续写收尾", "finish_reason": "stop"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ) as fake_turn:
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "输出完整逻辑"}],
                threading.Event(),
                registry,
            )
        )

    assert "停在这里" in text
    assert "续写收尾" in text
    second_messages = list(fake_turn.call_args_list[1][0][0])
    bridged = [m for m in second_messages if m.get("role") == "assistant"][-1]
    assert str(bridged["content"]).endswith("停在这里")
    assert len(str(bridged["content"])) <= _CONTINUATION_TAIL_CHARS + 200
    assert "reasoning_content" not in bridged


def test_output_budgets_no_longer_compress_vi_explanations():
    import inspect

    src = inspect.getsource(CompatibleChatClient._stream_batch_reports)
    assert "500 个中文字符" not in src
    assert "min(1000," not in src
    assert "min(5000," not in src

    cont_src = inspect.getsource(CompatibleChatClient._continue_after_length)
    assert "2000 个中文字符" not in cont_src
    assert "不要展开完整源码" not in cont_src


def test_agent_stream_reports_auto_closed_labview_dialog_only_at_end():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))

    class DialogRegistry(_FakeToolRegistry):
        @staticmethod
        def dialog_checkpoint():
            return 2

        @staticmethod
        def dialog_notices_since(index):
            assert index == 2
            return ["class=#32770 title=Authentication"]

    registry = DialogRegistry()
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "任务结果"}],
        ),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "继续"}],
                threading.Event(),
                registry,
            )
        )

    assert text.index("任务结果") < text.index("已自动关闭")
    assert "Authentication" in text


def test_agent_stream_auto_inspects_explicit_vi_path_before_model_turn():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    captured = []

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "已读取真实 VI"}],
            captured,
        ),
    ):
        chunks = list(
            client.agent_stream(
                [{"role": "user", "content": r"解析 `D:\LabVIEW Examples\Demo.vi`"}],
                threading.Event(),
                registry,
            )
        )

    assert "".join(chunks) == "已读取真实 VI"
    assert registry.executed == [
        ("inspect_vi", {"vi_path": r"D:\LabVIEW Examples\Demo.vi"})
    ]
    user_message = next(item for item in captured if item.get("role") == "user")
    assert "工具结果" in str(user_message["content"])
    assert '"tool": "inspect_vi"' in str(user_message["content"])


def test_agent_stream_uses_intent_filtered_tool_schemas():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))

    class IntentRegistry(_FakeToolRegistry):
        def available_schemas(self):
            return [
                {
                    "type": "function",
                    "function": {"name": "inspect_vi"},
                }
            ]

    registry = IntentRegistry()
    captured_tools = []

    def stream_turn(_messages, _stop_event, **kwargs):
        captured_tools.extend(kwargs["tools"])

        def generate():
            yield "只解析"
            return {"role": "assistant", "content": "只解析"}

        return generate()

    with patch.object(client, "_stream_turn", side_effect=stream_turn):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "解析这个 VI"}],
                threading.Event(),
                registry,
            )
        )

    assert text == "只解析"
    assert [
        item["function"]["name"] for item in captured_tools
    ] == ["inspect_vi"]


def test_agent_stream_directly_converts_single_vi_without_duplicate_inspection():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    with patch.object(
        client,
        "_stream_turn",
        side_effect=RuntimeError("模型服务返回 HTTP 400：tools unsupported"),
    ), patch.object(client, "stream", return_value=iter(["兼容回答"])):
        chunks = list(
            client.agent_stream(
                [
                    {
                        "role": "user",
                        "content": r"把 `D:\LabVIEW Examples\Demo.vi` 转换为 C",
                    }
                ],
                threading.Event(),
                registry,
            )
        )

    assert "".join(chunks) == "兼容回答"
    assert registry.executed == [
        (
            "convert_vi",
            {"vi_path": r"D:\LabVIEW Examples\Demo.vi", "target": "c"},
        ),
    ]


def test_agent_stream_reuses_persisted_inspection_for_basename_followup():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    vi_path = r"D:\LabVIEW Examples\Demo.vi"
    memory = persisted_tool_memory(
        "inspect_vi",
        {
            "tool": "inspect_vi",
            "vi_path": vi_path,
            "ok": True,
            "degraded": False,
            "pseudo_code": "result = input_value + 1",
        },
    )
    captured_tools = []
    captured_messages = []

    def stream_turn(messages, _stop_event, **kwargs):
        captured_messages.extend(messages)
        captured_tools.extend(kwargs["tools"])

        def generate():
            yield "复用已有解析"
            return {"role": "assistant", "content": "复用已有解析"}

        return generate()

    with patch.object(client, "_stream_turn", side_effect=stream_turn):
        text = "".join(
            client.agent_stream(
                [
                    {"role": "user", "content": "解析 `{}`".format(vi_path)},
                    memory,
                    {"role": "assistant", "content": "已解析"},
                    {"role": "user", "content": "继续解释 Demo.vi"},
                ],
                threading.Event(),
                registry,
            )
        )

    assert text == "复用已有解析"
    assert registry.executed == []
    assert captured_tools == []
    assert any(
        "本地工具记忆" in str(message.get("content", ""))
        for message in captured_messages
    )
    latest = next(
        message
        for message in reversed(captured_messages)
        if message.get("role") == "user"
    )
    assert "无需再次调用 inspect_vi" in str(latest["content"])


def test_persisted_tool_memory_upserts_same_vi_and_stays_bounded():
    messages = []
    first = persisted_tool_memory(
        "inspect_vi",
        {
            "vi_path": r"D:\Project\Demo.vi",
            "ok": True,
            "pseudo_code": "a" * 30000,
        },
        max_chars=2400,
    )
    second = persisted_tool_memory(
        "inspect_vi",
        {
            "vi_path": r"D:\Project\Demo.vi",
            "ok": True,
            "degraded": True,
            "pseudo_code": "updated",
        },
        max_chars=2400,
    )

    upsert_persisted_tool_memory(messages, first)
    upsert_persisted_tool_memory(messages, second)

    assert len(messages) == 1
    assert messages[0]["degraded"] is True
    assert len(str(messages[0]["content"])) <= 2400


def test_tool_memory_keeps_subvi_relations_for_followup_approval():
    child = r"C:\StarSim FPGA\Source\6020Trans\subVIs\ZynqIP_Trans_save_I32_array.vi"
    memory = persisted_tool_memory(
        "inspect_vi",
        {
            "vi_path": r"C:\Project\Mapping_Trans_SFP_Analog_Trans.vi",
            "ok": True,
            "subvi_paths": [child],
            "pseudo_code": "x" * 30000,
        },
        max_chars=2400,
    )

    assert memory["subvi_paths"] == [child]
    assert child in str(memory["content"])
    assert "直接子 VI" in str(memory["content"])
    assert remembered_subvi_paths([memory]) == [child]
    assert approval_candidate_vi_paths(
        "这个 VI 中的 ZynqIP_Trans_save_I32_array.vi 是做什么的？",
        [memory],
    ) == [child]


def test_recently_operated_vi_paths_returns_main_vi_most_recent_first():
    first = r"D:\Project\Alpha.vi"
    second = r"D:\Project\Beta.vi"
    messages = [
        persisted_tool_memory("inspect_vi", {"vi_path": first, "ok": True, "pseudo_code": "x"}),
        persisted_tool_memory("convert_vi", {"vi_path": second, "ok": True, "pseudo_code": "y"}),
    ]

    assert recently_operated_vi_paths(messages) == [second, first]


def test_recently_operated_vi_paths_ignores_subvi_and_folder_memory():
    main_vi = r"D:\Project\Main.vi"
    subvi = r"D:\Project\Child.vi"
    folder = r"D:\Project\Folder"
    messages = [
        persisted_tool_memory(
            "inspect_vi",
            {"vi_path": main_vi, "ok": True, "subvi_paths": [subvi], "pseudo_code": "x"},
        ),
        persisted_tool_memory(
            "inspect_vi_folder", {"folder_path": folder, "ok": True},
        ),
    ]

    assert recently_operated_vi_paths(messages) == [main_vi]
    assert recently_operated_folder_paths(messages) == [folder]


def test_resolved_followup_reuses_single_operated_vi_for_conversion():
    from lv_trans.desktop_client import _resolved_followup_vi_paths

    vi = r"D:\Project\Demo.vi"
    operated = recently_operated_vi_paths(
        [persisted_tool_memory("inspect_vi", {"vi_path": vi, "ok": True, "pseudo_code": "x"})]
    )

    # 转换指令 + 单历史 -> 自动复用该 VI
    assert _resolved_followup_vi_paths(
        "转换为 python 代码", [], operated_paths=operated, allow_recent=True
    ) == [vi]
    # 非转换指令 -> 不自动选（维持需明确指向）
    assert _resolved_followup_vi_paths(
        "解释这段逻辑", [], operated_paths=operated, allow_recent=False
    ) == []


def test_resolved_followup_uses_most_recent_vi_when_conversion_and_multiple_history():
    from lv_trans.desktop_client import _resolved_followup_vi_paths

    first = r"D:\Project\Alpha.vi"
    second = r"D:\Project\Beta.vi"
    operated = recently_operated_vi_paths(
        [
            persisted_tool_memory("inspect_vi", {"vi_path": first, "ok": True, "pseudo_code": "x"}),
            persisted_tool_memory("convert_vi", {"vi_path": second, "ok": True, "pseudo_code": "y"}),
        ]
    )

    # 多历史 + 转换指令 -> 复用最近一个（Beta）
    assert _resolved_followup_vi_paths(
        "转换为 C", [], operated_paths=operated, allow_recent=True
    ) == [second]
    # 多历史 + 非转换指令 -> 不猜
    assert _resolved_followup_vi_paths(
        "整理代码逻辑", [], operated_paths=operated, allow_recent=False
    ) == []


def test_resolved_followup_explicit_path_and_basename_take_precedence_over_recent():
    from lv_trans.desktop_client import _resolved_followup_vi_paths

    current = r"D:\Project\Current.vi"
    recent = r"D:\Project\Recent.vi"
    operated = [recent]

    # 显式路径优先，不被最近操作覆盖
    assert _resolved_followup_vi_paths(
        "转换 " + current, [current], operated_paths=operated, allow_recent=True
    ) == [current]
    # 文件名匹配仍生效
    assert _resolved_followup_vi_paths(
        "转换 current.vi", [current], operated_paths=operated, allow_recent=True
    ) == [current]


def test_resolved_followup_prefers_main_vi_over_recently_operated_subvi():
    from lv_trans.desktop_client import _resolved_followup_vi_paths

    main = r"D:\Project\Mapping_Trans_AIO_Mapping3_Trans.vi"
    subvi = r"D:\Project\Trans_AO_Start_Index.vi"
    # 子 VI 刚被解析/转换过 → 位于 operated_paths 最前；但它属于主 VI 的依赖。
    operated = [subvi, main]

    # 无路径转换指令：必须选主 VI，不能被子 VI 抢占（问题 1 的核心修复）。
    assert _resolved_followup_vi_paths(
        "转换为 python 代码", [], operated_paths=operated, allow_recent=True,
        subvi_paths=[subvi],
    ) == [main]


def test_resolved_followup_main_vi_keyword_resolves_to_main():
    from lv_trans.desktop_client import _resolved_followup_vi_paths

    main = r"D:\Project\Mapping_Trans_AIO_Mapping3_Trans.vi"
    subvi = r"D:\Project\Trans_AO_Start_Index.vi"
    operated = [subvi, main]

    # "主vi"关键词 → 主 VI，即便最近操作的是子 VI（转换指令）。
    assert _resolved_followup_vi_paths(
        "将主vi转换为python代码", [], operated_paths=operated, allow_recent=True,
        subvi_paths=[subvi],
    ) == [main]
    # "主 VI"关键词 → 主 VI，即便非转换指令（纯解释请求）。
    assert _resolved_followup_vi_paths(
        "解释主 VI 的逻辑", [], operated_paths=operated, allow_recent=False,
        subvi_paths=[subvi],
    ) == [main]


def test_resolved_followup_without_subvi_info_keeps_prior_behavior():
    from lv_trans.desktop_client import _resolved_followup_vi_paths

    # 不传 subvi_paths（旧调用方/旧测试）→ 无法区分主/子，维持"最近一个"行为。
    first = r"D:\Project\Alpha.vi"
    second = r"D:\Project\Beta.vi"
    operated = [second, first]
    assert _resolved_followup_vi_paths(
        "转换为 python 代码", [], operated_paths=operated, allow_recent=True
    ) == [second]


def test_resolved_followup_folder_reuses_recent_for_conversion():
    from lv_trans.desktop_client import _resolved_followup_folder_paths

    first = r"D:\Project\FolderA"
    second = r"D:\Project\FolderB"
    operated = recently_operated_folder_paths(
        [
            persisted_tool_memory(
                "inspect_vi_folder", {"folder_path": first, "ok": True}
            ),
            persisted_tool_memory(
                "convert_vi_folder", {"folder_path": second, "ok": True}
            ),
        ]
    )

    assert _resolved_followup_folder_paths(
        "转换为 python 代码", [], operated_folders=operated, allow_recent=True
    ) == [second]
    assert _resolved_followup_folder_paths(
        "解释逻辑", [], operated_folders=operated, allow_recent=False
    ) == []


def test_agent_stream_pathless_conversion_hits_most_recent_vi_with_note():
    """复现原始 bug 场景：第3轮无路径"转换为python代码"应命中最近 VI 并加提示。"""
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    first_vi = r"D:\Project\Alpha.vi"
    second_vi = r"D:\Project\Beta.vi"
    captured_messages = []

    def stream_turn(messages, _stop_event, **kwargs):
        captured_messages.extend(messages)

        def generate():
            yield "转换完成"
            return {"role": "assistant", "content": "转换完成"}

        return generate()

    with patch.object(client, "_stream_turn", side_effect=stream_turn):
        text = "".join(
            client.agent_stream(
                [
                    {"role": "user", "content": "解析 `{}`".format(first_vi)},
                    persisted_tool_memory(
                        "inspect_vi",
                        {"vi_path": first_vi, "ok": True, "pseudo_code": "a"},
                    ),
                    {"role": "assistant", "content": "已解析 Alpha"},
                    {"role": "user", "content": "解析 `{}`".format(second_vi)},
                    persisted_tool_memory(
                        "inspect_vi",
                        {"vi_path": second_vi, "ok": True, "pseudo_code": "b"},
                    ),
                    {"role": "assistant", "content": "已解析 Beta"},
                    {"role": "user", "content": "转换为python代码"},
                ],
                threading.Event(),
                registry,
            )
        )

    # 命中最近一个 VI（Beta）执行 convert_vi
    assert text == "转换完成"
    assert registry.executed == [
        ("convert_vi", {"vi_path": second_vi, "target": "python"}),
    ]
    # 多历史复用应注入透明提示
    latest_user = next(
        message
        for message in reversed(captured_messages)
        if message.get("role") == "user"
    )
    assert "本轮未指明对象" in str(latest_user["content"])
    assert "Beta.vi" in str(latest_user["content"])


def test_agent_stream_pathless_conversion_single_history_no_note():
    """单历史 + 无路径转换：自动复用但不加提示（行为足够确定）。"""
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    only_vi = r"D:\Project\Solo.vi"
    captured_messages = []

    def stream_turn(messages, _stop_event, **kwargs):
        captured_messages.extend(messages)

        def generate():
            yield "ok"
            return {"role": "assistant", "content": "ok"}

        return generate()

    with patch.object(client, "_stream_turn", side_effect=stream_turn):
        text = "".join(
            client.agent_stream(
                [
                    {"role": "user", "content": "解析 `{}`".format(only_vi)},
                    persisted_tool_memory(
                        "inspect_vi",
                        {"vi_path": only_vi, "ok": True, "pseudo_code": "x"},
                    ),
                    {"role": "assistant", "content": "已解析"},
                    {"role": "user", "content": "转换为 C 代码"},
                ],
                threading.Event(),
                registry,
            )
        )

    assert text == "ok"
    assert registry.executed == [
        ("convert_vi", {"vi_path": only_vi, "target": "c"}),
    ]
    latest_user = next(
        message
        for message in reversed(captured_messages)
        if message.get("role") == "user"
    )
    # 单历史不加提示
    assert "本轮未指明对象" not in str(latest_user["content"])


def test_agent_stream_pathless_non_conversion_does_not_pick_recent_vi():
    """非转换指令（解释逻辑）即便多历史也不应自动选最近 VI 执行工具。"""
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    first_vi = r"D:\Project\Alpha.vi"

    def stream_turn(_messages, _stop_event, **kwargs):
        def generate():
            yield "解释"
            return {"role": "assistant", "content": "解释"}

        return generate()

    with patch.object(client, "_stream_turn", side_effect=stream_turn):
        text = "".join(
            client.agent_stream(
                [
                    {"role": "user", "content": "解析 `{}`".format(first_vi)},
                    persisted_tool_memory(
                        "inspect_vi",
                        {"vi_path": first_vi, "ok": True, "pseudo_code": "x"},
                    ),
                    {"role": "assistant", "content": "已解析"},
                    {"role": "user", "content": "整理全部的代码逻辑"},
                ],
                threading.Event(),
                registry,
            )
        )

    assert text == "解释"
    # 非转换指令不触发任何本地工具执行（退化为纯 LLM 作答由模型解释）
    assert registry.executed == []


def test_collective_subvi_authorization_resolves_latest_proposed_set():
    first = r"D:\Project\First Child.vi"
    second = r"D:\Project\Second Child.vi"
    old = r"D:\Old\Unrelated Child.vi"
    messages = [
        {"kind": "tool_memory", "subvi_paths": [old]},
        {
            "kind": "tool_memory",
            "subvi_paths": [first, second],
        },
        {
            "role": "assistant",
            "content": "准备读取：\n- `{}`\n- `{}`".format(first, second),
        },
    ]

    assert approval_candidate_vi_paths(
        "已提供权限，可以继续解析这些子VI，获取完整代码逻辑",
        messages,
    ) == [first, second]
    assert approval_candidate_vi_paths("继续解释主 VI", messages) == []


def test_agent_stream_auto_inspects_selected_vi_folder():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    captured = []

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "批量读取完成"}],
            captured,
        ),
    ):
        chunks = list(
            client.agent_stream(
                [
                    {
                        "role": "user",
                        "content": (
                            r"本地 VI 文件夹：`D:\StarSim\Trans`"
                            "\n递归发现 3 个 VI。"
                        ),
                    }
                ],
                threading.Event(),
                registry,
            )
        )

    assert "批量读取完成" in "".join(chunks)
    assert registry.executed == [
        (
            "inspect_vi_folder",
            {"folder_path": r"D:\StarSim\Trans", "recursive": True},
        )
    ]
    batch_message = next(item for item in captured if item.get("role") == "user")
    assert "inspect_vi_folder" in str(batch_message["content"])


def test_folder_analysis_polls_one_vi_per_independent_model_request():
    client = CompatibleChatClient(
        ModelSettings(
            api_key="session-only",
            max_input_chars=12000,
        )
    )

    class BatchRegistry(_FakeToolRegistry):
        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            return {
                "tool": name,
                "ok": True,
                "total_files": 12,
                "results": [
                    {
                        "vi_path": r"D:\Folder\{}.vi".format(index),
                        "ok": True,
                        "pseudo_preview": "pseudo {}".format(index),
                    }
                    for index in range(12)
                ],
            }

    registry = BatchRegistry()
    captured = []
    assistants = [
        {"role": "assistant", "content": "vi {}".format(index)}
        for index in range(12)
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants, captured),
    ):
        chunks = list(
            client.agent_stream(
                [
                    {
                        "role": "user",
                        "content": r"本地 VI 文件夹：`D:\Folder`",
                    }
                ],
                threading.Event(),
                registry,
            )
        )

    text = "".join(chunks)
    assert text.count("### VI ") == 12
    assert "vi 0" in text and "vi 11" in text
    vi_prompts = [
        str(item["content"])
        for item in captured
        if item.get("role") == "user" and "独立轮询" in str(item.get("content"))
    ]
    assert len(vi_prompts) == 12
    assert all("只处理当前一个 VI" in prompt for prompt in vi_prompts)
    assert all(prompt.count('"vi_path"') == 1 for prompt in vi_prompts)


def test_agent_stream_converts_selected_folder_before_batched_model_analysis():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "批量转换回答"}],
        ),
    ):
        chunks = list(
            client.agent_stream(
                [
                    {
                        "role": "user",
                        "content": (
                            "转换为 Python\n"
                            r"本地 VI 文件夹：`D:\StarSim\Trans`"
                        ),
                    }
                ],
                threading.Event(),
                registry,
            )
        )

    assert "批量转换回答" in "".join(chunks)
    assert registry.executed == [
        (
            "convert_vi_folder",
            {
                "folder_path": r"D:\StarSim\Trans",
                "target": "python",
                "recursive": True,
            },
        ),
    ]

def test_labview_instability_reason_only_matches_session_poisoning_signals():
    assert "Authentication" in labview_instability_reason(
        {"labview_dialog_notices": ["class=LVDChild title='Authentication'"]}
    )
    assert "COM_TIMEOUT" in labview_instability_reason(
        {"errors": ["get_subvi_info failed: COM_TIMEOUT: stage=run"]}
    )
    assert labview_instability_reason(
        {"errors": ["LabVIEW error 0x3EB: VI is not executable"]}
    ) == ""


def test_agent_stream_stops_new_com_calls_after_between_call_auth_dialog():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    main_path = r"C:\Project\Main.vi"
    child_path = r"C:\Program Files (x86)\Vendor\SHIL_AOCalibration.vi"

    class UnstableRegistry(_FakeToolRegistry):
        permission_mode = "auto"

        def __init__(self):
            super().__init__()
            self.authentication_seen = False

        @staticmethod
        def dialog_checkpoint():
            return 0

        def dialog_notices_since(self, index):
            assert index == 0
            return (
                ["class=LVDChild title='Authentication'"]
                if self.authentication_seen
                else []
            )

        def schemas(self):
            return [{"type": "function", "function": {"name": "inspect_vi"}}]

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            self.authentication_seen = True
            return {
                "tool": name,
                "ok": True,
                "vi_path": arguments["vi_path"],
                "pseudo_code": "main result",
                "subvi_paths": [child_path],
            }

    registry = UnstableRegistry()
    assistants = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "inspect-child",
                    "type": "function",
                    "function": {
                        "name": "inspect_vi",
                        "arguments": json.dumps({"vi_path": child_path}),
                    },
                }
            ],
        },
        {"role": "assistant", "content": "基于已读取内容完成安全总结"},
    ]
    captured = []

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants, captured),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "解析 `{}` 及子 VI".format(main_path)}],
                threading.Event(),
                registry,
            )
        )

    assert registry.executed == [("inspect_vi", {"vi_path": main_path})]
    assert "基于已读取内容完成安全总结" in text
    assert "Authentication" in text
    tool_messages = [item for item in captured if item.get("role") == "tool"]
    assert any("skipped_due_to_labview_instability" in str(item) for item in tool_messages)
    assert any("停止新的本地读取" in str(item) for item in tool_messages)


# ===== tests/test_batch_restart_and_continue.py =====

def _write_vis(tmp_path, names):
    paths = []
    for name in names:
        path = tmp_path / name
        path.write_bytes(b"RSRC")
        paths.append(path)
    return paths


def _ok_inspect_result(vi_path, agent=None):
    return {
        "tool": "inspect_vi",
        "vi_path": str(vi_path),
        "ok": True,
        "degraded": False,
        "errors": [],
        "error_codes": [],
        "pseudo_code": "x" * 50,
        "subvi_info": "",
        "pseudo_outline": [{"o": 0, "k": "control", "n": "a"}],
    }


def _timeout_inspect_result(vi_path, agent=None):
    return {
        "tool": "inspect_vi",
        "vi_path": str(vi_path),
        "ok": False,
        "degraded": False,
        "errors": ["LabVIEW COM get_labview_vi_content timed out after 120s"],
        "error_codes": ["COM_TIMEOUT"],
        "pseudo_code": "",
        "subvi_info": "",
        "pseudo_outline": [],
    }


def test_inspect_batch_retries_same_vi_then_continues_on_persistent_timeout(tmp_path):
    """VI#2 恒超时 → 重启后重试一次仍超时 → 放弃 VI#2，继续处理 VI#3。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["A.vi", "B.vi", "C.vi"])
    call_log = []

    def fake_inspect(vi_path, agent=None):
        call_log.append(vi_path.name)
        if vi_path.name == "B.vi":
            return _timeout_inspect_result(vi_path)
        return _ok_inspect_result(vi_path)

    restarts = []
    records_dir = tmp_path / "extract"
    records_dir.mkdir()
    with patch.object(registry, "_inspect_vi", side_effect=fake_inspect), patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        summaries, succeeded, degraded, failed, unstable = registry._inspect_vi_paths(
            vis, object(), records_dir=records_dir
        )

    # B 被重试一次（重启续跑 + 同 VI 重试），仍超时后放弃，C 仍被处理
    assert call_log == ["A.vi", "B.vi", "B.vi", "C.vi"]
    assert succeeded == 2
    assert failed == 1
    assert unstable is False
    assert len(restarts) == 1
    assert summaries[1]["ok"] is False
    # 会话性超时 → transient=True（文件本身没问题，可重试），与「文件不存在」区分
    assert summaries[1]["transient"] is True
    # outline 随摘要透出，让模型少翻页
    assert summaries[0]["pseudo_outline"] == [{"o": 0, "k": "control", "n": "a"}]


def test_inspect_batch_retry_succeeds_after_restart(tmp_path):
    """VI#2 首次超时 → 重启 → 重试成功：最终记为成功，不重复计数。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["A.vi", "B.vi", "C.vi"])
    call_log = []
    attempts = {}

    def fake_inspect(vi_path, agent=None):
        call_log.append(vi_path.name)
        if vi_path.name == "B.vi":
            attempts["B"] = attempts.get("B", 0) + 1
            if attempts["B"] == 1:
                return _timeout_inspect_result(vi_path)
        return _ok_inspect_result(vi_path)

    restarts = []
    records_dir = tmp_path / "extract"
    records_dir.mkdir()
    with patch.object(registry, "_inspect_vi", side_effect=fake_inspect), patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        summaries, succeeded, degraded, failed, unstable = registry._inspect_vi_paths(
            vis, object(), records_dir=records_dir
        )

    # B 重试一次即成功：三个 VI 全部成功，无失败
    assert call_log == ["A.vi", "B.vi", "B.vi", "C.vi"]
    assert succeeded == 3
    assert failed == 0
    assert unstable is False
    assert len(restarts) == 1
    assert summaries[1]["ok"] is True
    assert summaries[1]["transient"] is False
    assert len(summaries) == 3  # 每个 VI 只留一条最终摘要（不双计）


def test_inspect_batch_stops_after_restart_cap_exhausted(tmp_path, monkeypatch):
    """重启次数用尽后停止续跑，剩余 VI 如实标 SKIPPED_LABVIEW_UNSTABLE。"""

    monkeypatch.setenv("LV_TRANS_BATCH_MAX_RESTARTS", "1")
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["A.vi", "B.vi", "C.vi"])
    call_log = []

    def fake_inspect(vi_path, agent=None):
        call_log.append(vi_path.name)
        if vi_path.name == "C.vi":
            return _ok_inspect_result(vi_path)
        return _timeout_inspect_result(vi_path)

    restarts = []
    records_dir = tmp_path / "extract"
    records_dir.mkdir()
    with patch.object(registry, "_inspect_vi", side_effect=fake_inspect), patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        summaries, succeeded, degraded, failed, unstable = registry._inspect_vi_paths(
            vis, object(), records_dir=records_dir
        )

    # VI#A 超时→重启→重试 A 仍超时→放弃 A；预算(1)已被 A 耗尽→VI#B 仅尝试一次即超时、停批；C 跳过
    assert call_log == ["A.vi", "A.vi", "B.vi"]
    assert unstable is True
    assert len(restarts) == 1
    assert summaries[0]["ok"] is False
    assert summaries[0]["transient"] is True  # A
    assert summaries[1]["ok"] is False
    assert summaries[1]["transient"] is True  # B 尝试后超时（可重试性质）
    assert summaries[2]["ok"] is False
    assert summaries[2]["skipped_due_to_labview_instability"] is True  # C 跳过


def test_failed_path_summary_separates_missing_from_transient():
    """文件不存在/未授权属永久性(transient=False + error_codes)，区别于 COM 超时(transient=True)。"""
    from lv_trans.desktop_tools import DesktopToolRegistry

    missing = DesktopToolRegistry._failed_path_summary(
        "D:\\Ghost.vi", FileNotFoundError("VI 文件不存在：D:\\Ghost.vi")
    )
    assert missing["ok"] is False
    assert missing["error_codes"] == ["VI_NOT_FOUND"]
    assert missing["transient"] is False

    unauthorized = DesktopToolRegistry._failed_path_summary(
        "D:\\Locked.vi", PermissionError("VI 路径未获用户审批")
    )
    assert unauthorized["error_codes"] == ["VI_NOT_AUTHORIZED"]
    assert unauthorized["transient"] is False


def test_inspect_batch_does_not_retry_degraded_success(tmp_path):
    """ok=True 即使带 COM_TIMEOUT（get_subvi_info 超时但正文成功）也不进重试、不耗预算。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["A.vi", "B.vi", "C.vi", "D.vi"])
    call_log = []

    def fake_inspect(vi_path, agent=None):
        call_log.append(vi_path.name)
        # 正文成功但 connector pane 超时 → ok=True, degraded, error_codes=[COM_TIMEOUT]
        payload = _ok_inspect_result(vi_path)
        payload["degraded"] = True
        payload["error_codes"] = ["COM_TIMEOUT"]
        payload["errors"] = ["LabVIEW COM get_subvi_info timed out after 25s"]
        return payload

    restarts = []
    records_dir = tmp_path / "extract"
    records_dir.mkdir()
    with patch.object(registry, "_inspect_vi", side_effect=fake_inspect), patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        summaries, succeeded, degraded, failed, unstable = registry._inspect_vi_paths(
            vis, object(), records_dir=records_dir
        )

    # 每个 VI 只调一次、无重试、不耗重启预算；成功不计为 transient
    assert call_log == ["A.vi", "B.vi", "C.vi", "D.vi"]
    assert len(restarts) == 0
    assert succeeded == 4
    assert failed == 0
    assert unstable is False
    assert all(s["transient"] is False for s in summaries)


def test_convert_batch_detects_timed_out_without_error_codes(tmp_path):
    """convert 路径丢 error_codes，但错误文本含 'timed out' → 仍按会话性故障重启+重试。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["A.vi", "B.vi"])
    calls = []

    def fake_convert(vi_path, target, agent=None):
        calls.append(vi_path.name)
        if vi_path.name == "A.vi":
            return {
                "tool": "convert_vi",
                "vi_path": str(vi_path),
                "ok": False,
                "degraded": False,
                "errors": ["LabVIEW COM get_labview_vi_content timed out after 120s"],
                "validation": {},
            }
        return {
            "tool": "convert_vi",
            "vi_path": str(vi_path),
            "ok": True,
            "degraded": False,
            "errors": [],
            "validation": {"syntax_ok": True},
        }

    restarts = []
    records_dir = tmp_path / "extract"
    records_dir.mkdir()
    with patch.object(registry, "_convert_vi", side_effect=fake_convert), patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        results, succeeded, degraded, failed, unstable = registry._convert_vi_paths(
            vis, object(), "python", progress_tool="convert_vi_batch"
        )

    # A 超时（仅 errors 含 'timed out'，无 error_codes）→ 重启+重试一次仍超时 → 放弃；B 仍处理
    assert calls == ["A.vi", "A.vi", "B.vi"]
    assert len(restarts) == 1
    assert unstable is False
    assert results[0]["ok"] is False
    assert results[0]["transient"] is True
    assert results[1]["ok"] is True


def test_labview_circuit_result_echoes_batch_vi_paths():
    """batch 工具被断路器短路时，合成结果应回显 vi_paths，避免丢失覆盖范围。"""
    from lv_trans.desktop_client import _labview_circuit_result

    batched = _labview_circuit_result(
        "inspect_vi_batch", {"vi_paths": ["D:/a.vi", "D:/b.vi"]}, "会话失效"
    )
    assert batched["vi_paths"] == ["D:/a.vi", "D:/b.vi"]
    assert batched["skipped_due_to_labview_instability"] is True

    single = _labview_circuit_result("inspect_vi", {"vi_path": "D:/a.vi"}, "会话失效")
    assert "vi_paths" not in single
    assert single["vi_path"] == "D:/a.vi"


def test_inspect_vi_batch_dispatch_returns_aggregate_report(tmp_path):
    """execute(inspect_vi_batch) 走单次服务端批调用，返回聚合报告（绕开逐 VI 断路器）。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["X.vi", "Y.vi"])

    with patch.object(registry, "_inspect_vi", side_effect=_ok_inspect_result):
        report = registry.execute(
            "inspect_vi_batch", {"vi_paths": [str(vis[0]), str(vis[1])]}
        )

    assert report["tool"] == "inspect_vi_batch"
    assert report["total_files"] == 2
    assert report["succeeded"] == 2
    assert report["failed"] == 0
    assert report["labview_circuit_open"] is False
    assert len(report["results"]) == 2
    assert report["results"][0]["pseudo_outline"] == [
        {"o": 0, "k": "control", "n": "a"}
    ]


def test_inspect_vi_batch_attaches_agent_parse_to_summaries(tmp_path):
    """与 inspect_vi_folder 对齐：batch 提取后附带确定性解析结果。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["X.vi", "Y.vi"])

    def parseable_result(vi_path, agent=None):
        payload = _ok_inspect_result(vi_path)
        payload["pseudo_code"] = "left=1\nright=2\nresult=left+right\n"
        return payload

    with patch.object(registry, "_inspect_vi", side_effect=parseable_result):
        report = registry.execute(
            "inspect_vi_batch", {"vi_paths": [str(vis[0]), str(vis[1])]}
        )

    assert report["parse_failed"] == 0
    assert report["ok"] is True
    assert Path(report["agent_report_file"]).is_file()
    for summary in report["results"]:
        assert summary["agent_parse"]["status"] == "succeeded"
        assert summary["degraded"] is False


def test_inspect_vi_batch_parse_failure_only_degrades(tmp_path):
    """解析失败只降级：计 parse_failed + degraded，不翻转提取 ok/succeeded。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["X.vi", "Y.vi"])

    def blank_pseudo_result(vi_path, agent=None):
        payload = _ok_inspect_result(vi_path)
        # 提取"成功"（pseudo 非空 → ok=True）但内容全空白 → 确定性解析必失败
        payload["pseudo_code"] = "   "
        return payload

    with patch.object(registry, "_inspect_vi", side_effect=blank_pseudo_result):
        report = registry.execute(
            "inspect_vi_batch", {"vi_paths": [str(vis[0]), str(vis[1])]}
        )

    assert report["succeeded"] == 2  # 提取侧仍是成功
    assert report["failed"] == 0  # 不伪造提取失败
    assert report["parse_failed"] == 2
    assert report["ok"] is False
    assert report["degraded"] is True
    for summary in report["results"]:
        assert summary["ok"] is True
        assert summary["degraded"] is True
        assert summary["agent_parse"]["status"] == "failed"


def test_attempt_session_recovery_returns_true_on_healthy_restart(tmp_path):
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    restarts = []
    fake_client = SimpleNamespace(
        restart_labview=lambda reason: restarts.append(reason),
        session_valid=True,
        connect=lambda: "20.0",
        close=lambda: None,
    )
    with registry._active_client_lock:
        registry._active_client = fake_client
    try:
        assert registry.attempt_session_recovery() is True
    finally:
        with registry._active_client_lock:
            registry._active_client = None
    assert restarts == ["circuit-breaker recovery"]


def test_attempt_session_recovery_returns_false_when_still_unhealthy(tmp_path):
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")

    def connect_raises():
        raise RuntimeError("still down")

    fake_client = SimpleNamespace(
        restart_labview=lambda reason: None,
        session_valid=True,
        connect=connect_raises,
        close=lambda: None,
    )
    with registry._active_client_lock:
        registry._active_client = fake_client
    try:
        assert registry.attempt_session_recovery() is False
    finally:
        with registry._active_client_lock:
            registry._active_client = None


def test_agent_stream_resumes_com_calls_after_successful_session_recovery():
    """断路器置位后，会话成功重启即清空断路器，放行同轮后续 COM 调用。"""

    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    first_path = r"C:\Project\Recover.vi"
    second_path = r"C:\Project\Other.vi"

    class RecoverableRegistry(_FakeToolRegistry):
        permission_mode = "auto"

        def __init__(self):
            super().__init__()
            self.recovery_calls = 0

        @staticmethod
        def dialog_checkpoint():
            return 0

        def dialog_notices_since(self, index):
            return []

        def attempt_session_recovery(self):
            self.recovery_calls += 1
            return True

        def schemas(self):
            return [{"type": "function", "function": {"name": "inspect_vi"}}]

        def execute(self, name, arguments):
            self.executed.append((name, dict(arguments)))
            if len(self.executed) == 1:
                return {
                    "tool": name,
                    "ok": False,
                    "vi_path": arguments["vi_path"],
                    "errors": ["COM_TIMEOUT: timed out"],
                    "error_codes": ["COM_TIMEOUT"],
                    "pseudo_code": "",
                }
            return {
                "tool": name,
                "ok": True,
                "vi_path": arguments["vi_path"],
                "pseudo_code": "recovered",
            }

    registry = RecoverableRegistry()
    assistants = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "inspect_vi",
                        "arguments": json.dumps({"vi_path": first_path}),
                    },
                },
                {
                    "id": "c2",
                    "type": "function",
                    "function": {
                        "name": "inspect_vi",
                        "arguments": json.dumps({"vi_path": second_path}),
                    },
                },
            ],
        },
        {"role": "assistant", "content": "两次读取都已执行"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "继续解析"}],
                threading.Event(),
                registry,
            )
        )

    # 两次 inspect_vi 都真正执行（第二次未被粘性断路器短路）
    assert len(registry.executed) == 2
    assert registry.recovery_calls >= 1
    assert "两次读取都已执行" in text

@pytest.mark.parametrize(
    "text",
    [
        "完整解析这个 VI 的代码逻辑",
        "解析 VI 及子 VI，梳理完整代码逻辑",
        "provide a complete analysis of the VI logic",
    ],
)
def test_complete_vi_analysis_intent_is_explicit(text):
    assert requests_complete_vi_analysis(text) is True


def test_incomplete_wording_does_not_accidentally_enable_full_mode():
    assert requests_complete_vi_analysis("伪代码过长会导致代码逻辑不全") is False


def test_complete_analysis_cannot_finish_while_coverage_has_a_gap():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    vi_path = r"C:\Project\Long.vi"

    class CoverageRegistry(_FakeToolRegistry):
        permission_mode = "auto"

        def __init__(self):
            super().__init__()
            self.inspected = False
            self.complete = False

        def schemas(self):
            return [
                {"type": "function", "function": {"name": "inspect_vi"}},
                {"type": "function", "function": {"name": "read_vi_section"}},
            ]

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            if name == "inspect_vi":
                self.inspected = True
                return {
                    "tool": name,
                    "ok": True,
                    "vi_path": vi_path,
                    "pseudo_code": "preview",
                    "pseudo_total_chars": 4000,
                    "subvi_paths": [],
                }
            self.complete = True
            return {
                "tool": name,
                "ok": True,
                "vi_path": vi_path,
                "offset": 2400,
                "next_offset": 4000,
                "section_text": "confirmed tail branch",
                "coverage": {"coverage_complete": True, "missing_ranges": []},
            }

        def pseudocode_coverage(self):
            if not self.inspected:
                return []
            return [
                {
                    "vi_path": vi_path,
                    "total_chars": 4000,
                    "covered_chars": 4000 if self.complete else 2400,
                    "coverage_percent": 100.0 if self.complete else 60.0,
                    "coverage_complete": self.complete,
                    "missing_ranges": []
                    if self.complete
                    else [{"offset": 2400, "max_chars": 1600}],
                }
            ]

    registry = CoverageRegistry()
    assistants = [
        {"role": "assistant", "content": "基于变量名推断出的完整逻辑"},
        {
            "role": "assistant",
            "content": "[覆盖笔记] 已确认尾部分支",
            "tool_calls": [
                {
                    "id": "read-gap",
                    "type": "function",
                    "function": {
                        "name": "read_vi_section",
                        "arguments": json.dumps(
                            {
                                "vi_path": vi_path,
                                "offset": 2400,
                                "max_chars": 1600,
                            }
                        ),
                    },
                }
            ],
        },
        {"role": "assistant", "content": "没有覆盖笔记就尝试总结"},
        {"role": "assistant", "content": "[覆盖笔记] 尾部分支由原文确认"},
        {"role": "assistant", "content": "覆盖完成后的事实解析"},
    ]
    captured = []

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants, captured),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "完整解析 `{}`".format(vi_path)}],
                threading.Event(),
                registry,
            )
        )

    assert text == "覆盖完成后的事实解析"
    assert "基于变量名推断" not in text
    assert "没有覆盖笔记就尝试总结" not in text
    assert registry.executed == [
        ("inspect_vi", {"vi_path": vi_path}),
        (
            "read_vi_section",
            {"vi_path": vi_path, "offset": 2400, "max_chars": 1600},
        ),
    ]
    assert any(
        "完整解析覆盖校验未通过" in str(message.get("content", ""))
        for message in captured
        if message.get("role") == "user"
    )
    assert any(
        "尚无覆盖笔记" in str(message.get("content", ""))
        for message in captured
        if message.get("role") == "user"
    )

    from lv_trans.desktop_client import _VI_FINAL_SUMMARY_RULES

    final_prompts = [
        str(message.get("content", ""))
        for message in captured
        if message.get("role") == "user"
        and "覆盖笔记已保存" in str(message.get("content", ""))
    ]
    assert len(final_prompts) == 1
    assert _VI_FINAL_SUMMARY_RULES in final_prompts[0]
    assert "按真实顺序列出每一步" not in final_prompts[0]


# ===== tests/test_desktop_drop.py =====

def test_merge_attachments_accepts_large_vi_and_removes_duplicates():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        vi_path = root / "Large Example.vi"
        text_path = root / "notes.txt"
        vi_path.write_bytes(b"x" * (300 * 1024))
        text_path.write_text("context", encoding="utf-8")

        merged = merge_attachments(
            [vi_path],
            [vi_path, text_path],
        )

        assert merged == [vi_path.resolve(), text_path.resolve()]
        assert supported_attachment(vi_path)


def test_merge_attachments_rejects_large_non_vi_and_directories():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        large_binary = root / "large.bin"
        large_binary.write_bytes(b"x" * (300 * 1024))

        assert not supported_attachment(large_binary)
        assert not supported_attachment(root)
        assert merge_attachments([], [large_binary, root]) == []


def test_discover_vi_files_recurses_and_sorts_case_insensitively():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        nested = root / "nested"
        nested.mkdir()
        second = root / "B.vi"
        first = nested / "a.VI"
        second.write_bytes(b"")
        first.write_bytes(b"")
        (nested / "ignore.txt").write_text("x", encoding="utf-8")

        assert discover_vi_files(root) == sorted(
            [first.resolve(), second.resolve()],
            key=lambda path: str(path).lower(),
        )


def test_tk_file_drop_uses_tkdnd_binding_without_native_window_hook():
    received = []

    class FakeTk:
        @staticmethod
        def splitlist(_raw):
            return (r"C:\Folder A\One.vi", r"C:\Folder B\Two.vi")

    class FakeRoot:
        tk = FakeTk()

        @staticmethod
        def after_idle(callback):
            callback()

    class FakeTarget:
        def drop_target_register(self, value):
            self.registered = value

        def dnd_bind(self, sequence, callback):
            self.sequence = sequence
            self.callback = callback

    class FakeDnD:
        @staticmethod
        def require(_root):
            return "loaded"

    module = SimpleNamespace(DND_FILES="DND_Files", TkinterDnD=FakeDnD)
    target = FakeTarget()
    with patch.dict(sys.modules, {"tkinterdnd2": module}):
        drop = TkFileDrop(FakeRoot(), received.extend, target=target)
        target.callback(SimpleNamespace(data="{ignored by fake splitlist}"))

    assert drop.enabled
    assert target.registered == "DND_Files"
    assert target.sequence == "<<Drop>>"
    assert received == [
        Path(r"C:\Folder A\One.vi"),
        Path(r"C:\Folder B\Two.vi"),
    ]


# ===== tests/test_desktop_layout.py =====

tk = pytest.importorskip("tkinter")



def _hidden_root():
    tcl_root = Path(sys.base_prefix) / "tcl"
    os.environ.setdefault("TCL_LIBRARY", str(tcl_root / "tcl8.6"))
    os.environ.setdefault("TK_LIBRARY", str(tcl_root / "tk8.6"))
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip("Tk display is unavailable: {}".format(exc))
    root.withdraw()
    return root


def test_many_attachment_chips_keep_composer_actions_in_fixed_layout():
    with TemporaryDirectory() as folder, patch(
        "lv_trans.desktop_client.app_data_dir",
        return_value=Path(folder),
    ):
        root = _hidden_root()
        app = LVAgentDesktop(root)
        app.attachments = [
            Path(folder) / ("very_long_labview_file_name_{:02d}.vi".format(index))
            for index in range(40)
        ]
        app._render_attachments()
        root.update_idletasks()

        assert app.attachment_host.winfo_reqheight() == 48
        assert app.attachment_bar.winfo_reqheight() < 48
        assert app.actions.winfo_manager() == "pack"
        assert app.send_button.winfo_manager() == "pack"
        assert app.permission_button.winfo_manager() == "pack"
        app._close()


def test_typed_vi_path_requires_and_persists_conversation_approval(tmp_path):
    vi_path = tmp_path / "Typed Path.vi"
    vi_path.write_bytes(b"")
    conversation = {
        "messages": [],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(
        app,
        "_request_vi_access_approval",
        return_value=(True, VI_PERMISSION_ASK),
    ) as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "解析 {}".format(vi_path),
            [],
            [],
        )

    assert denied == []
    approval.assert_called_once()
    assert conversation["approved_vi_paths"] == [str(vi_path.resolve())]

    with patch.object(app, "_request_vi_access_approval") as approval:
        app._prepare_vi_access_approvals(
            conversation,
            "重新解析 {}".format(vi_path),
            [],
            [],
        )
    approval.assert_not_called()


def test_remembered_subvi_basename_is_offered_for_approval_and_can_be_denied(
    tmp_path,
):
    """请求批准 still gates a subVI referenced only by its file name."""

    child = tmp_path / "Remembered Child.vi"
    child.write_bytes(b"")
    conversation = {
        "messages": [
            {"kind": "tool_memory", "subvi_paths": [str(child.resolve())]}
        ],
        "vi_permission_mode": VI_PERMISSION_ASK,
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(
        app,
        "_request_vi_access_approval",
        return_value=(False, VI_PERMISSION_ASK),
    ) as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "解释 Remembered Child.vi 的功能",
            [],
            [],
        )

    assert denied == [str(child.resolve())]
    approval.assert_called_once_with([str(child.resolve())], VI_PERMISSION_ASK)
    assert conversation["approved_vi_paths"] == []


def test_auto_permission_approves_subvis_found_inside_a_parsed_vi(tmp_path):
    """替我审批 is the elevated mode: discovered subVIs need no second consent.

    They are read-only reads of dependencies of a VI the user already had
    parsed, so re-asking per file was pure friction.
    """

    child = tmp_path / "Remembered Child.vi"
    child.write_bytes(b"")
    conversation = {
        "messages": [
            {"kind": "tool_memory", "subvi_paths": [str(child.resolve())]}
        ],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
        "vi_permission_mode": VI_PERMISSION_AUTO,
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(app, "_request_vi_access_approval") as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "解释 Remembered Child.vi 的功能",
            [],
            [],
        )

    assert denied == []
    approval.assert_not_called()
    assert conversation["approved_vi_paths"] == [str(child.resolve())]


def test_full_permission_approves_indirect_subvi_without_prompt(tmp_path):
    child = tmp_path / "Indirect Child.vi"
    child.write_bytes(b"")
    conversation = {
        "messages": [
            {"kind": "tool_memory", "subvi_paths": [str(child.resolve())]}
        ],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
        "vi_permission_mode": VI_PERMISSION_FULL,
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(app, "_request_vi_access_approval") as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "解释 Indirect Child.vi 的功能",
            [],
            [],
        )

    assert denied == []
    approval.assert_not_called()
    assert conversation["approved_vi_paths"] == [str(child.resolve())]


def test_auto_permission_approves_collectively_confirmed_subvis(tmp_path):
    first = tmp_path / "First Child.vi"
    second = tmp_path / "Second Child.vi"
    first.write_bytes(b"")
    second.write_bytes(b"")
    paths = [str(first.resolve()), str(second.resolve())]
    conversation = {
        "messages": [
            {"kind": "tool_memory", "subvi_paths": paths},
            {
                "role": "assistant",
                "content": "将读取：`{}`、`{}`".format(*paths),
            },
        ],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
        "vi_permission_mode": VI_PERMISSION_AUTO,
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(app, "_request_vi_access_approval") as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "已提供权限，可以继续解析这些子VI",
            [],
            [],
        )

    assert denied == []
    approval.assert_not_called()
    assert conversation["approved_vi_paths"] == paths


def test_auto_permission_approves_read_only_vi_without_prompt(tmp_path):
    vi_path = tmp_path / "Auto Approved.vi"
    vi_path.write_bytes(b"")
    conversation = {
        "messages": [],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
        "vi_permission_mode": VI_PERMISSION_AUTO,
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(app, "_request_vi_access_approval") as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "解析 {}".format(vi_path),
            [],
            [],
        )

    assert denied == []
    approval.assert_not_called()
    assert conversation["approved_vi_paths"] == [str(vi_path.resolve())]


def test_polymorphic_instance_is_auto_approved_under_auto_mode(tmp_path):
    """The reported failure, end to end.

    Instances appear in no diagram, so they never entered tool memory and could
    not become approval candidates: no dialog appeared in any permission mode and
    the tool simply denied.  Expanding the wrapper registers them as discovered
    subVIs, which 替我审批 then approves without a prompt.
    """

    subvis = tmp_path / "subVIs"
    subvis.mkdir()
    wrapper = tmp_path / "SaveTo_I32Data.vi"
    names = ["Save_I32.vi", "Save_I32_Array.vi"]
    table = b"RSRC"
    for name in names:
        table += bytes([len(name)]) + name.encode()
        (subvis / name).write_bytes(b"")
    wrapper.write_bytes(table)
    caller = tmp_path / "Caller.vi"
    caller.write_bytes(b"")

    pseudo = 'out=vibridge.polymorphicSubVI(r"{}",selection=1,inputs=[a])\n'.format(
        wrapper
    )
    remembered = discover_existing_subvi_paths(caller, pseudo)
    assert str(subvis / "Save_I32_Array.vi") in remembered

    conversation = {
        "messages": [{"kind": "tool_memory", "subvi_paths": remembered}],
        "approved_vi_paths": [],
        "approved_vi_folders": [],
        "vi_permission_mode": VI_PERMISSION_AUTO,
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(app, "_request_vi_access_approval") as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "Save_I32_Array.vi，解析这个实例vi",
            [],
            [],
        )

    assert denied == []
    approval.assert_not_called()
    assert conversation["approved_vi_paths"] == [
        str((subvis / "Save_I32_Array.vi").resolve())
    ]


def test_conversation_access_policy_reaches_the_request_registry(tmp_path):
    """回归：会话策略必须下发到按请求重建的注册表。

    注册表曾以构造默认值（ask + 空已批集合）直接上线，UI 选的
    “完全访问权限”到不了 _grant_agent_initiated —— 代理自行发起的
    读取（子 VI）一律 PermissionError(VI_NOT_AUTHORIZED)。
    """

    approved = tmp_path / "Approved Main.vi"
    approved.write_bytes(b"RSRC")
    unnamed = tmp_path / "Unrelated.vi"
    unnamed.write_bytes(b"RSRC")
    conversation = {
        "vi_permission_mode": VI_PERMISSION_FULL,
        "approved_vi_paths": [str(approved.resolve())],
        "approved_vi_folders": [],
    }
    registry = DesktopToolRegistry(output_root=tmp_path / "out")
    app = object.__new__(LVAgentDesktop)
    app.root = None

    app._apply_conversation_access_policy(conversation, registry)
    registry.authorize_from_messages(
        [{"role": "user", "content": "解析 {}".format(approved)}]
    )

    assert registry.permission_mode == VI_PERMISSION_FULL
    # 完全访问：从未在任何消息中出现过的 VI 也能由代理自行发起读取。
    assert registry._validated_vi_path(str(unnamed)) == unnamed.resolve()
    assert registry._validated_vi_path(str(approved)) == approved.resolve()

    # 请求批准口径：仅会话已批路径可达，未提及路径仍被拒。
    conversation["vi_permission_mode"] = VI_PERMISSION_ASK
    ask_registry = DesktopToolRegistry(output_root=tmp_path / "out")
    app._apply_conversation_access_policy(conversation, ask_registry)
    ask_registry.authorize_from_messages(
        [{"role": "user", "content": "解析 {}".format(approved)}]
    )

    assert ask_registry.permission_mode == VI_PERMISSION_ASK
    assert ask_registry._validated_vi_path(str(approved)) == approved.resolve()
    with pytest.raises(PermissionError):
        ask_registry._validated_vi_path(str(unnamed))


def test_full_mode_subvi_read_survives_the_send_pipeline(tmp_path):
    """端到端复现报告缺陷：完全访问权限下批量读取子 VI 不再未授权。

    发送前 _prepare_vi_access_approvals 落策略 → _apply_conversation_
    access_policy 下发注册表 → authorize_from_messages 按上下文重建
    allowed 集合，三步串联后子 VI 读取必须成功。
    """

    main = tmp_path / "Main.vi"
    main.write_bytes(b"RSRC")
    child = tmp_path / "Child.vi"
    child.write_bytes(b"RSRC")
    conversation = {
        "messages": [
            {
                "role": "system",
                "content": "上轮 tool memory",
                "kind": "tool_memory",
                "local_path": str(main.resolve()),
                "subvi_paths": [str(child.resolve())],
            }
        ],
        "approved_vi_paths": [str(main.resolve())],
        "approved_vi_folders": [],
        "vi_permission_mode": VI_PERMISSION_FULL,
    }
    app = object.__new__(LVAgentDesktop)
    app.root = None

    with patch.object(app, "_request_vi_access_approval") as approval:
        denied = app._prepare_vi_access_approvals(
            conversation,
            "解析 {} 的子 VI {}".format(main, child),
            [],
            [],
        )

    assert denied == []
    approval.assert_not_called()

    registry = DesktopToolRegistry(output_root=tmp_path / "out")
    app._apply_conversation_access_policy(conversation, registry)
    registry.authorize_from_messages(conversation["messages"])

    assert registry._validated_vi_path(str(child)) == child.resolve()


def test_permission_dialog_offers_three_conversation_modes():
    root = _hidden_root()
    dialog = ViPermissionDialog(root, VI_PERMISSION_ASK)
    dialog.withdraw()
    root.update_idletasks()

    assert set(dialog.mode_buttons) == {
        VI_PERMISSION_ASK,
        VI_PERMISSION_AUTO,
        VI_PERMISSION_FULL,
    }
    assert "请求批准" in dialog.mode_buttons[VI_PERMISSION_ASK].cget("text")
    assert "替我审批" in dialog.mode_buttons[VI_PERMISSION_AUTO].cget("text")
    assert "完全访问权限" in dialog.mode_buttons[VI_PERMISSION_FULL].cget("text")
    dialog.destroy()
    root.destroy()


def test_settings_dialog_never_binds_saved_plaintext_key_to_widget():
    with TemporaryDirectory() as folder, patch(
        "lv_trans.desktop_client.app_data_dir",
        return_value=Path(folder),
    ):
        root = _hidden_root()
        app = LVAgentDesktop(root)
        app.settings.api_key = "runtime-secret"
        dialog = SettingsDialog(root, app.settings, lambda _settings: None)
        dialog.withdraw()
        root.update_idletasks()

        assert dialog.api_key.get() == ""
        assert dialog.key_entry.cget("show") == "●"
        assert not hasattr(dialog, "show_key")
        assert not hasattr(dialog, "vi_batch_size")
        assert tuple(dialog.provider_select.cget("values")) == (
            "GLM",
            "GPT",
            "DeepSeek",
        )
        assert "内置管理" in dialog.endpoint_note.cget("text")
        dialog.provider.set("DeepSeek")
        dialog._provider_changed()
        assert dialog.model.get() == "deepseek-v4-flash"
        dialog.destroy()
        app._close()


def test_settings_dialog_preserves_custom_model_name_and_saves_on_close():
    with TemporaryDirectory() as folder, patch(
        "lv_trans.desktop_client.app_data_dir",
        return_value=Path(folder),
    ):
        root = _hidden_root()
        app = LVAgentDesktop(root)
        app.settings.model = "glm-5.3"
        saved = []
        dialog = SettingsDialog(root, app.settings, saved.append)
        dialog.withdraw()
        root.update_idletasks()

        # 手动输入的自定义模型名不得被提供商切换的预设默认值覆盖。
        dialog.model.set("glm-5.3")
        dialog.provider.set("GLM")
        dialog._provider_changed()
        assert dialog.model.get() == "glm-5.3"

        # 属于其他提供商的已知模型（如 DeepSeek）仍跟随切换重置；
        # 同提供商下的已知别名（glm-5.2 → GLM）保持不动。
        dialog.model.set("deepseek-reasoner")
        dialog._provider_changed()
        assert dialog.model.get() == "glm-5.3"
        dialog.model.set("glm-5.2")
        dialog._provider_changed()
        assert dialog.model.get() == "glm-5.2"

        # 窗口 X 关闭与"保存并使用"等效，编辑结果不再丢失。
        dialog.model.set("glm-5.3")
        assert dialog._save is not None
        dialog._save()
        assert [settings.model for settings in saved] == ["glm-5.3"]
        saved_settings = saved[0]
        assert isinstance(saved_settings, type(app.settings))
        dialog.destroy()
        app._close()
        # 落盘后重新加载，模型名仍是 glm-5.3（保存路径 round-trip）。
        reloaded = type(app.settings).load()
        assert reloaded.model == "glm-5.3"


def test_settings_dialog_and_apply_known_model_preserve_forwarder_base_url():
    from lv_trans.desktop_client import apply_known_model as apply_model

    forwarder = "http://192.168.20.3:7000/v1"
    # 三方代理端点 + 代理签发的 key：切模型/保存设置都不得改回官方地址。
    settings = ModelSettings(
        provider="GLM",
        base_url=forwarder,
        model="glm-5.2",
        api_key="proxy-secret",
    )
    apply_model(settings, "glm-5.3")
    assert settings.base_url == forwarder
    assert settings.model == "glm-5.3"
    assert settings.api_key == "proxy-secret"

    with TemporaryDirectory() as folder, patch(
        "lv_trans.desktop_client.app_data_dir",
        return_value=Path(folder),
    ):
        root = _hidden_root()
        app = LVAgentDesktop(root)
        saved = []
        dialog = SettingsDialog(root, app.settings, saved.append)
        dialog.withdraw()
        root.update_idletasks()

        dialog.base_url.set(forwarder)
        dialog.model.set("glm-5.3")
        dialog._save()

        assert saved[0].base_url == forwarder
        assert type(app.settings).load().base_url == forwarder


def test_stop_signals_labview_registry_and_active_model_stream():
    class Registry:
        calls = 0

        def cancel_current(self):
            self.calls += 1
            return True

    class Client:
        calls = 0

        def cancel(self):
            self.calls += 1

    class Button:
        config = {}

        def configure(self, **kwargs):
            self.config.update(kwargs)

    class Root:
        scheduled = []

        def after(self, delay, callback):
            self.scheduled.append((delay, callback))

    app = object.__new__(LVAgentDesktop)
    app.busy = True
    app.stop_event = threading.Event()
    app.tool_registry = Registry()
    app.request_client = Client()
    app.stop_button = Button()
    app.root = Root()

    app._stop()

    assert app.stop_event.is_set()
    assert app.tool_registry.calls == 1
    assert app.request_client.calls == 1
    assert app.stop_button.config == {"text": "正在停止…", "state": "disabled"}
    assert app.root.scheduled[0][0] == 2500


def test_internal_vi_section_events_are_not_rendered_or_persisted():
    class Events:
        def __init__(self):
            self.items = []

        def put(self, item):
            self.items.append(item)

    app = object.__new__(LVAgentDesktop)
    app.events = Events()
    value = {
        "vi_path": r"C:\Project\Long Logic.vi",
        "offset": 41017,
        "next_offset": 45017,
        "section_text": "内部读取内容",
    }

    app._queue_tool_event("start", "read_vi_section", value)
    app._queue_tool_event("done", "read_vi_section", value)

    assert app.events.items == []


def test_subvi_agent_analysis_tool_events_render_dedicated_labels():
    class Events:
        def __init__(self):
            self.items = []

        def put(self, item):
            self.items.append(item)

    app = object.__new__(LVAgentDesktop)
    app.events = Events()
    vi_path = r"C:\Project\Leaf.vi"

    app._queue_tool_event("start", "subvi_agent_analysis", {
        "vi_paths": [vi_path],
        "vi_names": ["Leaf"],
        "total": 1,
    })
    app._queue_tool_event("progress", "subvi_agent_analysis", {
        "vi_path": vi_path,
        "vi_name": "Leaf",
        "current": 2,
        "total": 5,
    })
    app._queue_tool_event("done", "subvi_agent_analysis", {
        "vi_path": vi_path,
        "ok": True,
        "coverage_complete": True,
    })
    app._queue_tool_event("done", "inspect_vi_batch", {
        "ok": True,
        "results": [],
    })

    texts = [item[1] for item in app.events.items if item[0] == "tool"]
    assert any("正在子Agent解析子VI" in text for text in texts)
    assert any("↳ 2/5：Leaf.vi" in text for text in texts)
    assert any("✓ 已完成子Agent解析子VI" in text for text in texts)
    assert any("批量读取 VI" in text for text in texts)
    assert not any("执行本地工具" in text for text in texts)
    # done 事件自动落 tool_memory：成功带 vi_path → 跨会话视为已读
    memories = [
        item[1] for item in app.events.items if item[0] == "tool_memory"
    ]
    assert memories[0]["tool_name"] == "subvi_agent_analysis"
    assert memories[0]["local_path"] == vi_path


# ===== tests/test_desktop_runtime.py =====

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


# ===== tests/test_desktop_tools.py =====

def test_extract_vi_paths_handles_quoted_and_bare_windows_paths():
    text = (
        r"先看 `D:\LabVIEW Examples\Waveform Create.vi`，"
        "\n"
        r"再检查 C:\Project\Sub VI\Second.vi。"
    )
    assert extract_vi_paths(text) == [
        r"D:\LabVIEW Examples\Waveform Create.vi",
        r"C:\Project\Sub VI\Second.vi",
    ]


def test_extract_vi_path_before_chinese_possessive_suffix():
    text = r"这个vi中的子vi C:\StarSim FPGA\Source\6020Trans\subVIs\ZynqIP_Trans_save_I32_array.vi的功能是什么"
    expected = [
        r"C:\StarSim FPGA\Source\6020Trans\subVIs\ZynqIP_Trans_save_I32_array.vi"
    ]
    assert extract_vi_paths(text) == expected
    assert extract_vi_paths(
        text.replace("的功能是什么", "=真实存在的文件")
    ) == expected


def test_discovers_existing_subvi_paths_from_base_path_pseudo(tmp_path):
    parent = tmp_path / "Parent.vi"
    child = tmp_path / "Child.vi"
    parent.write_bytes(b"")
    child.write_bytes(b"")
    pseudo = '#BASE_PATH: {}\nvalue = vibridge.subvi(BASE_PATH + r"\\Child.vi")'.format(
        tmp_path
    )

    assert discover_existing_subvi_paths(parent, pseudo) == [str(child.resolve())]


def test_extract_vi_folder_paths_only_accepts_desktop_folder_marker():
    text = (
        r"本地 VI 文件夹：`D:\StarSim\Circuit Analysis`"
        "\n递归发现 10 个 VI。"
    )
    assert extract_vi_folder_paths(text) == [r"D:\StarSim\Circuit Analysis"]


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("解析这个 VI", None),
        ("请转换这个 VI", None),
        ("转换为 Python", "python"),
        ("生成Python代码", "python"),
        ("生成 Python 代码", "python"),
        ("生成C代码", "c"),
        ("转换为 C 语言", "c"),
        ("convert to C", "c"),
        ("转换为 Python 或 C", "c"),
        (r"解析 C:\Project\Parameter Convert.vi", None),
        ("解析这个 C 语言转换逻辑", None),
    ],
)
def test_requested_conversion_target_requires_explicit_action_and_language(
    prompt,
    expected,
):
    assert requested_conversion_target(prompt) == expected


def test_registry_exposes_inspect_and_convert_tools():
    names = [item["function"]["name"] for item in DesktopToolRegistry.schemas()]
    assert names == [
        "inspect_vi",
        "convert_vi",
        "inspect_vi_folder",
        "read_vi_section",
        "convert_vi_folder",
        "inspect_vi_batch",
        "convert_vi_batch",
    ]


def test_registry_hides_and_rejects_conversion_for_inspection_request():
    with TemporaryDirectory() as folder:
        vi_path = Path(folder) / "Parameter Convert.vi"
        vi_path.write_bytes(b"")
        registry = DesktopToolRegistry(output_root=Path(folder) / "output")
        registry.set_user_approved_paths([str(vi_path)])
        registry.authorize_from_messages(
            [
                {
                    "role": "user",
                    "content": "把 `{}` 转换为 C".format(vi_path),
                },
                {"role": "assistant", "content": "上一轮已处理。"},
                {"role": "user", "content": "现在只解析 `{}`".format(vi_path)},
            ]
        )

        names = [
            item["function"]["name"]
            for item in registry.available_schemas()
        ]
        # Read-only tools (含按路径列表批量解析) 保留；仅转换类工具被隐藏。
        assert names == [
            "inspect_vi",
            "inspect_vi_folder",
            "read_vi_section",
            "inspect_vi_batch",
        ]
        with pytest.raises(PermissionError, match="禁止自动转换"):
            registry.execute(
                "convert_vi",
                {"vi_path": str(vi_path), "target": "c"},
            )


def test_registry_limits_conversion_tool_to_explicit_current_target():
    with TemporaryDirectory() as folder:
        vi_path = Path(folder) / "allowed.vi"
        vi_path.write_bytes(b"")
        registry = DesktopToolRegistry(output_root=Path(folder) / "output")
        registry.set_user_approved_paths([str(vi_path)])
        registry.authorize_from_messages(
            [
                {"role": "user", "content": "解析 `{}`".format(vi_path)},
                {"role": "assistant", "content": "已解析。"},
                {"role": "user", "content": "把上述 VI 转换为 Python"},
            ]
        )

        schemas = registry.available_schemas()
        conversion = next(
            item
            for item in schemas
            if item["function"]["name"] == "convert_vi"
        )
        target = conversion["function"]["parameters"]["properties"]["target"]
        assert target["enum"] == ["python"]
        assert target["default"] == "python"

        with pytest.raises(PermissionError, match="禁止改为 c"):
            registry.execute(
                "convert_vi",
                {"vi_path": str(vi_path), "target": "c"},
            )
        with patch.object(
            registry,
            "_convert_vi",
            return_value={"tool": "convert_vi", "ok": True},
        ):
            assert registry.execute(
                "convert_vi",
                {"vi_path": str(vi_path)},
            )["ok"]


def test_registry_only_allows_vi_paths_explicitly_supplied_by_user():
    with TemporaryDirectory() as folder:
        allowed = Path(folder) / "allowed.vi"
        other = Path(folder) / "other.vi"
        allowed.write_bytes(b"")
        other.write_bytes(b"")
        registry = DesktopToolRegistry(output_root=Path(folder) / "output")
        registry.authorize_from_messages(
            [{"role": "user", "content": "读取 `{}`".format(allowed)}]
        )
        with patch.object(
            registry,
            "_inspect_vi",
            return_value={"tool": "inspect_vi", "ok": True},
        ):
            assert registry.execute("inspect_vi", {"vi_path": str(allowed)})["ok"]
            with pytest.raises(PermissionError):
                registry.execute("inspect_vi", {"vi_path": str(other)})

        registry.set_user_approved_paths([str(allowed)])
        registry.authorize_from_messages(
            [{"role": "user", "content": "读取 `{}`".format(allowed)}]
        )

        with patch.object(
            registry,
            "_inspect_vi",
            return_value={"tool": "inspect_vi", "ok": True},
        ):
            assert registry.execute("inspect_vi", {"vi_path": str(allowed)})["ok"]
            with pytest.raises(PermissionError):
                registry.execute("inspect_vi", {"vi_path": str(other)})


def test_registry_batch_inspects_every_vi_in_authorized_folder():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        nested = root / "nested"
        nested.mkdir()
        (root / "one.vi").write_bytes(b"")
        (nested / "two.VI").write_bytes(b"")
        registry = DesktopToolRegistry(output_root=root / "output")
        registry.set_user_approved_paths([], [str(root)])
        registry.authorize_from_messages(
            [{"role": "user", "content": "本地 VI 文件夹：`{}`".format(root)}]
        )
        progress = []
        registry.set_progress_callback(
            lambda phase, name, value: progress.append((phase, name, value))
        )

        def inspect(vi_path, agent=None):
            return {
                "tool": "inspect_vi",
                "vi_path": str(vi_path),
                "ok": True,
                "degraded": False,
                "subvi_info": "connector",
                "pseudo_code": "pseudo",
                "errors": [],
                "error_codes": [],
            }

        with patch.object(registry, "_inspect_vi", side_effect=inspect):
            result = registry.execute(
                "inspect_vi_folder",
                {"folder_path": str(root), "recursive": True},
            )

        assert result["ok"]
        assert result["total_files"] == 2
        assert result["processed_files"] == 2
        assert result["succeeded"] == 2
        assert Path(result["report_file"]).is_file()
        assert [event[2]["stage"] for event in progress] == [
            "extract",
            "extract",
            "parse",
            "parse",
        ]
        assert [event[2]["current"] for event in progress] == [1, 2, 1, 2]
        assert all(event[0] == "progress" for event in progress)


def test_tool_result_text_does_not_send_full_source_or_pseudo_to_model():
    text = tool_result_text(
        {
            "source_file": r"D:\output\demo.py",
            "generated_source": "a" * 20000,
            "pseudo_code": "b" * 20000,
            "c_sources": {r"D:\output\demo.c": "c" * 20000},
        },
        max_chars=8000,
    )

    assert len(text) <= 8100
    assert r"D:\\output\\demo.py" in text
    assert "a" * 5000 not in text
    assert '"chars": 20000' in text


def test_registry_attaches_auto_closed_dialog_summary(monkeypatch):
    class Guard:
        handled_log = ["class=#32770 title=Authentication"]

        @staticmethod
        def handled_since(index):
            return Guard.handled_log[index:]

    registry = DesktopToolRegistry()
    monkeypatch.setattr(
        DesktopToolRegistry,
        "_dialog_guard",
        classmethod(lambda _cls: Guard()),
    )
    result = registry._attach_dialog_summary({"ok": False}, 0)

    assert result["labview_dialogs_auto_closed"] == 1
    assert "Authentication" in result["labview_dialog_notices"][0]


def test_registry_stop_reaches_active_labview_client_immediately():
    class Client:
        event = None
        requested = 0
        forced = 0

        def set_cancel_event(self, event):
            self.event = event

        def request_cancel(self):
            self.requested += 1
            self.event.set()

        def force_cancel(self):
            self.forced += 1
            self.event.set()

    registry = DesktopToolRegistry()
    event = threading.Event()
    registry.set_stop_event(event)
    client = Client()
    registry._activate_client(client)

    assert registry.cancel_current()
    assert event.is_set()
    assert client.requested == 1
    assert registry.cancel_current(force=True)
    assert client.forced == 1

    registry._release_client(client)
    assert not registry.cancel_current()


# ---- 共享 SDK 签名缓存：会话内共享 + 落盘持久 + mtime 失效（仅复用签名）----

def _make_signature(path):
    from lv_trans.sdk.library import ParamSignature, SubVISignature

    return SubVISignature(
        path=str(path),
        description="cached",
        params=[ParamSignature(name="x", label="x", type_name="I32")],
        returns=[ParamSignature(name="y", label="y", type_name="F64", is_indicator=True)],
    )


def _has_sig_for(reg, vi_path):
    target = DesktopToolRegistry._norm_vi_path(str(vi_path))
    return any(
        DesktopToolRegistry._norm_vi_path(str(k)) == target
        for k in reg._sdk.subvi_signatures
    )


def test_sdk_cache_persists_and_loads_signatures_only():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Sub.vi"
        vi.write_bytes(b"v1")
        reg1 = DesktopToolRegistry(output_root=root)
        reg1._sdk.subvi_signatures[str(vi)] = _make_signature(vi)
        # converted_functions 不应跨会话回灌（仅复用签名）
        reg1._sdk.converted_functions[str(vi).lower()] = {"vi_name": "Sub"}
        reg1._snapshot_signature_mtimes()
        reg1._save_sdk_cache()

        # 模拟下个会话：新 registry 从同一缓存目录加载
        reg2 = DesktopToolRegistry(output_root=root)
        assert _has_sig_for(reg2, vi)
        assert not reg2._sdk.converted_functions


def test_sdk_cache_invalidates_when_vi_mtime_advances():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Sub.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        reg._sdk.subvi_signatures[str(vi)] = _make_signature(vi)
        reg._snapshot_signature_mtimes()

        # 模拟 VI 被外部编辑：内容变化 + mtime 明确推后
        future = time.time() + 1000
        vi.write_bytes(b"v2-edited")
        os.utime(str(vi), (future, future))

        reg._invalidate_stale_signatures()
        assert not _has_sig_for(reg, vi)


def test_sdk_cache_keeps_entry_when_vi_unchanged():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Sub.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        reg._sdk.subvi_signatures[str(vi)] = _make_signature(vi)
        reg._snapshot_signature_mtimes()
        before = dict(reg._sdk.subvi_signatures)

        reg._invalidate_stale_signatures()  # mtime 未变 → 保留
        assert _has_sig_for(reg, vi)
        assert reg._sdk.subvi_signatures == before


# ---- inspect→convert 伪代码复用：跳过重复 COM 提取（cache key 含 mtime+size）----

def test_cached_extraction_reuses_inspected_pseudo_and_subvi_info():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        key = DesktopToolRegistry._inspection_cache_key(vi)
        reg._inspect_cache[key] = {"ok": True, "canceled": False}
        reg._pseudo_source_cache[key] = "def Demo(x):\n    return x\n"
        reg._subvi_info_cache[key] = "subvi info blob"

        pseudo, subvi_info = reg._cached_extraction(vi)
        assert pseudo == "def Demo(x):\n    return x\n"
        assert subvi_info == "subvi info blob"


def test_cached_extraction_returns_none_when_vi_changed():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        key = DesktopToolRegistry._inspection_cache_key(vi)
        reg._inspect_cache[key] = {"ok": True, "canceled": False}
        reg._pseudo_source_cache[key] = "def Demo(x):\n    return x\n"

        # 编辑 VI：size + mtime 都变 → cache key 变 → 不复用（重新提取）
        future = time.time() + 1000
        vi.write_bytes(b"v2-edited-with-different-length-content")
        os.utime(str(vi), (future, future))
        assert reg._cached_extraction(vi) is None


def test_cached_extraction_skips_canceled_or_failed_inspect():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        key = DesktopToolRegistry._inspection_cache_key(vi)
        reg._pseudo_source_cache[key] = "def Demo(x):\n    return x\n"

        # 取消的 inspect 不复用（伪代码可能不完整）
        reg._inspect_cache[key] = {"ok": True, "canceled": True}
        assert reg._cached_extraction(vi) is None
        # 失败的 inspect 不复用
        reg._inspect_cache[key] = {"ok": False, "canceled": False}
        assert reg._cached_extraction(vi) is None


# ---- 解析失败不得缓存：COM 异常造成的失败不能变成粘性故障（重试可恢复）----

def _fake_agent_factory(results):
    """LvTransAgent 替身：按序弹出预设 extract 结果（替代 COM）。"""
    queue = list(results)

    class _FakeAgent:
        def __init__(self):
            self.client = SimpleNamespace(close=lambda: None)

        def extract(self, task):
            if queue:
                return queue.pop(0)
            return SimpleNamespace(pseudo_code="", subvi_info="", errors=[], error_codes=[])

    return _FakeAgent


def test_inspect_vi_does_not_cache_failure():
    fail = SimpleNamespace(
        pseudo_code="", subvi_info="", errors=["COM blocked by dialog"], error_codes=["E1"]
    )
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        reg.set_stop_event(threading.Event())
        with patch("lv_trans.desktop_tools.LvTransAgent", _fake_agent_factory([fail])):
            payload = reg._inspect_vi(vi)
        assert payload["ok"] is False
        # 失败不入缓存 → 下次重试会重新提取（而非命中陈旧失败）
        assert not reg._inspect_cache


def test_inspect_vi_reextracts_after_failure_on_retry():
    fail = SimpleNamespace(pseudo_code="", subvi_info="", errors=["COM blocked"], error_codes=[])
    ok = SimpleNamespace(
        pseudo_code="def Demo(x):\n    return x\n", subvi_info="info", errors=[], error_codes=[]
    )
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        reg.set_stop_event(threading.Event())
        with patch("lv_trans.desktop_tools.LvTransAgent", _fake_agent_factory([fail, ok])):
            first = reg._inspect_vi(vi)
            second = reg._inspect_vi(vi)
        assert first["ok"] is False
        # 重试（阻塞已解除）→ 重新提取成功，不再返回上次的失败
        assert second["ok"] is True
        assert "return x" in second["pseudo_code"]
        key = DesktopToolRegistry._inspection_cache_key(vi)
        assert reg._inspect_cache[key]["ok"] is True


def test_inspect_vi_skips_precached_failure_and_reextracts():
    ok = SimpleNamespace(
        pseudo_code="def Demo(x):\n    return x\n", subvi_info="info", errors=[], error_codes=[]
    )
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        reg.set_stop_event(threading.Event())
        # 模拟"本次修复前"残留的同 key 陈旧失败缓存
        key = DesktopToolRegistry._inspection_cache_key(vi)
        reg._inspect_cache[key] = {"ok": False, "canceled": False, "errors": ["old COM fail"]}
        with patch("lv_trans.desktop_tools.LvTransAgent", _fake_agent_factory([ok])):
            payload = reg._inspect_vi(vi)
        assert payload["ok"] is True  # 跳过陈旧失败 → 重新提取成功
        assert reg._inspect_cache[key]["ok"] is True


def test_inspect_vi_still_caches_success():
    ok = SimpleNamespace(
        pseudo_code="def Demo(x):\n    return x\n", subvi_info="info", errors=[], error_codes=[]
    )
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        vi = root / "Demo.vi"
        vi.write_bytes(b"v1")
        reg = DesktopToolRegistry(output_root=root)
        reg.set_stop_event(threading.Event())
        with patch("lv_trans.desktop_tools.LvTransAgent", _fake_agent_factory([ok])):
            first = reg._inspect_vi(vi)
            second = reg._inspect_vi(vi)  # 应命中缓存，不再 extract
        assert first["ok"] is True
        assert second["ok"] is True  # queue 只有一个 ok；未重新 extract 说明命中了缓存


# ===== tests/test_dialog_guard.py =====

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


# ===== tests/test_long_pseudocode_paging.py =====

_MARKER = "HW_AO_Mapping_field_needle"


@pytest.fixture
def registry_paging(tmp_path, monkeypatch):
    vi_path = tmp_path / "Big.vi"
    vi_path.write_bytes(b"RSRC")
    long_pseudo = ("x" * 30000) + _MARKER + ("y" * 9000)

    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    reg.set_user_approved_paths([], [])
    reg.authorize_from_messages([])
    reg.set_permission_mode(VI_PERMISSION_AUTO)
    monkeypatch.setattr(
        DesktopToolRegistry,
        "_inspect_vi",
        lambda self, path: {"ok": True, "pseudo_code": long_pseudo},
    )
    return reg, vi_path, long_pseudo


def test_outline_indexes_nested_clusters_by_offset():
    """The reported miss: a nested cluster is where the asked-about fields live."""

    pseudo = "\n".join(
        [
            'ctl_Extra_Info=panel.addCluster(data={},is_indicator=False,label="Extra Info")',
            '_=ctl_Extra_Info.panel.addArray(data=[],is_indicator=False,label="AI_Scale")',
            'ctl_HW_AO_Mapping=ctl_Mapping_Info.panel.addCluster(data={},'
            'is_indicator=False,label="HW AO Mapping")',
            '_=ctl_HW_AO_Mapping.panel.addArray(data=[],is_indicator=False,label="Index")',
            'a,b=vibridge.subvi(r"D:\\x\\Child.vi",p)',
            "main_diagram.addCaseStructure(1)",
        ]
    )
    outline = build_pseudocode_outline(pseudo)
    by_name = {item["n"]: item for item in outline}

    assert by_name["Extra Info"]["k"] == "control"
    # ctl_X=ctl_Y.panel.addCluster is a container, not a leaf field.
    assert by_name["HW AO Mapping"]["k"] == "cluster"
    assert by_name["AI_Scale"]["k"] == "field"
    assert by_name["Child.vi"]["k"] == "subvi"
    assert any(item["k"] == "casestructure" for item in outline)
    # Offsets must land on the declaration itself.
    hit = by_name["HW AO Mapping"]
    assert pseudo[hit["o"]:].startswith("ctl_HW_AO_Mapping=")


def test_outline_keeps_containers_when_fields_overflow_the_cap():
    """Dropping every field once cost exactly the entry the user asked about."""

    lines = ['ctl_Root=panel.addCluster(data={},is_indicator=False,label="Root")']
    lines += [
        '_=ctl_Root.panel.addArray(data=[],is_indicator=False,label="f{}")'.format(i)
        for i in range(400)
    ]
    lines.append(
        'ctl_Deep=ctl_Root.panel.addCluster(data={},is_indicator=False,label="Deep")'
    )
    outline = build_pseudocode_outline("\n".join(lines))
    kinds = {item["n"]: item["k"] for item in outline}

    assert len(outline) <= 80
    assert kinds["Root"] == "control"
    assert kinds["Deep"] == "cluster"
    # Sampled fields still span the file instead of only its head.
    fields = [item for item in outline if item["k"] == "field"]
    assert fields and fields[-1]["o"] > fields[0]["o"]
    assert outline == sorted(outline, key=lambda item: item["o"])


def test_outline_survives_ahead_of_the_previews(registry_paging):
    """Truncation eats the tail; the index must not be what gets eaten."""

    reg, vi_path, long_pseudo = registry_paging
    payload = {
        "tool": "inspect_vi",
        "subvi_paths": [],
        "pseudo_outline": [{"o": 10, "k": "cluster", "n": "Needle"}],
        "pseudo_code": long_pseudo,
        "subvi_info": long_pseudo,
    }

    text = tool_result_text(payload)

    assert "pseudo_outline" in text
    assert "Needle" in text


def test_inspect_preview_is_marked_as_partial(registry_paging):
    reg, vi_path, long_pseudo = registry_paging
    compacted = _compact_model_value({"pseudo_code": long_pseudo}["pseudo_code"],
                                     key="pseudo_code")

    assert compacted["chars"] == len(long_pseudo)
    assert len(compacted["preview"]) < len(long_pseudo)
    # The model must be told how to get the rest, not just that it is truncated.
    assert "read_vi_section" in compacted["note"]


def test_paging_reaches_content_past_the_preview(registry_paging):
    reg, vi_path, long_pseudo = registry_paging

    offset = 0
    seen = ""
    for _ in range(20):
        page = reg.execute(
            "read_vi_section",
            {"vi_path": str(vi_path), "offset": offset, "max_chars": 9000},
        )
        seen += page["section_text"]
        offset = page["next_offset"]
        if page["eof"]:
            break

    assert seen == long_pseudo
    assert _MARKER in seen


def test_section_text_survives_model_compaction(registry_paging):
    """A re-trim in _compact_model_value would defeat paging entirely."""

    reg, vi_path, _ = registry_paging
    page = reg.execute(
        "read_vi_section",
        {"vi_path": str(vi_path), "offset": 29000, "max_chars": 4000},
    )

    assert _MARKER in page["section_text"]
    assert _MARKER in tool_result_text(page)


def test_offset_past_the_end_is_reported_not_crashed(registry_paging):
    reg, vi_path, long_pseudo = registry_paging

    page = reg.execute(
        "read_vi_section", {"vi_path": str(vi_path), "offset": 10 ** 9}
    )

    assert page["eof"] is True
    assert page["section_text"] == ""
    assert page["total_chars"] == len(long_pseudo)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"offset": -5}, 0),
        ({"offset": "abc"}, 0),
        ({"offset": None}, 0),
    ],
)
def test_bad_offsets_fall_back_to_the_start(registry_paging, raw, expected):
    reg, vi_path, _ = registry_paging
    page = reg.execute("read_vi_section", dict(raw, vi_path=str(vi_path)))

    assert page["offset"] == expected


def test_max_chars_is_clamped(registry_paging):
    reg, vi_path, _ = registry_paging

    huge = reg.execute(
        "read_vi_section", {"vi_path": str(vi_path), "max_chars": 10 ** 6}
    )
    tiny = reg.execute(
        "read_vi_section", {"vi_path": str(vi_path), "max_chars": 1}
    )

    assert huge["returned_chars"] <= 9000
    assert tiny["returned_chars"] >= 500


def test_paging_still_honours_the_permission_gate(tmp_path, monkeypatch):
    vi_path = tmp_path / "Unapproved.vi"
    vi_path.write_bytes(b"RSRC")
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    reg.set_user_approved_paths([], [])
    reg.authorize_from_messages([])
    reg.set_permission_mode("ask")

    with pytest.raises(PermissionError):
        reg.execute("read_vi_section", {"vi_path": str(vi_path)})


@pytest.mark.parametrize(
    "text",
    [
        "我需要进一步解析子 VI 来整理完整逻辑。让我检查直接依赖的子 VI。",
        "好的，接下来我会逐个读取这 4 个子 VI。",
        "正在读取核心子 VI…",
    ],
)
def test_announced_reads_are_detected(text):
    assert announces_pending_tool_work(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "以上就是完整的代码逻辑整理，四个数组均已说明。",
        "该 VI 只对 AI/AO 的 scale 与 offset 做校准，其余字段原样透传。",
        "",
    ],
)
def test_finished_answers_are_not_nudged(text):
    assert announces_pending_tool_work(text) is False

def test_complete_coverage_ledger_lists_every_unseen_range(registry_paging):
    reg, vi_path, long_pseudo = registry_paging
    reg._record_inspection(
        vi_path,
        {
            "pseudo_code": long_pseudo,
            "pseudo_total_chars": len(long_pseudo),
            "subvi_paths": [],
        },
    )

    report = reg.pseudocode_coverage()[0]

    assert report["covered_chars"] == 2400
    assert report["coverage_complete"] is False
    assert report["missing_ranges"][0] == {"offset": 2400, "max_chars": 9000}
    assert sum(item["max_chars"] for item in report["missing_ranges"]) == (
        len(long_pseudo) - 2400
    )

    for request in list(report["missing_ranges"]):
        reg.execute("read_vi_section", {"vi_path": str(vi_path), **request})

    completed = reg.pseudocode_coverage()[0]
    assert completed["covered_chars"] == len(long_pseudo)
    assert completed["coverage_percent"] == 100.0


def test_mark_subvi_analyzed_clears_pending_and_marks_full_coverage(tmp_path):
    """子 Agent 分析完成的子 VI：清 pending + 覆盖台账直接记满，不再催主上下文。"""
    main, child = _write_vis(tmp_path, ["Main.vi", "Child Sub.vi"])
    registry = _registry(VI_PERMISSION_AUTO, tmp_path / "out")
    registry._record_inspection(
        main,
        {"pseudo_code": "main = 1\n", "subvi_paths": [str(child)]},
    )

    assert registry.pending_subvi_paths() == [str(child)]

    registry.mark_subvi_analyzed(child, 42000)

    assert registry.pending_subvi_paths() == []
    reports = {
        report["vi_path"]: report
        for report in registry.pseudocode_coverage()
    }
    child_report = reports[str(child)]
    assert child_report["total_chars"] == 42000
    assert child_report["covered_chars"] == 42000
    assert child_report["coverage_complete"] is True
    assert child_report["missing_ranges"] == []


def test_full_source_cache_keeps_code_beyond_tool_preview_limit(registry_paging):
    reg, vi_path, _ = registry_paging
    long_pseudo = ("a" * 65000) + "TAIL_BRANCH_NEEDLE" + ("z" * 2000)
    revision = reg._inspection_cache_key(vi_path)
    reg._pseudo_source_cache[revision] = long_pseudo

    page = reg.execute(
        "read_vi_section",
        {"vi_path": str(vi_path), "offset": 64000, "max_chars": 4000},
    )

    assert "TAIL_BRANCH_NEEDLE" in page["section_text"]
    assert page["total_chars"] == len(long_pseudo)
    assert page["coverage"]["coverage_complete"] is False


# ===== tests/test_pending_reads_and_budget.py =====

@pytest.fixture
def registry(tmp_path, monkeypatch):
    main = tmp_path / "Main.vi"
    child_a = tmp_path / "Child A.vi"
    child_b = tmp_path / "Child B.vi"
    for item in (main, child_a, child_b):
        item.write_bytes(b"RSRC")

    payloads = {
        main.name: [str(child_a), str(child_b)],
        child_a.name: [],
        child_b.name: [],
    }

    def fake_inspect(self, vi_path):
        payload = {
            "tool": "inspect_vi",
            "vi_path": str(vi_path),
            "ok": True,
            "pseudo_code": "x" * 500,
            "subvi_paths": payloads[Path(vi_path).name],
        }
        self._record_inspection(Path(vi_path), payload)
        return payload

    monkeypatch.setattr(DesktopToolRegistry, "_inspect_vi", fake_inspect)
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    reg.set_user_approved_paths([], [])
    reg.authorize_from_messages([])
    reg.set_permission_mode(VI_PERMISSION_AUTO)
    return reg, main, child_a, child_b


def test_recursive_logic_tree_autobuild_is_gated_by_permission_and_root(
    registry,
    monkeypatch,
):
    reg, main, child_a, _ = registry
    calls = []

    class FakeTree:
        artifact_path = str(main.parent / "out" / "Main.vi_logic_tree.json")
        total = 2
        succeeded = 2
        degraded = 0
        failed = 0
        skipped = 0
        truncated_reason = ""
        nodes_by_path = {
            "main": SimpleNamespace(vi_path=str(main)),
            "child": SimpleNamespace(vi_path=str(child_a)),
        }

        def compact_text(self):
            return "Main.vi\n  ChildA.vi: child role"

    class FakeCoordinator:
        def __init__(self, _output_root):
            pass

        def parse_recursively(self, request, *, stop_event=None):
            calls.append((request, stop_event))
            return FakeTree()

    monkeypatch.setattr(
        "lv_trans.desktop_tools.RecursiveParseCoordinator",
        FakeCoordinator,
    )
    result = SimpleNamespace(pseudo_code="root", subvi_info="SubVI: ChildA.vi")

    tree = reg._build_logic_tree(main, result, object())

    assert tree is not None
    assert tree["logic_tree_paths"] == [str(child_a)]
    assert calls[0][0].main_vi_path == str(main)
    assert calls[0][0].execution_mode == "auto"

    reg._record_inspection(
        main,
        {"pseudo_code": "root", "subvi_paths": [str(child_a)]},
    )
    assert reg._should_build_logic_tree(child_a) is False

    reg.set_permission_mode("ask")
    assert reg._build_logic_tree(main, result, object()) is None
    assert len(calls) == 1

    # 请求批准模式只要主 VI 已明确批准，其真实调用图后代属于同一解析任务；
    # 递归子 Agent 自行读取，不再要求用户逐个提交子 VI。
    reg.set_user_approved_paths([str(main)], [])
    reg.authorize_from_messages([])
    tree = reg._build_logic_tree(main, result, object())
    assert tree is not None
    assert len(calls) == 2


def test_recursive_logic_tree_retries_child_after_com_timeout(tmp_path):
    main, child = _write_vis(tmp_path, ["Main.vi", "Child.vi"])
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    calls = []
    child_attempts = 0

    class FakeAgent:
        def extract(self, task):
            nonlocal child_attempts
            calls.append(task.vi_path.name)
            if task.vi_path == child:
                child_attempts += 1
                if child_attempts == 1:
                    return SimpleNamespace(
                        pseudo_code="",
                        subvi_info="",
                        errors=["LabVIEW COM call timed out"],
                        error_codes=["COM_TIMEOUT"],
                    )
            return SimpleNamespace(
                pseudo_code="value = 1\n",
                subvi_info="",
                errors=[],
                error_codes=[],
            )

    restarts = []
    result = SimpleNamespace(
        pseudo_code="result = 1\n",
        subvi_info='SubVI: "{}"'.format(child),
    )
    with patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        tree = registry._build_logic_tree(main, result, FakeAgent())

    assert tree is not None
    assert calls == ["Child.vi", "Child.vi"]
    assert len(restarts) == 1
    assert "COM_TIMEOUT" in restarts[0]
    assert tree["logic_tree_stats"] == {
        "total": 2,
        "succeeded": 2,
        "degraded": 0,
        "failed": 0,
        "skipped": 0,
        "truncated_reason": "",
    }


def test_build_logic_tree_caches_child_extractions_and_writes_records(tmp_path):
    """树遍历提取的子 VI 伪代码必须留缓存 + 落 record：树外再读零 COM。"""
    main, child = _write_vis(tmp_path, ["Main.vi", "Child Sub.vi"])
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    extract_calls = []

    class FakeAgent:
        def extract(self, task):
            extract_calls.append(task.vi_path)
            return SimpleNamespace(
                pseudo_code="child_needle = 1\n",
                subvi_info="",
                errors=[],
                error_codes=[],
            )

    # 子节点经 AST dependencies（vibridge.subvi 调用）解析——与 2026-09-02
    # 带空格路径案例同路径，不再依赖 subvi_info 正则。
    result = SimpleNamespace(
        pseudo_code='result = vibridge.subvi(r"{}", left)\n'.format(child),
        subvi_info="",
    )

    tree = registry._build_logic_tree(main, result, FakeAgent())

    assert tree is not None
    assert extract_calls == [child]
    assert registry._full_pseudo_for(child) == "child_needle = 1\n"
    child_key = os.path.normcase(os.path.normpath(str(child)))
    assert registry._logic_tree_pseudo_by_path[child_key] == "child_needle = 1\n"

    record_path = Path(registry._logic_tree_record_by_path[child_key])
    assert record_path.is_file()
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["ok"] is True
    # record 里是全文（_full_pseudo_for 缓存覆盖预览截断）
    assert record["pseudo_code"] == "child_needle = 1\n"

    # 树外再读同一路径：命中 _inspect_cache，FakeAgent 不再被调用（零 COM）。
    section = registry.execute(
        "read_vi_section",
        {"vi_path": str(child), "offset": 0, "max_chars": 500},
    )
    assert extract_calls == [child]
    assert section["section_text"].startswith("child_needle")


def test_recursive_logic_tree_skips_timeouts_after_restart_budget(tmp_path, monkeypatch):
    main, timeout_a, timeout_b, good = _write_vis(
        tmp_path,
        ["Main.vi", "Timeout A.vi", "Timeout B.vi", "Good.vi"],
    )
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    monkeypatch.setenv("LV_TRANS_BATCH_MAX_RESTARTS", "1")
    calls = []

    class FakeAgent:
        def extract(self, task):
            calls.append(task.vi_path.name)
            if task.vi_path in {timeout_a, timeout_b}:
                return SimpleNamespace(
                    pseudo_code="",
                    subvi_info="",
                    errors=["LabVIEW COM call timed out"],
                    error_codes=["COM_TIMEOUT"],
                )
            return SimpleNamespace(
                pseudo_code="value = 1\n",
                subvi_info="",
                errors=[],
                error_codes=[],
            )

    restarts = []
    result = SimpleNamespace(
        pseudo_code="result = 1\n",
        subvi_info='\n'.join(
            'SubVI: "{}"'.format(path)
            for path in (timeout_a, timeout_b, good)
        ),
    )
    with patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        tree = registry._build_logic_tree(main, result, FakeAgent())

    assert tree is not None
    assert calls.count("Timeout A.vi") == 2
    assert calls.count("Timeout B.vi") == 1
    assert calls.count("Good.vi") == 1
    assert len(restarts) == 1
    assert tree["logic_tree_stats"] == {
        "total": 4,
        "succeeded": 2,
        "degraded": 0,
        "failed": 0,
        "skipped": 2,
        "truncated_reason": "",
    }


def test_unparsed_subvis_are_reported_after_the_parent_is_read(registry):
    reg, main, child_a, child_b = registry
    assert pending_subvi_reads(reg) == []

    reg.execute("inspect_vi", {"vi_path": str(main)})

    assert sorted(pending_subvi_reads(reg)) == sorted([str(child_a), str(child_b)])


def test_pending_shrinks_as_children_are_read(registry):
    reg, main, child_a, child_b = registry
    reg.execute("inspect_vi", {"vi_path": str(main)})
    reg.execute("inspect_vi", {"vi_path": str(child_a)})

    assert pending_subvi_reads(reg) == [str(child_b)]

    reg.execute("inspect_vi", {"vi_path": str(child_b)})
    assert pending_subvi_reads(reg) == []


def _memory(local_path, children):
    return {
        "role": "system",
        "kind": "tool_memory",
        "local_path": str(local_path),
        "subvi_paths": [str(child) for child in children],
        "content": "记忆",
    }


def test_pending_comes_from_tool_memory_when_the_registry_is_cold(registry):
    """The reported miss: host reused a remembered result, so nothing re-parsed.

    A fresh registry knows nothing, but the conversation plainly lists unread
    children — reading only the registry returned [] on exactly the turns that
    needed the nudge.
    """

    _, main, child_a, child_b = registry
    cold = DesktopToolRegistry(output_root=main.parent / "out")
    cold.set_permission_mode(VI_PERMISSION_AUTO)
    work = [_memory(main, [child_a, child_b])]

    assert cold.pending_subvi_paths() == []
    assert sorted(pending_subvi_reads(cold, work)) == sorted(
        [str(child_a), str(child_b)]
    )


def test_memory_marks_its_own_vi_as_already_read(registry):
    _, main, child_a, child_b = registry
    cold = DesktopToolRegistry(output_root=main.parent / "out")
    work = [_memory(main, [child_a, child_b]), _memory(child_a, [])]

    assert pending_subvi_reads(cold, work) == [str(child_b)]

    work.append(_memory(child_b, []))
    assert pending_subvi_reads(cold, work) == []


def test_recursive_logic_tree_marks_descendants_as_analyzed(registry):
    _, main, child_a, child_b = registry
    cold = DesktopToolRegistry(output_root=main.parent / "out")
    cold.set_permission_mode(VI_PERMISSION_AUTO)
    memory = persisted_tool_memory(
        "inspect_vi",
        {
            "vi_path": str(main),
            "ok": True,
            "pseudo_code": "root logic",
            "subvi_paths": [str(child_a)],
            "logic_tree": {
                "logic_tree_file": str(main.parent / "out" / "Main.vi_logic_tree.json"),
                "logic_tree_paths": [str(child_a), str(child_b)],
                "logic_tree_summary": "Main -> Child A -> Child B",
            },
        },
    )

    assert pending_subvi_reads(cold, [memory]) == []
    assert memory["logic_tree_paths"] == [str(child_a), str(child_b)]
    assert "确定性子 Agent" in str(memory["content"])


def test_pending_dedupes_across_memory_and_registry(registry):
    reg, main, child_a, child_b = registry
    reg.execute("inspect_vi", {"vi_path": str(main)})
    work = [_memory(main, [child_a, child_b])]

    pending = pending_subvi_reads(reg, work)

    assert sorted(pending) == sorted([str(child_a), str(child_b)])
    assert len(pending) == len(set(pending))


def test_path_casing_does_not_resurrect_a_read_vi(registry):
    _, main, child_a, _ = registry
    cold = DesktopToolRegistry(output_root=main.parent / "out")
    work = [
        _memory(main, [str(child_a).upper()]),
        _memory(str(child_a).lower(), []),
    ]

    assert pending_subvi_reads(cold, work) == []


def test_self_read_is_gated_on_the_permission_mode(registry):
    reg, main, child_a, _ = registry
    assert agent_may_self_read(reg) is True
    assert agent_may_analyze_discovered_subvis(reg) is True

    reg.set_permission_mode("ask")
    assert agent_may_self_read(reg) is False
    assert agent_may_analyze_discovered_subvis(reg) is False

    # 用户只批准主 VI；真实 inspection 发现的直接子 VI 由宿主自动授权，
    # 但这不会把 ask 模式扩大成任意文件自助读取。
    reg.set_user_approved_paths([str(main)], [])
    reg.authorize_from_messages(
        [{"role": "user", "content": "解析 `{}` 及子 VI".format(main)}]
    )
    reg.execute("inspect_vi", {"vi_path": str(main)})
    assert agent_may_self_read(reg) is False
    assert agent_may_analyze_discovered_subvis(reg) is True
    assert reg.execute("inspect_vi", {"vi_path": str(child_a)})["ok"] is True


def test_missing_registry_api_is_tolerated():
    assert pending_subvi_reads(object()) == []
    assert agent_may_self_read(object()) is False
    assert agent_may_analyze_discovered_subvis(object()) is False


def _section_message(offset=0, size=6000):
    return {
        "role": "tool",
        "name": "read_vi_section",
        "content": json.dumps(
            {
                "vi_path": r"D:\x\Big.vi",
                "offset": offset,
                "next_offset": offset + size,
                "section_text": "s" * size,
            },
            ensure_ascii=False,
        ),
    }


def test_sections_are_evicted_before_other_tool_output():
    section = _section_message()
    other = {"role": "tool", "name": "inspect_vi", "content": "y" * 6000}
    messages = [section, other, {"role": "user", "content": "问题"}]

    # Budget that dropping the section alone satisfies.
    _fit_messages_to_budget(messages, budget=8000)

    assert messages[0]["content"].startswith("[伪代码分段已从上下文移除")
    # The non-refetchable result keeps its content until sections are exhausted.
    assert messages[1]["content"] == "y" * 6000


def test_stub_carries_enough_to_fetch_the_same_slice_again():
    messages = [_section_message(offset=18000, size=9000)]

    _fit_messages_to_budget(messages, budget=200)

    stub = messages[0]["content"]
    assert "offset=18000" in stub
    assert r"D:\x\Big.vi" in stub
    assert "read_vi_section" in stub


def test_already_stubbed_sections_are_not_reprocessed():
    messages = [_section_message(), _section_message(offset=9000)]
    _fit_messages_to_budget(messages, budget=100)

    assert all(
        str(m["content"]).startswith("[伪代码分段已从上下文移除") for m in messages
    )
    assert all(not _is_refetchable_section(m) for m in messages)


def test_unparseable_section_still_yields_a_usable_stub():
    messages = [{"role": "tool", "name": "read_vi_section", "content": "not json" * 200}]

    _fit_messages_to_budget(messages, budget=100)

    assert messages[0]["content"].startswith("[伪代码分段已从上下文移除")
    assert "read_vi_section" in messages[0]["content"]

def test_complete_analysis_page_is_preserved_until_coverage_note_exists():
    section = _section_message(size=6000)
    section["coverage_note_pending"] = True
    assistant = {"role": "assistant", "content": "a" * 6000}
    latest = {"role": "user", "content": "继续完整解析"}
    messages = [section, assistant, latest]

    _fit_messages_to_budget(messages, budget=7600)

    assert messages[0]["content"] == section["content"]
    assert not str(messages[0]["content"]).startswith(_SECTION_STUB_HEADER)
    assert len(str(messages[1]["content"])) < 6000


# ---- 已审批主 VI 的子 VI 免二次审批 ----

def test_validated_vi_path_auto_grants_subvi_of_approved_main(tmp_path):
    from lv_trans.desktop_tools import DesktopToolRegistry, _path_key

    main = tmp_path / "Main.vi"
    main.write_bytes(b"")
    child = tmp_path / "Child.vi"
    child.write_bytes(b"")
    reg = DesktopToolRegistry(output_root=tmp_path)
    reg._permission_mode = "ask"
    reg._approved_vi_paths.add(_path_key(main))
    reg._record_inspection(
        main, {"pseudo_code": "x", "pseudo_total_chars": 1, "subvi_paths": [str(child)]}
    )
    # 子 VI 命中“已审批主 VI 的子 VI”→ 自动授权，不抛 PermissionError
    resolved = reg._validated_vi_path(str(child))
    assert resolved.resolve() == child.resolve()
    assert any("Child.vi" in entry for entry in reg._auto_granted_log)


def test_validated_vi_path_denies_subvi_of_unapproved_main(tmp_path):
    from lv_trans.desktop_tools import DesktopToolRegistry

    main = tmp_path / "Main.vi"
    main.write_bytes(b"")
    child = tmp_path / "Child.vi"
    child.write_bytes(b"")
    reg = DesktopToolRegistry(output_root=tmp_path)
    reg._permission_mode = "ask"
    # 记录了父子关系，但主 VI 未审批 → 仍拒绝
    reg._record_inspection(
        main, {"pseudo_code": "x", "pseudo_total_chars": 1, "subvi_paths": [str(child)]}
    )
    with pytest.raises(PermissionError):
        reg._validated_vi_path(str(child))


def test_validated_vi_path_denies_unrelated_path(tmp_path):
    from lv_trans.desktop_tools import DesktopToolRegistry

    other = tmp_path / "Other.vi"
    other.write_bytes(b"")
    reg = DesktopToolRegistry(output_root=tmp_path)
    reg._permission_mode = "ask"
    with pytest.raises(PermissionError):
        reg._validated_vi_path(str(other))


# ---- 齿轮设置：不再因 busy 静默忽略；异常被呈现 ----

def test_open_settings_surfaces_dialog_failure_and_ignores_busy(monkeypatch):
    import lv_trans.desktop_app as app_mod

    app = object.__new__(app_mod.LVAgentDesktop)
    app.root = None
    app.settings = None
    app._apply_settings = lambda settings: None
    app.busy = True  # 过去会被静默忽略；现在应照常尝试打开

    calls = []

    def _boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(app_mod, "SettingsDialog", _boom)
    monkeypatch.setattr(app_mod.messagebox, "showerror", lambda *a, **k: calls.append("error"))
    monkeypatch.setattr(app_mod, "log_event", lambda *a, **k: calls.append("log"))

    app._open_settings()
    assert "error" in calls  # 对话框构造失败被呈现，而非静默“点击无效”
    assert "log" in calls


def test_project_request_history_preserves_structured_vi_memory():
    subvi_paths = [r"D:\project\Leaf.vi"]
    logic_tree_paths = [r"D:\project\Main.vi", *subvi_paths]
    reasons = ["逻辑整理失败：超时"]
    critical_facts = [
        {
            "kind": "loop",
            "statement": "N=3 对应索引 0、1、2",
            "source": "显式 N=3",
            "effect": "每项展开三次",
            "evidence": "dataflow",
        }
    ]
    messages = [
        {
            "role": "system",
            "content": "LV Agent 本地工具记忆",
            "kind": "tool_memory",
            "memory_key": "subvi:leaf",
            "tool_name": "subvi_agent_analysis",
            "local_path": subvi_paths[0],
            "subvi_paths": subvi_paths,
            "logic_tree_paths": logic_tree_paths,
            "logic_tree_file": r"D:\out\Main.vi_logic_tree.json",
            "compact_summary": "叶子负责采集并输出数据",
            "critical_facts": critical_facts,
            "fact_capture_complete": True,
            "polish_status": "fallback",
            "degradation_reasons": reasons,
            "coverage_complete": True,
        },
        {
            "role": "assistant",
            "content": "本轮占位",
            "request_id": "active-request",
        },
    ]

    history = project_request_history(messages, "active-request")

    assert len(history) == 1
    memory = history[0]
    assert memory["subvi_paths"] == subvi_paths
    assert memory["logic_tree_paths"] == logic_tree_paths
    assert memory["logic_tree_file"].endswith("Main.vi_logic_tree.json")
    assert memory["compact_summary"] == "叶子负责采集并输出数据"
    assert memory["critical_facts"] == critical_facts
    assert memory["fact_capture_complete"] is True
    assert memory["polish_status"] == "fallback"
    assert memory["degradation_reasons"] == reasons
    subvi_paths.append(r"D:\project\Later.vi")
    reasons.append("later")
    critical_facts[0]["statement"] = "changed"
    assert memory["subvi_paths"] == [r"D:\project\Leaf.vi"]
    assert memory["degradation_reasons"] == ["逻辑整理失败：超时"]
    assert memory["critical_facts"][0]["statement"] == "N=3 对应索引 0、1、2"


# ---- 最终总结提示词按语义阶段组织，并保留事实覆盖 ----

def test_final_synthesis_prompt_requires_flow_focused_output():
    from lv_trans.desktop_client import (
        _FINAL_SYNTHESIS_PROMPT,
        _VI_SUMMARY_ORGANIZATION_RULES,
    )

    for keyword in (
        "顶层输入输出",
        "实际数据流",
        "语义阶段",
        "关键控制与状态",
        "LabVIEW 并行路径",
        "不得把每条伪代码或每个节点翻译成独立步骤",
        "简单 VI 可用短段落",
    ):
        assert keyword in _VI_SUMMARY_ORGANIZATION_RULES
    assert _VI_SUMMARY_ORGANIZATION_RULES in _FINAL_SYNTHESIS_PROMPT
    assert "中间变量" in _FINAL_SYNTHESIS_PROMPT
    assert "按真实顺序列出每一步" not in _FINAL_SYNTHESIS_PROMPT
    assert "各子 VI/节点的调用次序" not in _FINAL_SYNTHESIS_PROMPT


def test_internal_id_rules_suppress_intermediate_variables_and_keep_fact_guards():
    from lv_trans.desktop_client import (
        _FINAL_SYNTHESIS_PROMPT,
        _SYMBOL_LIFT_RULES,
        _VI_FINAL_SUMMARY_RULES,
        _VI_SUMMARY_ORGANIZATION_RULES,
    )

    for keyword in (
        "ter_XXXX",
        "reg_XXXX",
        "loopTunnel_XXXX",
        "ctl_XXXX",
        "默认禁止解释、命名或枚举",
        "不得建立“语义名（编号）”映射",
        "禁止臆测业务含义",
        "数值事实守卫",
        "“条数”不是迭代次数",
        "不存在隐藏的模式或长度参数",
        "N=3 对应索引 0、1、2",
        "逐迭代 selector",
        "当前状态与下一状态",
        "精确来源路径",
        "dataflow 事实表示框图实际读取或消费",
        "declaration 只表示控件、配置",
        "条件为真时返回 when_true",
        "最大值、最大值索引、最小值、最小值索引",
    ):
        assert keyword in _SYMBOL_LIFT_RULES
    assert _VI_SUMMARY_ORGANIZATION_RULES in _VI_FINAL_SUMMARY_RULES
    assert _SYMBOL_LIFT_RULES in _VI_FINAL_SUMMARY_RULES
    assert _VI_FINAL_SUMMARY_RULES in _FINAL_SYNTHESIS_PROMPT


# ---- 文件夹批量：一个 VI COM 中毒即停止后续开火 + 顶层断路器信号 ----

def test_labview_instability_detector():
    from lv_trans.desktop_tools import _labview_instability_in_result

    assert _labview_instability_in_result({"error_codes": ["COM_TIMEOUT"]})
    assert _labview_instability_in_result({"errors": ["BlockingDialogError: x"]})
    assert _labview_instability_in_result({"error": "enter password to unlock"})
    assert not _labview_instability_in_result({"error_codes": ["SOME_OTHER_CODE"]})
    assert not _labview_instability_in_result({"ok": True, "errors": []})
    assert not _labview_instability_in_result({})


def test_inspect_vi_folder_restarts_and_continues_on_com_timeout(tmp_path, monkeypatch):
    from lv_trans.desktop_tools import DesktopToolRegistry

    folder = tmp_path / "Batch"
    folder.mkdir()
    vis = []
    for i in range(4):
        v = folder / "vi{}.vi".format(i)
        v.write_bytes(b"")
        vis.append(v)
    reg = DesktopToolRegistry(output_root=tmp_path)
    calls = []

    def fake_inspect(vi_path, agent=None):
        calls.append(vi_path)
        if vi_path == vis[1]:
            return {
                "tool": "inspect_vi", "vi_path": str(vi_path), "ok": False, "degraded": False,
                "errors": ["ComTimeoutError: timed out"], "error_codes": ["COM_TIMEOUT"],
                "subvi_info": "", "pseudo_code": "", "pseudo_outline": [],
            }
        return {
            "tool": "inspect_vi", "vi_path": str(vi_path), "ok": True, "degraded": False,
            "errors": [], "error_codes": [], "subvi_info": "info",
            "pseudo_code": "def x(): pass", "pseudo_outline": [],
        }

    restarts = []
    monkeypatch.setattr(reg, "_inspect_vi", fake_inspect)
    monkeypatch.setattr(
        reg,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    )
    report = reg._inspect_vi_folder(folder, recursive=False)

    # VI#2 中毒 → 重启会话 → 重试 VI#2 仍超时 → 放弃，继续处理 VI#3、VI#4
    assert len(calls) == 5
    assert calls.count(vis[1]) == 2  # VI#2 被重试一次
    assert len(restarts) == 1
    assert report["succeeded"] == 3
    assert report["failed"] == 1
    assert report["labview_circuit_open"] is False
    assert report.get("error_codes", []) == []


def test_convert_vi_folder_restarts_and_continues_on_com_timeout(tmp_path, monkeypatch):
    from lv_trans.desktop_tools import DesktopToolRegistry

    folder = tmp_path / "Conv"
    folder.mkdir()
    vis = []
    for i in range(3):
        v = folder / "c{}.vi".format(i)
        v.write_bytes(b"")
        vis.append(v)
    reg = DesktopToolRegistry(output_root=tmp_path)
    calls = []

    def fake_extract(vi_path, *, trim_source):
        assert trim_source is False
        return {
            "tool": "inspect_vi",
            "vi_path": str(vi_path),
            "ok": True,
            "degraded": False,
            "subvi_info": "",
            "pseudo_code": "result=1\n",
            "errors": [],
            "error_codes": [],
        }

    def fake_convert(vi_path, target, agent=None, **kwargs):
        assert kwargs["pseudo"] == "result=1\n"
        assert kwargs["sdk"] is not None
        calls.append(vi_path)
        if vi_path == vis[0]:
            return {
                "tool": "convert_vi", "vi_path": str(vi_path), "ok": False, "degraded": False,
                "errors": ["ComTimeoutError: COM_TIMEOUT"], "error_codes": ["COM_TIMEOUT"],
                "validation": {},
            }
        return {
            "tool": "convert_vi", "vi_path": str(vi_path), "ok": True, "degraded": False,
            "errors": [], "validation": {"syntax_ok": True},
        }

    restarts = []
    monkeypatch.setattr(reg, "_extract_vi_payload", fake_extract)
    monkeypatch.setattr(reg, "_convert_vi", fake_convert)
    monkeypatch.setattr(
        reg,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    )
    report = reg._convert_vi_folder(folder, "python", recursive=False)

    # VI#1 中毒 → 重启会话 → 重试 VI#1 仍超时 → 放弃，继续处理 VI#2、VI#3
    assert len(calls) == 4
    assert calls.count(vis[0]) == 2  # VI#1 被重试一次
    assert len(restarts) == 1
    assert report["succeeded"] == 2
    assert report["failed"] == 1
    assert report["labview_circuit_open"] is False
    assert report.get("error_codes", []) == []


# ---- 批量总结：状态必须严格镜像 ok/degraded，禁止改判 ----

def test_batch_prompts_forbid_status_misreporting():
    import inspect

    from lv_trans.desktop_client import TOOL_SYSTEM_INSTRUCTION

    assert "ok=false" in TOOL_SYSTEM_INSTRUCTION
    assert "不得把 ok=false 的 VI 标为成功" in TOOL_SYSTEM_INSTRUCTION
    # 每批内联提示词也带“不得改判 + 直接采用元数据计数”约束
    from lv_trans.desktop_client import CompatibleChatClient

    src = inspect.getsource(CompatibleChatClient._stream_batch_reports)
    assert "不得改判" in src
    assert "succeeded/degraded_files/failed" in src

