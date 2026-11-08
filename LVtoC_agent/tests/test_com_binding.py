"""Strict attachment and STA lifecycle contracts; never use real COM."""
from __future__ import annotations

import sys
import threading
from types import SimpleNamespace

import pytest

from lv_trans.common.exceptions import ComTimeoutError, ExtractError, ExtractErrorCode


@pytest.fixture
def binding(monkeypatch, tmp_path):
    from lv_trans.bridge import com_binding as module

    calls = []
    exe = tmp_path / "LabVIEW.exe"
    exe.write_bytes(b"fake PE; parsed by a separate test")
    observation = module.ProcessObservation(41, 123, str(exe.resolve()))
    application = SimpleNamespace(Version="20.0", ApplicationDirectory=str(tmp_path), AutomaticClose=True)

    class Active:
        def QueryInterface(self, iid):
            calls.append(("query", iid, threading.get_ident()))
            return application

    def active(clsid):
        calls.append(("attach", clsid, threading.get_ident()))
        return Active()

    def wrap(value):
        assert value is application, "Dispatch must never receive a ProgID"
        calls.append(("wrap", threading.get_ident()))
        return value

    def forbidden(*args, **kwargs):
        pytest.fail("COM activation is forbidden")

    pythoncom = SimpleNamespace(
        CLSIDFromProgID=lambda value: "fake-clsid", GetActiveObject=active,
        IID_IDispatch="dispatch-iid", COINIT_APARTMENTTHREADED=2,
        CoInitializeEx=lambda flag: calls.append(("init", flag, threading.get_ident())),
        CoUninitialize=lambda: calls.append(("uninit", threading.get_ident())),
        PumpWaitingMessages=lambda: None, CoCreateInstance=forbidden,
    )
    client = SimpleNamespace(dynamic=SimpleNamespace(Dispatch=wrap),
                             Dispatch=forbidden, DispatchEx=forbidden, EnsureDispatch=forbidden)
    monkeypatch.setitem(sys.modules, "pythoncom", pythoncom)
    monkeypatch.setitem(sys.modules, "pywintypes", SimpleNamespace(IID=lambda value: "fake-clsid"))
    monkeypatch.setattr(module, "_win32com_client", lambda: client)
    monkeypatch.setattr(module, "labview_process_inventory", lambda: (observation,))
    monkeypatch.setattr(module, "executable_bitness", lambda path: 64)
    monkeypatch.setattr(module.labview_bitness, "labview_com_bitness_problem", lambda: "")
    monkeypatch.setattr(module.labview_bitness, "current_python_bitness", lambda: 64)
    monkeypatch.setattr(module.labview_bitness, "requested_labview_bitness", lambda: 64)
    monkeypatch.delenv("LV_TRANS_ISOLATED_COM", raising=False)
    return module, pythoncom, application, observation, calls


def test_attach_wraps_existing_interface_without_makepy(binding):
    module, _, application, observation, calls = binding
    bound = module.attach_existing_application()
    assert bound.application is application
    assert bound.observation == observation
    assert bound.metadata["binding_mode"] == "attach_existing_only"
    assert bound.metadata["process_identity_verified"] is False
    assert [entry[0] for entry in calls] == ["attach", "query", "wrap"]
    assert application.AutomaticClose is True  # Strict attachment stays read-only.


def test_attach_resolves_progid_without_nonexistent_pythoncom_api(binding, monkeypatch):
    module, pythoncom, application, _, calls = binding
    resolved = []

    def resolve(value):
        resolved.append(value)
        return "fake-clsid"

    monkeypatch.delattr(pythoncom, "CLSIDFromProgID")
    monkeypatch.setitem(sys.modules, "pywintypes", SimpleNamespace(IID=resolve))
    bound = module.attach_existing_application()
    assert bound.application is application
    assert resolved == ["LabVIEW.Application"]
    assert [entry[0] for entry in calls] == ["attach", "query", "wrap"]


def test_progid_resolution_failure_never_attempts_attachment_or_activation(binding, monkeypatch):
    module, _, _, _, calls = binding

    def resolve(value):
        raise ValueError("unregistered synthetic ProgID")

    monkeypatch.setitem(sys.modules, "pywintypes", SimpleNamespace(IID=resolve))
    with pytest.raises(ExtractError) as caught:
        module.attach_existing_application()
    assert caught.value.code == ExtractErrorCode.COM_BINDING_FAILED
    assert caught.value.details["stage"] == "resolve_class"
    assert not caught.value.session_valid
    assert calls == []


@pytest.mark.parametrize("stage", ["active_object", "query_interface", "metadata"])
def test_attach_failure_is_structured_and_never_activates(binding, monkeypatch, stage):
    module, pythoncom, application, _, calls = binding

    class ComError(Exception):
        hresult = -2147221021

    def fail(*args):
        raise ComError("操作无法使用")

    if stage == "active_object":
        monkeypatch.setattr(pythoncom, "GetActiveObject", fail)
    elif stage == "query_interface":
        monkeypatch.setattr(pythoncom, "GetActiveObject", lambda _: SimpleNamespace(QueryInterface=fail))
    else:
        del application.Version
    with pytest.raises(ExtractError) as caught:
        module.attach_existing_application()
    error = caught.value
    assert not error.session_valid and not error.retryable and not error.recoverable
    assert error.details["stage"] == stage
    if stage != "metadata":
        assert error.details["hresult"] == -2147221021
        assert error.details["hresult_hex"] == "0x800401E3"
    assert error.code == (ExtractErrorCode.COM_ATTACH_UNAVAILABLE if stage == "active_object"
                          else ExtractErrorCode.COM_BINDING_FAILED)


@pytest.mark.parametrize("count", [0, 2])
def test_inventory_must_have_one_candidate_before_com(binding, monkeypatch, count):
    module, _, _, observation, calls = binding
    monkeypatch.setattr(module, "labview_process_inventory", lambda: (observation,) * count)
    with pytest.raises(ExtractError) as caught:
        module.attach_existing_application()
    assert caught.value.code == (ExtractErrorCode.COM_INSTANCE_AMBIGUOUS if count == 2
                                  else ExtractErrorCode.COM_INSTANCE_UNVERIFIED)
    assert calls == []


def test_inventory_change_during_binding_fails_closed(binding, monkeypatch):
    module, _, _, observation, _ = binding
    inventories = iter([(observation,), (module.ProcessObservation(42, 124, observation.executable),)])
    monkeypatch.setattr(module, "labview_process_inventory", lambda: next(inventories))
    with pytest.raises(ExtractError) as caught:
        module.attach_existing_application()
    assert caught.value.code == ExtractErrorCode.COM_INSTANCE_UNVERIFIED


@pytest.mark.parametrize("problem", ["wrong_bitness", "wrong_directory", "isolated"])
def test_binding_mismatch_never_uses_project_or_activation(binding, monkeypatch, problem, tmp_path):
    module, _, application, _, calls = binding
    if problem == "wrong_bitness":
        monkeypatch.setattr(module, "executable_bitness", lambda path: 32)
    elif problem == "wrong_directory":
        application.ApplicationDirectory = str(tmp_path / "other")
    else:
        monkeypatch.setenv("LV_TRANS_ISOLATED_COM", "1")
    with pytest.raises(ExtractError) as caught:
        module.attach_existing_application()
    assert caught.value.code == ExtractErrorCode.COM_BINDING_MISMATCH
    if problem == "isolated":
        assert calls == []


def test_owner_attaches_once_and_releases_on_its_sta(binding):
    module, _, application, _, calls = binding
    owner = module.StaSession()
    threads = []
    try:
        for _ in range(3):
            def operation(lv, attempt):
                assert lv is application
                threads.append(threading.get_ident())
                return {"version": lv.Version}
            assert owner.call(operation, 1, threading.Event())["version"] == "20.0"
        assert owner.state == "attached"
    finally:
        assert owner.close(1)
    assert owner.state == "closed"
    assert len(set(threads)) == 1 and threads[0] != threading.get_ident()
    assert [entry[0] for entry in calls].count("attach") == 1
    init = next(entry for entry in calls if entry[0] == "init")
    uninit = next(entry for entry in calls if entry[0] == "uninit")
    assert init[2] == uninit[1] == threads[0]


def test_timeout_does_not_replace_owner_or_accept_late_result(binding):
    module, _, _, _, calls = binding
    owner = module.StaSession()
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    actions = []

    def operation(lv, attempt):
        entered.set()
        release.wait(3)
        try:
            attempt.checkpoint()
            actions.append("late-read")
            return lv.Version
        finally:
            completed.set()

    try:
        with pytest.raises(ComTimeoutError):
            owner.call(operation, 0.03, threading.Event())
        assert entered.is_set() and owner.state == "invalid"
        with pytest.raises(ExtractError) as error:
            owner.call(lambda lv, attempt: "replacement", 1, threading.Event())
        assert error.value.code == ExtractErrorCode.LV_SESSION_UNHEALTHY
        assert not owner.close(0.01)
    finally:
        release.set()
        assert completed.wait(1)
        assert owner.close(1)
    assert actions == []
    assert [entry[0] for entry in calls].count("attach") == 1


def test_binding_failure_is_sticky_even_with_fresh_cancel_event(binding, monkeypatch):
    module, pythoncom, _, _, calls = binding
    def fail(_):
        calls.append(("failed-attach",))
        raise RuntimeError("ROT unavailable")
    monkeypatch.setattr(pythoncom, "GetActiveObject", fail)
    owner = module.StaSession()
    try:
        with pytest.raises(ExtractError) as first:
            owner.call(lambda lv, attempt: lv.Version, 1, threading.Event())
        assert first.value.code == ExtractErrorCode.COM_BINDING_FAILED
        assert owner.state == "invalid"
        with pytest.raises(ExtractError):
            owner.call(lambda lv, attempt: lv.Version, 1, threading.Event())
        assert [entry[0] for entry in calls].count("failed-attach") == 1
    finally:
        assert owner.close(1)


def test_observation_change_after_attach_never_rebinds(binding, monkeypatch):
    module, _, _, observation, calls = binding
    owner = module.StaSession()
    try:
        assert owner.call(lambda lv, attempt: lv.Version, 1, threading.Event()) == "20.0"
        monkeypatch.setattr(module, "labview_process_inventory", lambda: (
            module.ProcessObservation(observation.pid, observation.created + 1, observation.executable),))
        with pytest.raises(ExtractError) as caught:
            owner.call(lambda lv, attempt: pytest.fail("must not operate after identity changed"), 1, threading.Event())
        assert caught.value.code == ExtractErrorCode.COM_INSTANCE_UNVERIFIED
        assert owner.state == "invalid"
    finally:
        assert owner.close(1)
    assert [entry[0] for entry in calls].count("attach") == 1


@pytest.mark.parametrize("value", [None, "LabVIEW.Application", b"LabVIEW.Application"])
def test_invalid_dispatch_interface_never_reaches_wrapper(binding, monkeypatch, value):
    module, pythoncom, _, _, calls = binding
    monkeypatch.setattr(pythoncom, "GetActiveObject", lambda _: SimpleNamespace(QueryInterface=lambda iid: value))
    with pytest.raises(ExtractError) as caught:
        module.attach_existing_application()
    assert caught.value.code == ExtractErrorCode.COM_BINDING_FAILED
    assert caught.value.details["stage"] == "dynamic_wrap"
    assert not any(entry[0] == "wrap" for entry in calls)


@pytest.mark.parametrize("name,value", [("Version", None), ("Version", ""),
    ("Version", 20), ("ApplicationDirectory", None), ("ApplicationDirectory", "relative")])
def test_runtime_metadata_is_not_coerced_into_valid_strings(binding, name, value):
    module, _, application, _, _ = binding
    setattr(application, name, value)
    with pytest.raises(ExtractError) as caught:
        module.attach_existing_application()
    assert caught.value.code == ExtractErrorCode.COM_BINDING_FAILED
    assert caught.value.details["stage"] == "metadata"
    assert not caught.value.session_valid


@pytest.mark.parametrize("machine,bits", [(0x14C, 32), (0x8664, 64), (0xAA64, 64), (0xFFFF, None)])
def test_pe_machine_is_read_from_file(tmp_path, machine, bits):
    import struct
    from lv_trans.bridge.com_binding import executable_bitness
    data = bytearray(70)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 60, 64)
    data[64:68] = b"PE\0\0"
    struct.pack_into("<H", data, 68, machine)
    path = tmp_path / "LabVIEW.exe"
    path.write_bytes(data)
    if bits is None:
        with pytest.raises(ValueError, match="Unsupported PE machine"):
            executable_bitness(path)
    else:
        assert executable_bitness(path) == bits


@pytest.mark.parametrize("data", [b"", b"MZ", b"x" * 64, b"MZ" + b"\0" * 62])
def test_invalid_pe_headers_fail_closed(tmp_path, data):
    from lv_trans.bridge.com_binding import executable_bitness
    path = tmp_path / "LabVIEW.exe"
    path.write_bytes(data)
    with pytest.raises(ValueError):
        executable_bitness(path)


@pytest.mark.parametrize("phase", ["bind", "verify", "init", "pump"])
def test_unexpected_owner_boundary_failures_are_sticky(binding, monkeypatch, phase):
    module, pythoncom, _, _, calls = binding
    failed = threading.Event()
    def fail(*args, **kwargs):
        failed.set()
        raise OSError("unexpected owner boundary failure")
    owner = module.StaSession(bind=fail if phase == "bind" else None,
                              verify=fail if phase == "verify" else None)
    if phase == "init":
        monkeypatch.setattr(pythoncom, "CoInitializeEx", fail)
    elif phase == "pump":
        monkeypatch.setattr(pythoncom, "PumpWaitingMessages", fail)
    try:
        if phase in ("verify", "pump"):
            assert owner.call(lambda lv, attempt: lv.Version, 1) == "20.0"
        if phase == "pump":
            assert failed.wait(1)
            # Synchronize with owner shutdown, without closing/resetting it.
            owner._thread.join(1)
            assert not owner._thread.is_alive()
        else:
            with pytest.raises(ExtractError) as caught:
                owner.call(lambda lv, attempt: lv.Version, 1)
            assert caught.value.code == ExtractErrorCode.COM_BINDING_FAILED
            assert not caught.value.session_valid
        assert owner.state == "invalid"
        with pytest.raises(ExtractError) as caught:
            owner.call(lambda lv, attempt: pytest.fail("must not retry"), 1)
        assert caught.value.code == ExtractErrorCode.LV_SESSION_UNHEALTHY
    finally:
        assert owner.close(1)
    if phase == "init":
        assert not any(entry[0] in ("attach", "uninit") for entry in calls)


def test_rot_change_does_not_replace_pinned_reference(binding, monkeypatch):
    module, pythoncom, application, _, calls = binding
    owner = module.StaSession()
    try:
        assert owner.call(lambda lv, attempt: lv.Version, 1) == "20.0"
        monkeypatch.setattr(pythoncom, "GetActiveObject", lambda _: pytest.fail("ROT must not be re-read"))
        application.Version = "same-reference"
        assert owner.call(lambda lv, attempt: lv.Version, 1) == "same-reference"
    finally:
        assert owner.close(1)
    assert [entry[0] for entry in calls].count("attach") == 1


def test_failed_callback_releases_traceback_com_locals_before_uninitialize(binding, monkeypatch):
    import weakref
    module, pythoncom, _, observation, _ = binding
    refs, destroyed, uninit = [], [], []
    class Application:
        def __del__(self):
            destroyed.append(threading.get_ident())
    def bind(**kwargs):
        app = Application()
        refs.append(weakref.ref(app))
        return module.BoundApplication(app, observation, {})
    monkeypatch.setattr(pythoncom, "CoUninitialize", lambda: uninit.append((threading.get_ident(), refs[0]() is None)))
    owner = module.StaSession(bind=bind)
    def operation(lv, attempt):
        # A chained exception normally retains both these COM-bearing frames.
        try:
            raise ValueError("original")
        except ValueError as cause:
            raise module.binding_error(ExtractErrorCode.COM_BINDING_FAILED, "failed", "callback", cause) from cause
    try:
        with pytest.raises(ExtractError) as caught:
            owner.call(operation, 1)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
    finally:
        assert owner.close(1)
    assert len(destroyed) == 1
    assert uninit == [(destroyed[0], True)]
    assert destroyed[0] != threading.get_ident()


def test_captured_cancel_event_and_queued_work_cannot_restore_session(binding):
    module, _, _, _, _ = binding
    owner = module.StaSession()
    entered, release, cancel = threading.Event(), threading.Event(), threading.Event()
    errors, actions = [], []
    def blocked(lv, attempt):
        entered.set()
        release.wait(3)
        attempt.checkpoint()
        actions.append("late")
    def call(operation, event):
        try:
            owner.call(operation, 1, event)
        except Exception as exc:
            errors.append(exc)
    first = threading.Thread(target=call, args=(blocked, cancel))
    second = threading.Thread(target=call, args=(lambda lv, attempt: actions.append("queued"), threading.Event()))
    try:
        first.start()
        assert entered.wait(1)
        second.start()
        cancel.set()
        first.join(1)
        second.join(1)
        assert not first.is_alive() and not second.is_alive()
        assert len(errors) == 2 and owner.state == "invalid"
        assert any(isinstance(exc, module.SessionCanceledError) for exc in errors)
        assert any(isinstance(exc, ExtractError) and exc.code == ExtractErrorCode.LV_SESSION_UNHEALTHY for exc in errors)
    finally:
        release.set()
        first.join(1)
        if second.ident is not None:
            second.join(1)
        assert owner.close(1)
    assert actions == []


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), "invalid", None])
def test_invalid_deadlines_have_positive_finite_defaults(value):
    import math
    from lv_trans.bridge.com_binding import positive_timeout
    assert math.isfinite(positive_timeout(value)) and positive_timeout(value) > 0


@pytest.mark.parametrize("channel", ["result", "diagnostic"])
def test_non_plain_transfer_fails_closed_and_releases_on_owner(binding, channel):
    module, _, _, _, calls = binding
    destroyed = []
    class Reference:
        def __del__(self):
            destroyed.append(threading.get_ident())
    def operation(lv, attempt):
        value = {"nested": [Reference()]}
        if channel == "diagnostic":
            raise ExtractError(ExtractErrorCode.LV_STATE_PROBE_FAILED, "probe failed", details=value)
        return value
    owner = module.StaSession()
    try:
        with pytest.raises(ExtractError) as caught:
            owner.call(operation, 1)
        assert caught.value.code == ExtractErrorCode.COM_BINDING_FAILED
        assert caught.value.details["classification"] == "non_plain_" + channel
        assert not caught.value.session_valid and owner.state == "invalid"
        assert caught.value.__cause__ is None and caught.value.__context__ is None
        with pytest.raises(ExtractError) as gated:
            owner.call(lambda lv, attempt: pytest.fail("must not retry"), 1)
        assert gated.value.code == ExtractErrorCode.LV_SESSION_UNHEALTHY
    finally:
        assert owner.close(1)
    owner_id = next(entry[-1] for entry in calls if entry[0] == "init")
    assert destroyed == [owner_id]
    assert owner_id != threading.get_ident()
    assert [entry[0] for entry in calls].count("attach") == 1


def test_owner_thread_start_failure_is_sticky_and_close_is_safe(binding, monkeypatch):
    module, _, _, _, calls = binding
    def fail(thread):
        raise RuntimeError("thread start unavailable")
    monkeypatch.setattr(module.threading.Thread, "start", fail)
    owner = module.StaSession()
    try:
        with pytest.raises(ExtractError) as caught:
            owner.call(lambda lv, attempt: pytest.fail("must not execute"), 1)
        assert caught.value.code == ExtractErrorCode.COM_BINDING_FAILED
        assert caught.value.details["stage"] == "sta_start"
        assert owner.state == "invalid"
        with pytest.raises(ExtractError) as gated:
            owner.call(lambda lv, attempt: pytest.fail("must not retry"), 1)
        assert gated.value.code == ExtractErrorCode.LV_SESSION_UNHEALTHY
    finally:
        assert owner.close(1)
    assert calls == []


def test_timed_out_sta_is_pending_until_actual_thread_exit(binding):
    module, _, _, _, calls = binding
    owner = module.StaSession()
    entered, release = threading.Event(), threading.Event()
    def operation(lv, attempt):
        entered.set()
        release.wait(2)
        attempt.checkpoint()
    try:
        with pytest.raises(ComTimeoutError): owner.call(operation, 0.03)
        assert entered.is_set()
        observation = owner.resource_observation()
        assert observation.supported and observation.worker_alive and observation.pending
        assert not observation.released and not observation.healthy
        assert not owner.close(0.01)
        assert owner.resource_observation().pending
    finally:
        release.set()
        assert owner.close(1)
    assert owner.resource_observation().released
    assert not owner.resource_observation().pending
    assert [entry[0] for entry in calls].count('attach') == 1


def test_single_and_batch_share_existing_sta_owner_pending_capacity(binding, tmp_path):
    from lv_trans.bridge.client import ViAdvisorClient
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.batch.orchestrator import BatchConverter
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.ai.service import resolve_ai_runtime
    from lv_trans.contracts.targets import TargetLanguage
    client = ViAdvisorClient()
    entered, release = threading.Event(), threading.Event()
    attempted = []
    class Agent:
        def __init__(self): self.client = client
        def extract(self, task):
            attempted.append(True)
            def blocked(lv, attempt): entered.set(); release.wait(2); attempt.checkpoint()
            return client._sta_session.call(blocked, 0.03)
    agent = Agent()
    runtime = resolve_ai_runtime(AiClient(AiConfig()), use_ai=False)
    folder = tmp_path / 'vis'; folder.mkdir()
    vi = folder / 'one.vi'; vi.write_bytes(b'fixture')
    single = SingleVIPipeline(output_dir=tmp_path / 'single', agent=agent, ai_runtime=runtime)
    batch = BatchConverter(agent=agent, ai_runtime=runtime, max_retries=1)
    try:
        with pytest.raises(ComTimeoutError): single.run(vi, use_fixture=False)
        assert entered.is_set() and client.resource_observation().pending
        assert single._application.context.owner_resources.observation().pending == 1
        result = batch.convert_folder(folder, TargetLanguage.PYTHON, tmp_path / 'batch')
        assert result.failed == 1 and attempted == [True]
        assert batch._application.context.owner_resources.observation().pending == 1
        assert single._application.context.ledger.observation()['resource'] == 1
    finally:
        release.set()
        assert client._sta_session.close(1)
    assert single._application.context.owner_resources.observation().active == 0
    assert single._application.context.ledger.observation()['resource'] == 0


def test_direct_client_cancel_capture_does_not_follow_replaced_operation_event(binding):
    from lv_trans.bridge.client import ViAdvisorClient
    client = ViAdvisorClient()
    old, current = threading.Event(), threading.Event()
    client.set_cancel_event(old)
    cancel = client.capture_resource_cancel()
    client.set_cancel_event(current)
    cancel()
    assert old.is_set() and not current.is_set()
    assert client._sta_session.close(1)


def _allow_fake_activation(binding, monkeypatch):
    module, pythoncom, application, observation, calls = binding
    client = module._win32com_client()
    def dispatch(progid):
        assert progid == "LabVIEW.Application"
        calls.append(("activate", threading.get_ident()))
        return application
    monkeypatch.setattr(client, "Dispatch", dispatch)
    monkeypatch.setattr(pythoncom, "GetActiveObject", lambda _: pytest.fail("activation must retain its reference"))
    return client


@pytest.mark.parametrize("existing", [False, True])
def test_explicit_activation_keeps_reference_on_owner_sta(binding, monkeypatch, existing):
    from pathlib import Path
    from lv_trans.bridge.client import ViAdvisorClient
    module, _, application, observation, calls = binding
    _allow_fake_activation(binding, monkeypatch)
    observations = [(observation,)] if existing else [()]
    monkeypatch.setattr(module, "labview_process_inventory",
                        lambda: observations.pop(0) if observations else (observation,))
    client = ViAdvisorClient(allow_com_activation=True, expected_executable=Path(observation.executable))
    try:
        assert client.connect() == "20.0"
        application.Version = "same-reference"
        assert client.connect() == "same-reference"
        metadata = client._sta_session.call(lambda lv, attempt: {
            "thread": threading.get_ident(), "same_reference": lv is application}, 1)
        assert metadata["same_reference"]
    finally:
        client.close()
    assert application.AutomaticClose is False  # Never restore auto-quit on release.
    assert [item[0] for item in calls].count("activate") == 1
    assert not any(item[0] == "attach" for item in calls)
    owner_id = next(item[-1] for item in calls if item[0] == "init")
    assert owner_id != threading.get_ident()
    assert metadata["thread"] == owner_id
    assert all(item[-1] == owner_id for item in calls if item[0] in ("activate", "wrap", "uninit"))
    assert client.resource_observation().released


@pytest.mark.parametrize("problem", ["ambiguous", "unreadable", "wrong_install", "wrong_bitness"])
def test_explicit_activation_checks_before_start(binding, monkeypatch, problem, tmp_path):
    from pathlib import Path
    module, _, _, observation, calls = binding
    _allow_fake_activation(binding, monkeypatch)
    if problem == "ambiguous":
        monkeypatch.setattr(module, "labview_process_inventory", lambda: (observation, observation))
    elif problem == "unreadable":
        def unreadable():
            raise PermissionError("identity query denied")
        monkeypatch.setattr(module, "labview_process_inventory", unreadable)
    elif problem == "wrong_install":
        other = tmp_path / "other.exe"
        other.write_bytes(b"fixture")
        monkeypatch.setattr(module, "labview_process_inventory", lambda: (
            module.ProcessObservation(41, 123, str(other)),))
    else:
        monkeypatch.setattr(module, "executable_bitness", lambda _: 32)
    with pytest.raises(ExtractError) as caught:
        module.activate_application(expected_executable=Path(observation.executable))
    assert not caught.value.session_valid
    assert caught.value.details["binding_mode"] == module.ACTIVATION_MODE
    assert not any(item[0] == "activate" for item in calls)


@pytest.mark.parametrize("problem", ["changed", "ambiguous", "absent", "metadata", "recheck"])
def test_explicit_activation_preserves_post_start_identity_checks(binding, monkeypatch, problem):
    from pathlib import Path
    module, _, application, observation, calls = binding
    _allow_fake_activation(binding, monkeypatch)
    changed = module.ProcessObservation(42, 124, observation.executable)
    rows = [(observation,), (observation,), (observation,)]
    if problem == "changed":
        rows[1] = (changed,)
    elif problem == "ambiguous":
        rows[1] = (observation, changed)
    elif problem == "absent":
        rows[1] = ()
    elif problem == "metadata":
        application.ApplicationDirectory = "relative"
    else:
        rows[2] = (changed,)
    monkeypatch.setattr(module, "labview_process_inventory", lambda: rows.pop(0))
    with pytest.raises(ExtractError) as caught:
        module.activate_application(expected_executable=Path(observation.executable))
    assert not caught.value.session_valid
    assert caught.value.details["binding_mode"] == module.ACTIVATION_MODE
    assert [item[0] for item in calls].count("activate") == 1


@pytest.mark.parametrize("pinned", [False, True])
def test_activation_failure_is_sticky_without_rot_fallback(binding, monkeypatch, pinned):
    from pathlib import Path
    from lv_trans.bridge.client import ViAdvisorClient
    module, _, _, observation, calls = binding
    dispatch = _allow_fake_activation(binding, monkeypatch)
    class Denied(Exception):
        hresult = -2147024891
    def fail(_):
        calls.append(("activate", threading.get_ident()))
        raise Denied("access denied")
    monkeypatch.setattr(dispatch, "Dispatch", fail)
    client = ViAdvisorClient(allow_com_activation=True, expected_executable=Path(observation.executable),
                             pinned_application=pinned)
    try:
        with pytest.raises(ExtractError) as caught:
            client.connect()
        assert caught.value.details["stage"] == "activate"
        assert caught.value.details["hresult_hex"] == "0x80070005"
        assert caught.value.details["binding_mode"] == (module.PINNED_ACTIVATION_MODE if pinned else module.ACTIVATION_MODE)
        with pytest.raises(ExtractError):
            client.connect()
    finally:
        client.close()
    assert [item[0] for item in calls].count("activate") == 1


@pytest.mark.parametrize("pinned", [False, True])
def test_activation_timeout_drops_late_reference_without_rebind(binding, monkeypatch, pinned):
    from pathlib import Path
    from lv_trans.bridge.client import ViAdvisorClient
    module, _, application, observation, calls = binding
    dispatch = _allow_fake_activation(binding, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    def blocked(_):
        calls.append(("activate", threading.get_ident()))
        entered.set()
        release.wait(2)
        return application
    monkeypatch.setattr(dispatch, "Dispatch", blocked)
    client = ViAdvisorClient(allow_com_activation=True, expected_executable=Path(observation.executable),
                             readiness_timeout_seconds=0.03, pinned_application=pinned)
    try:
        with pytest.raises(ComTimeoutError) as caught:
            client.connect()
        assert entered.is_set()
        assert caught.value.details["binding_mode"] == (module.PINNED_ACTIVATION_MODE if pinned else module.ACTIVATION_MODE)
        assert client.resource_observation().pending
        with pytest.raises(ExtractError):
            client.connect()
    finally:
        release.set()
        client.close()
    assert client.resource_observation().released
    assert not any(item[0] == "wrap" for item in calls)
    assert [item[0] for item in calls].count("activate") == 1


@pytest.mark.parametrize("value", [None, 1, "true"])
def test_client_activation_requires_explicit_bool(value):
    from lv_trans.bridge.client import ViAdvisorClient
    with pytest.raises(TypeError, match="explicit bool"):
        ViAdvisorClient(allow_com_activation=value)


def test_client_activation_requires_named_installation():
    from lv_trans.bridge.client import ViAdvisorClient
    with pytest.raises(ValueError, match="expected_executable"):
        ViAdvisorClient(allow_com_activation=True)


def test_agent_and_broker_default_clients_use_verified_activation(monkeypatch, tmp_path):
    from lv_trans.bridge.agent import LvTransAgent
    from lv_trans.bridge.client import ViAdvisorClient
    from lv_trans.bridge.com_binding import PINNED_ACTIVATION_MODE, BINDING_MODE
    from lv_trans.concurrency.com_broker import _default_client_factory

    executable = tmp_path / "LabVIEW.exe"
    monkeypatch.setenv("LV_TRANS_LABVIEW_EXE", str(executable))
    clients = [LvTransAgent().client, _default_client_factory(), ViAdvisorClient()]
    try:
        assert [client._sta_session._binding_mode for client in clients] == [
            PINNED_ACTIVATION_MODE, PINNED_ACTIVATION_MODE, BINDING_MODE,
        ]
        assert all(client._expected_executable == executable for client in clients[:2])
    finally:
        for client in clients:
            client.close()


def test_pinned_client_reuses_verified_interface_without_global_process_gate(binding, monkeypatch):
    from pathlib import Path
    from lv_trans.bridge.client import ViAdvisorClient
    module, _, application, observation, calls = binding
    _allow_fake_activation(binding, monkeypatch)
    monkeypatch.setattr(module, "labview_process_inventory",
                        lambda: pytest.fail("Unrelated process inventory is not COM object identity"))
    bound_values = []
    activate = module.activate_pinned_application
    def capture(**kwargs):
        bound = activate(**kwargs)
        bound_values.append(bound.metadata)
        return bound
    monkeypatch.setattr(module, "activate_pinned_application", capture)
    client = ViAdvisorClient(allow_com_activation=True, pinned_application=True,
                             expected_executable=Path(observation.executable))
    try:
        client.connect()
        client.connect()
        metadata = bound_values[0]
        assert metadata["binding_mode"] == module.PINNED_ACTIVATION_MODE
        assert metadata["observed_pid"] is None
        assert metadata["process_identity_verified"] is False
        assert application.AutomaticClose is False
    finally:
        client.close()
    assert [item[0] for item in calls].count("activate") == 1


def test_pinned_interface_metadata_drift_stops_without_rebinding(binding, monkeypatch):
    from pathlib import Path
    from lv_trans.bridge.client import ViAdvisorClient
    module, _, application, observation, calls = binding
    _allow_fake_activation(binding, monkeypatch)
    client = ViAdvisorClient(allow_com_activation=True, pinned_application=True,
                             expected_executable=Path(observation.executable))
    try:
        client.connect()
        application.Version = "21.0"
        with pytest.raises(ExtractError) as caught:
            client.connect()
        assert caught.value.details["stage"] == "pinned_recheck"
        assert not caught.value.session_valid
        with pytest.raises(ExtractError):
            client.connect()
    finally:
        client.close()
    assert [item[0] for item in calls].count("activate") == 1


@pytest.mark.parametrize("problem", ["directory", "bits", "isolated"])
def test_pinned_activation_rejects_unverified_installation(binding, monkeypatch, problem, tmp_path):
    from pathlib import Path
    module, _, application, observation, calls = binding
    _allow_fake_activation(binding, monkeypatch)
    if problem == "directory":
        application.ApplicationDirectory = str(tmp_path / "other")
    elif problem == "bits":
        monkeypatch.setattr(module, "executable_bitness", lambda path: 32)
    else:
        monkeypatch.setenv("LV_TRANS_ISOLATED_COM", "1")
    with pytest.raises(ExtractError) as caught:
        module.activate_pinned_application(expected_executable=Path(observation.executable))
    assert caught.value.code == ExtractErrorCode.COM_BINDING_MISMATCH
    assert not caught.value.session_valid
    assert not any(item[0] == "attach" for item in calls)
