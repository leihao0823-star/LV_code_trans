"""Offline fail-fast boundaries: no real COM, LabVIEW process or target VI run."""
from __future__ import annotations

import sys
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from lv_trans.bridge.agent import ConversionTask, LvTransAgent
from lv_trans.bridge.client import OperationCanceledError, PolymorphicViError, ViAdvisorClient
from lv_trans.bridge.modal_observer import classify_blocker
from lv_trans.common.exceptions import ComTimeoutError, ExtractError, ExtractErrorCode


class FakeVi:
    def __init__(self, state=1, vi_type=1):
        self.state, self.VIType = state, vi_type
        self.Callees = []
        self.runs = self.aborts = self.outputs = 0
        self.on_set = None

    @property
    def ExecState(self):
        if isinstance(self.state, Exception):
            raise self.state
        if callable(self.state):
            return self.state()
        return self.state

    def _FlagAsMethod(self, _name):
        pass

    def SetControlValue(self, _name, _value):
        if self.on_set:
            self.on_set()

    def Run(self, _async):
        self.runs += 1

    def Abort(self):
        self.aborts += 1

    def GetControlValue(self, _name):
        self.outputs += 1
        return "pseudo"


@pytest.fixture
def fake_context(tmp_path, monkeypatch, fake_sta_binding):
    from lv_trans.bridge import client as module
    target = tmp_path / "Target.vi"
    target.write_bytes(b"fake source identity; never run")
    target_vi, tool = FakeVi(), FakeVi()
    refs, finished = [], threading.Event()
    paths = {}
    for name in ("get_subvi_info", "get_labview_vi_content"):
        path = tmp_path / (name + ".vi")
        path.write_bytes(b"fake Advisor")
        paths[name] = path
    def reference(path, password="", reserved=False, options=None):
        assert password == "" and reserved is False
        if options is not None:
            assert options == 0x20
        refs.append((path, threading.get_ident()))
        return target_vi if path == str(target.resolve()) else tool
    lv = SimpleNamespace(GetVIReference=reference)
    fake_sta_binding(lv)
    monkeypatch.setattr(sys.modules["pythoncom"], "CoUninitialize", finished.set)
    monkeypatch.setattr(module, "_win32com_client", lambda: SimpleNamespace(dynamic=SimpleNamespace(Dispatch=lambda value: value)))
    monkeypatch.setattr(ViAdvisorClient, "_ensure_dialog_guard", classmethod(lambda cls: None))
    monkeypatch.setenv("LV_TRANS_VITYPE_PROBE", "0")
    client = ViAdvisorClient()
    client._tool_vis.update(paths)
    return client, target, target_vi, tool, refs, finished


@pytest.mark.parametrize("method", ["get_subvi_info", "get_vi_content"])
@pytest.mark.parametrize("state,code", [(0, "LV_BROKEN"), (2, "LV_BUSY"), (3, "LV_BUSY"),
    (99, "LV_STATE_UNKNOWN"), (True, "LV_STATE_UNKNOWN"), (AttributeError("ExecState"), "LV_STATE_PROBE_FAILED")])
def test_unready_target_never_runs_advisor_or_target(fake_context, method, state, code):
    client, target, vi, tool, refs, _ = fake_context
    vi.state = state
    with pytest.raises(ExtractError) as error:
        getattr(client, method)(target)
    assert error.value.code.value == code
    assert not error.value.retryable
    assert error.value.details["stage"] == "target_readiness"
    assert vi.runs == vi.aborts == tool.runs == tool.outputs == 0
    assert refs[0][0] == str(target.resolve())


def test_same_advisor_context_idle_target_is_accepted(fake_context):
    client, target, vi, tool, refs, _ = fake_context
    assert client.get_subvi_info(target) == "pseudo"
    assert client.get_vi_content(target) == "pseudo"
    assert tool.runs == 2
    assert vi.runs == vi.aborts == 0
    assert len({thread for _, thread in refs}) == 1
    assert refs[0][1] != threading.get_ident()


@pytest.mark.parametrize("case", ["exact", "same_name", "ambiguous", "wrong_tool"])
def test_pinned_advisor_uses_only_a_unique_exact_open_project(fake_context, monkeypatch, case):
    client, target, vi, tool, main_refs, _ = fake_context
    client._pinned_application = True
    monkeypatch.setenv("LV_TRANS_VITYPE_PROBE", "1")
    vi.Path = str(target)
    project_refs = []

    def project_reference(path, password, reserved, options):
        assert (password, reserved, options) == ("", False, 0x20)
        project_refs.append((path, threading.get_ident()))
        if path == str(target):
            return vi
        tool.Path = str(target.parent / "wrong.vi") if case == "wrong_tool" else path
        return tool

    def project(name, member):
        def descendants(kind, exclude_dependencies, exclude_builds, exclude_targets):
            assert (kind, exclude_dependencies, exclude_builds, exclude_targets) == ("VI", False, True, True)
            return [SimpleNamespace(Path=str(member))]
        return SimpleNamespace(
            Path=str(target.parent / name),
            MyComputer=SimpleNamespace(_FlagAsMethod=lambda _: None, GetAllDescendents=descendants),
            Application=SimpleNamespace(GetVIReference=project_reference),
        )

    main = client._sta_session._bind(checkpoint=lambda: None).application
    main.AllProjects = [project("First.lvproj", target.parent / "copy" / target.name if case == "same_name" else target)]
    if case == "ambiguous":
        main.AllProjects.append(project("Second.lvproj", target))

    if case == "wrong_tool":
        with pytest.raises(ExtractError) as caught:
            client.get_vi_content(target)
        assert caught.value.code == ExtractErrorCode.COM_BINDING_MISMATCH
        assert caught.value.details["stage"] == "tool_reference_identity"
        assert not main_refs and tool.runs == 0
    else:
        tool.Path = str(client._tool_vis["get_labview_vi_content"])
        assert client.get_vi_content(target) == "pseudo"
        selected, unused = (project_refs, main_refs) if case == "exact" else (main_refs, project_refs)
        assert not unused
        assert [path for path, _ in selected] == [str(target), str(target), tool.Path]
        assert len({thread_id for _, thread_id in selected}) == 1
        assert selected[0][1] != threading.get_ident()
        assert tool.runs == 1 and vi.runs == 0


@pytest.mark.parametrize("title,body,disabled_owner,kind", [
    ("Save changes before closing?", "", False, "save_changes"),
    ("Save changes? (Close Project)", "", False, "save_changes"),
    ("", "Error 74 at Unflatten From String in get_subvi_info.vi", True, "advisor_error_74"),
    ("", "Resetting VI: get_subvi_info.vi", True, "advisor_resetting"),
    ("", "", True, "untitled_modal"),
    ("Target.vi Block Diagram", "", False, ""),
])
def test_identify_labview_blocker_without_interacting(title, body, disabled_owner, kind):
    assert classify_blocker(title, body, disabled_owner=disabled_owner) == kind


def test_existing_save_prompt_does_not_start_com(fake_context):
    client, target, _, tool, refs, _ = fake_context
    client._sta_session._observe_blocker = lambda: "save_changes"
    with pytest.raises(ExtractError) as error:
        client.get_subvi_info(target)
    assert error.value.code == ExtractErrorCode.LV_BLOCKING_DIALOG
    assert error.value.details["stage"] == "dialog_preflight"
    assert not client.session_valid and client.resource_observation().released
    assert not refs and tool.runs == tool.aborts == tool.outputs == 0


def test_save_prompt_during_com_discards_late_output_and_keeps_owner_pending(fake_context):
    client, target, _, tool, refs, finished = fake_context
    shown, release = threading.Event(), threading.Event()
    client._sta_session._observe_blocker = lambda: "save_changes" if shown.is_set() else ""

    def run(_):
        shown.set()
        assert release.wait(5)

    tool.Run = run
    try:
        with pytest.raises(ExtractError) as error:
            client.get_vi_content(target)
        assert error.value.code == ExtractErrorCode.LV_BLOCKING_DIALOG
        assert error.value.details["stage"] == "run"
        assert client.resource_observation().pending
        calls = list(refs)
        shown.clear()
        with pytest.raises(ExtractError) as next_error:
            client.get_subvi_info(target)
        assert next_error.value.code == ExtractErrorCode.LV_SESSION_UNHEALTHY
        assert refs == calls
    finally:
        release.set()
    assert finished.wait(2)
    assert tool.outputs == tool.aborts == 0


def test_advisor_extraction_leaves_existing_front_panel_open(fake_context):
    client, target, _, tool, _, _ = fake_context
    tool.FPWinOpen = True
    try:
        assert client.get_vi_content(target) == "pseudo"
        assert tool.FPWinOpen is True
    finally:
        client.close()


def test_busy_advisor_rejects_input_writes_after_modal_is_gone(fake_context):
    client, target, _, tool, _, _ = fake_context
    tool.state = 2
    writes = []
    tool.on_set = lambda: writes.append(True)
    try:
        with pytest.raises(ExtractError) as error:
            client.get_subvi_info(target)
        assert error.value.code == ExtractErrorCode.LV_BUSY
        assert error.value.details["stage"] == "tool_readiness"
        assert not writes and tool.runs == tool.outputs == 0
    finally:
        client.close()


@pytest.mark.parametrize("method,async_flag", [("get_subvi_info", True), ("get_vi_content", False)])
def test_content_advisor_uses_synchronous_run_on_the_owner_sta(fake_context, method, async_flag):
    client, target, vi, tool, refs, _ = fake_context
    calls = []
    def run(value):
        calls.append((value, threading.get_ident()))
        tool.runs += 1
    tool.Run = run
    assert getattr(client, method)(target) == "pseudo"
    assert calls == [(async_flag, refs[0][1])]
    assert calls[0][1] != threading.get_ident()
    assert tool.outputs == 1 and vi.runs == vi.aborts == 0


@pytest.mark.parametrize("subject", ["target", "tool"])
def test_pinned_reference_rejects_same_name_copy_before_run(fake_context, subject):
    client, target, vi, tool, _, _ = fake_context
    client._pinned_application = True
    vi.Path = str(target.resolve())
    tool.Path = str(client._tool_vis["get_subvi_info"].resolve())
    wrong = target.parent / "another-copy" / (target.name if subject == "target" else "get_subvi_info.vi")
    (vi if subject == "target" else tool).Path = str(wrong)
    with pytest.raises(ExtractError) as caught:
        client.get_subvi_info(target)
    assert caught.value.code == ExtractErrorCode.COM_BINDING_MISMATCH
    assert caught.value.details["stage"] == subject + "_reference_identity"
    assert caught.value.details["actual_path"] == str(wrong)
    assert vi.runs == vi.aborts == tool.runs == tool.outputs == 0


@pytest.mark.parametrize("readable", [False, True])
def test_pinned_reference_requires_readable_path_and_accepts_exact_target(fake_context, readable):
    client, target, vi, tool, _, _ = fake_context
    client._pinned_application = True
    tool.Path = str(client._tool_vis["get_subvi_info"].resolve())
    if readable:
        vi.Path = str(target.resolve())
        assert client.get_subvi_info(target) == "pseudo"
        assert tool.runs == 1 and vi.runs == vi.aborts == 0
    else:
        with pytest.raises(ExtractError) as caught:
            client.get_subvi_info(target)
        assert caught.value.details["actual_path"] is None
        assert tool.runs == vi.runs == 0
        assert not client.session_valid


@pytest.mark.parametrize("method", ["probe_vi_type", "probe_source_state", "probe_reentrancy", "run_vi"])
def test_pinned_non_extraction_entries_reject_wrong_target_before_use(fake_context, method):
    client, target, vi, tool, _, _ = fake_context
    client._pinned_application = True
    vi.Path = str(target.parent / "another-copy" / target.name)
    kwargs = {"output_terminals": ["result"]} if method == "run_vi" else {}
    with pytest.raises(ExtractError) as caught:
        getattr(client, method)(target, **kwargs)
    assert caught.value.code == ExtractErrorCode.COM_BINDING_MISMATCH
    assert vi.runs == vi.aborts == tool.runs == tool.outputs == 0


@pytest.mark.parametrize("method", ["get_subvi_info", "get_vi_content"])
def test_newly_loaded_advisor_waits_for_idle_before_run(fake_context, method):
    client, target, vi, tool, _, _ = fake_context
    states = [0, 0, 1]
    observed = []
    def state():
        value = states.pop(0) if states else 1
        observed.append(value)
        return value
    tool.state = state
    original_run = tool.Run
    def run(async_flag):
        assert observed[-1] == 1
        original_run(async_flag)
    tool.Run = run
    assert getattr(client, method)(target) == "pseudo"
    assert observed[:3] == [0, 0, 1]
    assert tool.runs == 1 and tool.outputs == 1
    assert vi.runs == vi.aborts == 0


def test_persistently_broken_advisor_remains_blocked_and_names_the_tool(fake_context):
    client, target, vi, tool, _, _ = fake_context
    client.readiness_timeout_seconds = 0.2
    tool.state = 0
    with pytest.raises(ExtractError) as error:
        client.get_subvi_info(target)
    assert error.value.code == ExtractErrorCode.LV_BROKEN
    assert error.value.details["subject"] == "tool"
    assert error.value.details["readiness_probes"] >= 2
    assert error.value.details["loading_settle_exhausted"] is True
    assert error.value.vi_path == str(client._tool_vis["get_subvi_info"])
    assert "解析工具" in str(error.value) and "目标 VI 损坏" in str(error.value)
    assert tool.runs == tool.outputs == vi.runs == vi.aborts == 0


def test_cancel_during_advisor_loading_never_runs_any_vi(fake_context):
    client, target, vi, tool, _, _ = fake_context
    def state():
        client.request_cancel()
        return 0
    tool.state = state
    with pytest.raises(OperationCanceledError):
        client.get_subvi_info(target)
    assert tool.runs == tool.outputs == vi.runs == vi.aborts == 0


def test_polymorphic_type_is_not_misreported_as_broken(fake_context):
    client, target, vi, tool, _, _ = fake_context
    vi.VIType, vi.state = 4, 0
    with pytest.raises(PolymorphicViError):
        client.get_subvi_info(target)
    assert tool.runs == vi.runs == 0


def test_state_change_before_advisor_run_is_rechecked(fake_context):
    client, target, vi, tool, _, _ = fake_context
    tool.on_set = lambda: setattr(vi, "state", 0)
    with pytest.raises(ExtractError) as error:
        client.get_subvi_info(target)
    assert error.value.code == ExtractErrorCode.LV_BROKEN
    assert error.value.details["stage"] == "target_recheck"
    assert tool.runs == vi.runs == vi.aborts == 0


@pytest.mark.parametrize("state,code", [(0, "LV_BROKEN"), (0.0, "LV_STATE_UNKNOWN"), (True, "LV_STATE_UNKNOWN")])
def test_tool_completion_requires_strict_idle_state(fake_context, state, code):
    client, target, vi, tool, _, _ = fake_context
    def run(_async):
        tool.runs += 1
        tool.state = state
    tool.Run = run
    with pytest.raises(ExtractError) as error:
        client.get_subvi_info(target)
    assert error.value.code.value == code
    assert error.value.details["stage"] == "tool_completion"
    assert tool.runs == 1
    assert tool.outputs == vi.runs == vi.aborts == 0


@pytest.mark.parametrize("phase", ["target_readiness", "tool_completion"])
def test_wrapped_rpc_failure_invalidates_session_without_restart(fake_context, monkeypatch, phase):
    client, target, vi, tool, _, _ = fake_context
    actions = []
    client.allow_process_restart = True
    monkeypatch.setattr(client, "restart_labview", lambda *args, **kwargs: actions.append("restart"))
    error = RuntimeError("RPC_E_DISCONNECTED (0x80010108)")
    if phase == "target_readiness":
        vi.state = error
    else:
        def run(_async):
            tool.runs += 1
            tool.state = error
        tool.Run = run
    with pytest.raises(ExtractError) as caught:
        client.get_subvi_info(target)
    assert caught.value.code == ExtractErrorCode.COM_DISCONNECTED
    assert caught.value.details["probe_diagnostic"]["details"]["stage"] == phase
    assert not caught.value.session_valid
    assert not client.session_valid
    assert actions == []
    assert tool.outputs == vi.runs == vi.aborts == 0


def test_cancel_after_advisor_start_invalidates_without_force_stop(fake_context, monkeypatch):
    client, target, vi, tool, _, _ = fake_context
    actions = []
    monkeypatch.setattr(client, "force_cancel", lambda: actions.append("force"))
    monkeypatch.setattr(client, "restart_labview", lambda *args, **kwargs: actions.append("restart"))
    def run(_async):
        tool.runs += 1
        client.request_cancel()
    tool.Run = run
    with pytest.raises(OperationCanceledError) as caught:
        client.get_subvi_info(target)
    assert not caught.value.session_valid
    assert not client.session_valid
    assert tool.runs == 1
    assert tool.outputs == vi.runs == vi.aborts == 0
    assert actions == []


def test_abandoned_output_exception_does_not_try_next_indicator(fake_context):
    client, target, vi, tool, _, finished = fake_context
    release, entered = threading.Event(), threading.Event()
    def output(_name):
        tool.outputs += 1
        entered.set()
        release.wait(4)
        raise RuntimeError("output arrived after caller timeout")
    tool.GetControlValue = output
    try:
        with pytest.raises(ComTimeoutError):
            client._invoke_tool("get_subvi_info", {"vi_path": str(target)}, timeout_seconds=0.01)
        assert entered.is_set()
        assert not client.session_valid
    finally:
        release.set()
    assert finished.wait(1)
    assert tool.outputs == 1
    assert vi.runs == vi.aborts == 0


@pytest.mark.parametrize("reason", ["timeout", "cancel"])
def test_blocked_synchronous_advisor_retains_owner_and_drops_late_outputs(fake_context, reason):
    client, target, vi, tool, _, finished = fake_context
    release, entered = threading.Event(), threading.Event()
    def run(async_flag):
        assert async_flag is False
        tool.runs += 1
        entered.set()
        release.wait(5)
    tool.Run = run
    canceler = None
    if reason == "cancel":
        def cancel():
            if entered.wait(1):
                client.request_cancel()
        canceler = threading.Thread(target=cancel)
        canceler.start()
    try:
        expected = ComTimeoutError if reason == "timeout" else OperationCanceledError
        with pytest.raises(expected):
            client._invoke_tool("get_labview_vi_content", {"vi_path": str(target)},
                                timeout_seconds=0.01 if reason == "timeout" else 3)
        assert entered.is_set()
        assert not client.session_valid
        assert client.resource_observation().pending
        assert not client.resource_observation().released
        assert tool.outputs == tool.aborts == vi.runs == vi.aborts == 0
        with pytest.raises(ExtractError):
            client.connect()
    finally:
        release.set()
        if canceler is not None:
            canceler.join(1)
    assert finished.wait(1)
    assert client.resource_observation().released
    assert tool.runs == 1 and tool.outputs == tool.aborts == 0


@pytest.mark.parametrize("state", [0, 2, 99])
def test_synchronous_advisor_must_finish_idle_before_reading_outputs(fake_context, state):
    client, target, vi, tool, _, _ = fake_context
    def run(async_flag):
        assert async_flag is False
        tool.runs += 1
        tool.state = state
    tool.Run = run
    with pytest.raises(ExtractError) as caught:
        client.get_vi_content(target)
    assert caught.value.details["stage"] == "tool_completion"
    assert tool.runs == 1 and tool.outputs == vi.runs == vi.aborts == 0


def test_broken_tool_does_not_read_stale_output(fake_context):
    client, target, vi, tool, _, _ = fake_context
    def run(_async):
        tool.runs += 1
        tool.state = 0
    tool.Run = run
    with pytest.raises(ExtractError):
        client.get_subvi_info(target)
    assert tool.outputs == 0
    assert vi.runs == vi.aborts == 0


def test_readiness_has_positive_deadline_even_when_com_timeout_disabled(fake_context, monkeypatch):
    client, target, vi, tool, _, finished = fake_context
    release = threading.Event()
    client.readiness_timeout_seconds = 0.03
    vi.state = lambda: (release.wait(2), 1)[1]
    monkeypatch.setenv("LV_TRANS_COM_TIMEOUT", "0")
    try:
        with pytest.raises(ComTimeoutError):
            client.get_subvi_info(target)
        assert not client.session_valid
        assert tool.runs == 0
    finally:
        release.set()
    assert finished.wait(1)
    assert tool.runs == tool.outputs == vi.runs == vi.aborts == 0


@pytest.mark.parametrize("method", ["_invoke_tool", "run_vi"])
def test_normal_cancel_never_force_stops_or_restarts(tmp_path, monkeypatch, method):
    client = ViAdvisorClient()
    actions = []
    def canceled(*args, **kwargs):
        raise OperationCanceledError(session_valid=False)
    monkeypatch.setattr(client, "_invoke_tool_once", canceled)
    monkeypatch.setattr(client, "_run_target_vi_once", canceled)
    monkeypatch.setattr(client, "force_cancel", lambda: actions.append("force"))
    monkeypatch.setattr(client, "restart_labview", lambda *args, **kwargs: actions.append("restart"))
    target = tmp_path / "Target.vi"
    target.write_bytes(b"fake")
    with pytest.raises(OperationCanceledError):
        if method == "run_vi":
            client.run_vi(target, output_terminals=["result"])
        else:
            client._invoke_tool("get_subvi_info", {})
    assert actions == []
    assert not client.session_valid


@pytest.mark.parametrize("code", [ExtractErrorCode.LV_BROKEN, ExtractErrorCode.COM_TIMEOUT, ExtractErrorCode.COM_DISCONNECTED])
def test_interface_failure_does_not_continue_to_content(tmp_path, code):
    target = tmp_path / "Target.vi"
    target.write_bytes(b"fake")
    calls = []
    def fail(*args):
        raise ExtractError(code, "cannot extract", details={"stage": "target_readiness", "raw_exec_state": 0})
    client = SimpleNamespace(connect=lambda: "fake", get_subvi_info=fail,
        get_vi_content=lambda *args: calls.append("content"), cancel_requested=False, session_valid=code == ExtractErrorCode.LV_BROKEN)
    result = LvTransAgent(client).extract(ConversionTask(target))
    assert calls == []
    assert result.pseudo_code == ""
    assert result.error_codes == [code.value]
    assert result.diagnostics[0]["code"] == code.value


@pytest.mark.parametrize("code", [ExtractErrorCode.LV_BROKEN, ExtractErrorCode.COM_TIMEOUT])
@pytest.mark.parametrize("first_tool", ["inspect_vi", "convert_vi_batch"])
def test_request_failure_is_shared_across_tools_but_not_new_request(
    fake_context, monkeypatch, tmp_path, code, first_tool, scenario_execution_context,
):
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.concurrency import ComExtractionBroker
    from lv_trans.desktop_tools import DesktopToolRegistry

    _, target, _, _, _, _ = fake_context
    calls = []
    class Client:
        session_valid = True
        allow_process_restart = False
        cancel_requested = False
        def resource_observation(self):
            # This synchronous test double has no physical STA/HTTP worker.
            from lv_trans.contracts.budgets import OwnerResourceObservation
            return OwnerResourceObservation(False, False, True)
        def set_cancel_event(self, event):
            self.cancel_requested = bool(event and event.is_set())
        def connect(self):
            calls.append("connect")
            return "fake"
        def get_subvi_info(self, path, need_pic=False):
            calls.append(str(path))
            raise ExtractError(code, "state rejected", str(path), details={"stage": "target_readiness"})
        def get_vi_content(self, *args):
            pytest.fail("interface failure must not continue to content")
        def close(self):
            pass
    broker = ComExtractionBroker(Client)
    registry = DesktopToolRegistry(output_root=tmp_path / "out", com_broker=broker)
    registry.bind_execution_context(scenario_execution_context(5, owner_resources=registry.owner_resources()))
    messages = [{"role": "user", "content": "将 `{}` 转换为 Python".format(target)}]
    registry.authorize_from_messages(messages)
    monkeypatch.setattr(registry, "_build_logic_tree", lambda *args, **kwargs: None)
    def offline_compose(*args, **kwargs):
        assert "ai_client" not in kwargs
        application = compose_conversion(
            *args, ai_client=AiClient(config=AiConfig(enabled=False, api_key="")), **kwargs
        )
        assert application.context is kwargs["context"]
        assert application.policy_ref is kwargs["policy_ref"]
        return application

    monkeypatch.setattr("lv_trans.desktop_tools.compose_conversion", offline_compose)
    try:
        if first_tool == "convert_vi_batch":
            report = registry.execute(first_tool, {"vi_paths": [str(target)], "target": "python"})
            assert report["failed"] == 1 and report["succeeded"] == 0
            assert report["terminal_failure"] is True
            first = report["results"][0]
        else:
            first = registry.execute(first_tool, {"vi_path": str(target)})
        section = registry.execute("read_vi_section", {"vi_path": str(target.parent) + "/./" + target.name, "offset": 0})
        conversion = registry.execute("convert_vi", {"vi_path": str(target), "target": "python"})
        assert first["error_codes"] == section["error_codes"] == conversion["error_codes"] == [code.value]
        assert first["terminal_failure"] and section["terminal_failure"] and conversion["terminal_failure"]
        assert len(calls) == 2
        assert registry._inspect_cache == {}
        assert registry.attempt_session_recovery() is False
        assert not registry.has_extractable_targets()
        registry.authorize_from_messages(messages)
        assert registry.execute("inspect_vi", {"vi_path": str(target)})["error_codes"] == [code.value]
        assert len(calls) == 4
        registry.set_user_approved_paths([])
        registry.authorize_from_messages(messages)
        with pytest.raises(PermissionError):
            registry.execute("inspect_vi", {"vi_path": str(target)})
        assert len(calls) == 4
    finally:
        broker.close()


def test_enumerated_folder_of_terminal_failures_has_no_remaining_targets(tmp_path):
    from lv_trans.bridge.agent import ConversionResult
    from lv_trans.desktop_tools import DesktopToolRegistry

    folder = tmp_path / "inputs"
    folder.mkdir()
    target = folder / "Broken.vi"
    target.write_bytes(b"version-a")
    registry = DesktopToolRegistry(output_root=tmp_path / "out")
    messages = [{"role": "user", "content": "本地 VI 文件夹：`{}`".format(folder)}]
    registry.authorize_from_messages(messages)
    assert registry.has_extractable_targets()
    assert registry._folder_vi_paths(folder, recursive=False) == [target.resolve()]
    registry._failure_ledger.extract(ConversionTask(target), lambda task: ConversionResult(
        str(target), "python", "", error_codes=["LV_BROKEN"],
    ))
    assert not registry.has_extractable_targets()
    target.write_bytes(b"version-b")
    assert registry.has_extractable_targets()
    registry.authorize_from_messages(messages)
    assert registry._request_folder_targets == {}
    assert registry.has_extractable_targets()
    registry.close()


def test_failure_ledger_rechecks_hash_even_when_size_and_mtime_match(tmp_path):
    import os
    from lv_trans.bridge.agent import ConversionResult
    from lv_trans.bridge.failure_ledger import RequestFailureLedger

    target = tmp_path / "Target.vi"
    target.write_bytes(b"source-a")
    before = target.stat()
    task = ConversionTask(target)
    ledger, calls = RequestFailureLedger(), []
    def extract(request):
        calls.append(request.vi_path)
        return ConversionResult(str(target), "python", "", errors=["broken"], error_codes=["LV_BROKEN"])
    ledger.extract(task, extract)
    ledger.extract(task, extract)
    assert len(calls) == 1
    target.write_bytes(b"source-b")
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert target.stat().st_size == before.st_size
    assert target.stat().st_mtime_ns == before.st_mtime_ns
    ledger.extract(task, extract)
    assert len(calls) == 2


def test_broken_sibling_continues_but_poisoned_session_never_calls_extractor(tmp_path):
    from lv_trans.bridge.agent import ConversionResult
    from lv_trans.bridge.failure_ledger import RequestFailureLedger

    paths = [tmp_path / name for name in ("Broken.vi", "Healthy.vi", "Other.vi")]
    for path in paths:
        path.write_bytes(b"fake")
    ledger, calls = RequestFailureLedger(), []
    def extract(task):
        calls.append(task.vi_path.name)
        if task.vi_path == paths[0]:
            return ConversionResult(str(task.vi_path), "python", "", error_codes=["LV_BROKEN"])
        return ConversionResult(str(task.vi_path), "python", "pseudo")
    assert ledger.extract(ConversionTask(paths[0]), extract).error_codes == ["LV_BROKEN"]
    assert ledger.extract(ConversionTask(paths[1]), extract).pseudo_code == "pseudo"
    assert calls == ["Broken.vi", "Healthy.vi"]
    ledger.clear()
    ledger.extract(ConversionTask(paths[0]), lambda task: ConversionResult(str(task.vi_path), "python", "", error_codes=["COM_TIMEOUT"]))
    blocked = ledger.extract(ConversionTask(paths[2]), extract)
    assert blocked.error_codes == ["LV_SESSION_UNHEALTHY"]
    assert calls == ["Broken.vi", "Healthy.vi"]


@pytest.mark.parametrize("phase", ["dispatch", "version"])
def test_initial_connection_probe_is_bounded_and_late_result_cannot_restore_health(fake_context, monkeypatch, fake_sta_binding, phase):
    from lv_trans.bridge import client as module
    client, _, _, _, _, _ = fake_context
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []
    class Application:
        @property
        def Version(self):
            calls.append("version")
            if phase == "version":
                entered.set()
                release.wait(2)
            return "fake"
    def dispatch():
        calls.append("dispatch")
        if phase == "dispatch":
            entered.set()
            release.wait(2)
        return Application()
    fake_sta_binding(binder=dispatch)
    monkeypatch.setattr(sys.modules["pythoncom"], "CoUninitialize", finished.set)
    monkeypatch.setenv("LV_TRANS_COM_TIMEOUT", "0")
    client.readiness_timeout_seconds = 0.03
    try:
        with pytest.raises(ComTimeoutError) as caught:
            client.connect()
        assert entered.is_set()
        assert caught.value.details["stage"] == "connect_readiness"
        assert not client.session_valid
    finally:
        release.set()
    assert finished.wait(1)
    assert not client.session_valid
    assert client._lv is None
    assert calls == (["dispatch"] if phase == "dispatch" else ["dispatch", "version"])


def test_changed_failed_source_is_extractable_again_in_same_request(tmp_path):
    from lv_trans.bridge.agent import ConversionResult
    from lv_trans.desktop_tools import DesktopToolRegistry
    target = tmp_path / "Target.vi"
    target.write_bytes(b"version-a")
    registry = DesktopToolRegistry(output_root=tmp_path / "out")
    registry.authorize_from_messages([{"role": "user", "content": "读取 `{}`".format(target)}])
    registry._failure_ledger.extract(ConversionTask(target), lambda task: ConversionResult(
        str(target), "python", "", error_codes=["LV_BROKEN"],
    ))
    registry._record_inspection(target, {"ok": False, "pseudo_code": ""})
    assert not registry.has_extractable_targets()
    target.write_bytes(b"version-b")
    assert registry.has_extractable_targets()


def test_polymorphic_failure_preserves_instances_and_is_shared(tmp_path):
    from lv_trans.bridge.failure_ledger import RequestFailureLedger
    target = tmp_path / "Poly.vi"
    target.write_bytes(b"fake")
    calls = []
    def fail(path, need_pic=False):
        calls.append(str(path))
        raise PolymorphicViError(str(path), [str(tmp_path / "Instance.vi")], stage="target_readiness")
    client = SimpleNamespace(connect=lambda: "fake", get_subvi_info=fail,
                             get_vi_content=lambda *args: pytest.fail("must not continue"),
                             cancel_requested=False, session_valid=True)
    ledger = RequestFailureLedger()
    task = ConversionTask(target)
    first = ledger.extract(task, LvTransAgent(client).extract)
    second = ledger.extract(task, LvTransAgent(client).extract)
    assert first.error_codes == second.error_codes == ["LV_POLYMORPHIC"]
    assert first.diagnostics[0]["details"]["instances"] == [str(tmp_path / "Instance.vi")]
    assert first.diagnostics[0]["session_valid"] is True
    assert calls == [str(target)]


def test_all_client_consumers_share_the_pinned_application(fake_context, monkeypatch):
    from lv_trans.bridge import com_binding
    client, target, vi, tool, refs, _ = fake_context
    attaches = []
    original = client._sta_session._bind
    def bind(**kwargs):
        attaches.append(threading.get_ident())
        bound = original(**kwargs)
        bound.application.Version = "20.0"
        bound.application.ApplicationDirectory = "fake-directory"
        return bound
    client._sta_session._bind = bind
    assert client.connect() == "20.0"
    monkeypatch.setattr(com_binding, "attach_existing_application", lambda **kwargs: pytest.fail("must not re-read ROT"))
    assert client.get_subvi_info(target) == "pseudo"
    assert client.get_vi_content(target) == "pseudo"
    assert client.probe_vi_type(target) == (1, [])
    assert client.probe_reentrancy(target)["vi_type"] == 1
    assert client.probe_application_info()["labview_version"] == "20.0"
    assert client.connect() == "20.0"
    assert len(attaches) == 1
    assert {thread for _, thread in refs} == set(attaches)
    assert attaches[0] != threading.get_ident()
    assert vi.runs == vi.aborts == 0 and tool.runs == 2


def test_binding_error_survives_agent_and_new_ledger_request_without_rebind(fake_context):
    from lv_trans.bridge import com_binding
    from lv_trans.bridge.failure_ledger import RequestFailureLedger
    client, target, vi, tool, refs, _ = fake_context
    calls = []
    def failed_binding(**kwargs):
        calls.append("attach")
        raise com_binding.binding_error(ExtractErrorCode.COM_ATTACH_UNAVAILABLE,
            "ROT unavailable", "active_object", OSError(-2147221021, "unavailable"))
    client._sta_session._bind = failed_binding
    ledger, agent = RequestFailureLedger(), LvTransAgent(client)
    task = ConversionTask(target)
    first = ledger.extract(task, agent.extract)
    assert first.error_codes == ["COM_ATTACH_UNAVAILABLE"]
    assert first.diagnostics[0]["details"]["hresult_hex"] == "0x800401E3"
    assert first.diagnostics[0]["session_valid"] is False
    ledger.clear()
    second = ledger.extract(task, agent.extract)
    assert second.error_codes == ["LV_SESSION_UNHEALTHY"]
    assert calls == ["attach"] and refs == []
    assert vi.runs == vi.aborts == tool.runs == tool.outputs == 0


def test_unhealthy_client_cannot_be_reset_by_connect(fake_context, monkeypatch):
    client, _, _, _, refs, _ = fake_context
    client._session_valid = False
    monkeypatch.setattr(client, "_connect_once", lambda: pytest.fail("poisoned session cannot reconnect silently"))
    with pytest.raises(ExtractError) as error:
        client.connect()
    assert error.value.code == ExtractErrorCode.LV_SESSION_UNHEALTHY
    assert refs == []


@pytest.mark.parametrize("vi_type", [1, 4])
def test_late_vitype_does_not_read_state_or_callees(fake_context, vi_type):
    client, target, _, tool, _, finished = fake_context
    entered, release = threading.Event(), threading.Event()
    reads = []
    class BlockedVi:
        @property
        def VIType(self):
            entered.set()
            release.wait(2)
            return vi_type
        @property
        def ExecState(self):
            reads.append("state")
            return 1
        @property
        def Callees(self):
            reads.append("callees")
            return []
    application = client._sta_session._bind
    def bind(**kwargs):
        bound = application(**kwargs)
        bound.application.GetVIReference = lambda path, *args: BlockedVi()
        return bound
    client._sta_session._bind = bind
    client.readiness_timeout_seconds = 0.03
    try:
        with pytest.raises(ComTimeoutError):
            client.get_subvi_info(target)
        assert entered.is_set()
        assert not client.session_valid
    finally:
        release.set()
    assert finished.wait(1)
    assert reads == []
    assert tool.runs == tool.outputs == 0


def test_default_policy_rejects_process_restart_before_any_process_action(monkeypatch):
    from lv_trans.bridge import client as module
    client = ViAdvisorClient()
    monkeypatch.setattr(module, "_restart_labview_process", lambda *args, **kwargs: pytest.fail("process action is forbidden"))
    with pytest.raises(module.ViAdvisorError, match="not authorized"):
        client.restart_labview("automatic recovery")


def test_broker_facade_exposes_session_health_and_recovery_policy():
    from lv_trans.concurrency import BrokeredAdvisorClient, ComExtractionBroker
    client = SimpleNamespace(session_valid=False, allow_process_restart=False, connect=lambda: "fake", close=lambda: None)
    broker = ComExtractionBroker(lambda: client)
    try:
        facade = BrokeredAdvisorClient(broker)
        assert facade.connect() == "fake"
        assert not facade.session_valid
        assert not facade.allow_process_restart
    finally:
        broker.close()


@pytest.mark.parametrize("bits", [0, 4, -2147483648])
def test_source_state_probe_reads_only_documented_properties_on_sta(fake_context, bits):
    client, target, vi, tool, refs, _ = fake_context
    vi.Path, vi.Name, vi.RevisionNumber = str(target), "Target.vi", 9
    vi.BDModificationBitSet, vi.FPModificationBitSet = bits, 0
    try:
        result = client.probe_source_state(target)
        assert result == dict(requested_path=str(target.resolve()), path=str(target),
            qualified_name="Target.vi", revision_number=9, bd_modification_bits=bits,
            fp_modification_bits=0, property_errors={}, proof_status="not_established")
        assert len(refs) == 1 and refs[0][1] != threading.get_ident()
        assert vi.runs == vi.aborts == tool.runs == tool.outputs == 0
        assert "same_version" not in result and "memory_object_id" not in result
    finally:
        client.close()


@pytest.mark.parametrize("value", [None, True, "7", 7.0])
def test_source_state_probe_does_not_coerce_revision_or_assume_saved(fake_context, value):
    client, target, vi, tool, _, _ = fake_context
    vi.Path, vi.Name, vi.RevisionNumber = str(target), "Target.vi", value
    try:
        result = client.probe_source_state(target)
        assert result["revision_number"] is None
        assert result["property_errors"]["RevisionNumber"] == "unexpected_property_type"
        assert result["bd_modification_bits"] is result["fp_modification_bits"] is None
        assert set(result["property_errors"]) == {"RevisionNumber", "BDModificationBitSet", "FPModificationBitSet"}
        assert result["proof_status"] == "not_established" and tool.runs == 0
    finally:
        client.close()


def test_source_state_probe_cancel_stops_later_property_reads(fake_context, monkeypatch):
    client, target, vi, tool, _, _ = fake_context
    vi.Path, vi.Name = str(target), "Target.vi"
    reads = []
    def revision(self):
        client.request_cancel()
        return 7
    monkeypatch.setattr(FakeVi, "RevisionNumber", property(revision), raising=False)
    monkeypatch.setattr(FakeVi, "BDModificationBitSet", property(lambda self: reads.append("bd")), raising=False)
    try:
        with pytest.raises(OperationCanceledError):
            client.probe_source_state(target)
        assert reads == [] and vi.runs == tool.runs == 0
    finally:
        client.close()


def test_source_state_probe_access_denial_stops_without_other_properties(fake_context, monkeypatch):
    client, target, vi, tool, _, _ = fake_context
    vi.Path, vi.Name = str(target), "Target.vi"
    reads = []
    def denied(self):
        raise PermissionError("fixture source state access denied")
    monkeypatch.setattr(FakeVi, "RevisionNumber", property(denied), raising=False)
    monkeypatch.setattr(FakeVi, "BDModificationBitSet", property(lambda self: reads.append("bd")), raising=False)
    try:
        with pytest.raises(Exception, match="fixture source state access denied"):
            client.probe_source_state(target)
        assert reads == [] and vi.runs == tool.runs == 0
    finally:
        client.close()
