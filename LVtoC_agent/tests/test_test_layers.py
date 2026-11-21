"""Contract tests for verification-layer metadata, not real environment qualification."""
import os
from types import SimpleNamespace

import pytest

from conftest import KNOWN_REAL_REQUIREMENTS, resolve_test_layer


pytestmark = pytest.mark.contract


def mark(name, *args, **kwargs):
    return SimpleNamespace(name=name, args=args, kwargs=kwargs)


@pytest.mark.parametrize("module,layer", [
    ("test_build_array.py", "unit"),
    ("test_delivery_gate.py", "contract"),
    ("test_agent_runtime_context.py", "integration"),
])
def test_legacy_targets_are_explicit(module, layer):
    assert resolve_test_layer(module, "test_example", []) == (layer, ())


def test_new_module_needs_an_explicit_target():
    with pytest.raises(ValueError, match="explicitly declare"):
        resolve_test_layer("test_new_boundary.py", "test_example", [])
    assert resolve_test_layer("test_new_boundary.py", "test_example", [mark("unit")]) == ("unit", ())


@pytest.mark.parametrize("markers,reason", [
    ([mark("unit"), mark("unit")], "duplicate"),
    ([mark("unit"), mark("integration")], "conflicting"),
    ([mark("unit", "allow_io")], "no arguments"),
    ([mark("unit", io=True)], "no arguments"),
    ([mark("contract")], "legacy default"),
])
def test_invalid_primary_declarations_fail(markers, reason):
    with pytest.raises(ValueError, match=reason):
        resolve_test_layer("test_build_array.py", "test_example", markers)


@pytest.mark.parametrize("real", [
    mark("requires_real_environment"),
    mark("requires_real_environment", "unknown"),
    mark("requires_real_environment", ["native_gui"]),
    mark("requires_real_environment", "native_gui", "native_gui"),
    mark("requires_real_environment", capability="native_gui"),
])
def test_malformed_real_requirements_fail(real):
    with pytest.raises(ValueError, match="known capability"):
        resolve_test_layer("test_new_boundary.py", "test_example", [mark("integration"), real])


def test_real_requirements_need_integration_and_are_not_a_layer_override():
    real = mark("requires_real_environment", "labview")
    with pytest.raises(ValueError, match="require the integration"):
        resolve_test_layer("test_new_boundary.py", "test_example", [mark("unit"), real])
    with pytest.raises(ValueError, match="duplicate real"):
        resolve_test_layer("test_new_boundary.py", "test_example", [mark("integration"), real, real])
    assert resolve_test_layer("test_new_boundary.py", "test_example", [
        mark("integration"), real,
    ]) == ("integration", ("labview",))


@pytest.mark.parametrize("module,function", sorted(KNOWN_REAL_REQUIREMENTS))
def test_known_native_gui_cannot_be_downscoped(module, function):
    assert resolve_test_layer(module, function, []) == ("integration", ("native_gui",))
    with pytest.raises(ValueError, match="cannot be removed"):
        resolve_test_layer(module, function, [mark("requires_real_environment", "model_service")])


def test_filename_and_function_spelling_do_not_grant_qualification():
    assert resolve_test_layer("test_new_boundary.py", "test_real_labview", [
        mark("integration"),
    ]) == ("integration", ())
    with pytest.raises(ValueError, match="explicitly declare"):
        resolve_test_layer("nested/test_build_array.py", "test_example", [])


def test_owned_manifest_requires_all_program_pins():
    from pathlib import Path
    from scripts.run_owned_resource_tests import AUTHORIZATION, GROUP_NODES, verify_source
    manifest = {"schema": 1, "authorization": AUTHORIZATION, "root": str(Path(__file__).resolve().parents[1]),
                "groups": GROUP_NODES, "source_pins": {}}
    with pytest.raises(PermissionError, match="pins are missing"):
        verify_source(manifest)


def test_owned_audit_launch_authority_is_single_use():
    import threading
    from scripts.run_owned_resource_tests import OwnedPolicy
    policy = object.__new__(OwnedPolicy)
    policy.pending = threading.local()
    policy._launch = threading.local()
    policy.allow_test_io = False
    policy.violations = []
    policy.denial_sites = []
    expected = (None, "fixed command", None, {"PATH": "fixed"})
    policy.pending.audit_events = {"subprocess.Popen": expected}
    policy.audit("subprocess.Popen", expected)
    assert policy.pending.audit_events == {}
    with pytest.raises(PermissionError, match="external operation"):
        policy.audit("subprocess.Popen", expected)
    assert policy.violations == ["subprocess.Popen"]


def test_owned_audit_tuple_cannot_be_authorized_by_boolean():
    import threading
    from scripts.run_owned_resource_tests import OwnedPolicy
    policy = object.__new__(OwnedPolicy)
    policy.pending = threading.local()
    policy.pending.allow = True
    policy.pending.audit_events = {"subprocess.Popen": (None, "fixed", None, {})}
    policy.violations = []
    with pytest.raises(PermissionError, match="tuple differs"):
        policy.audit("subprocess.Popen", (None, "different", None, {}))
    assert policy.violations == ["owned-audit-tuple-mismatch:subprocess.Popen"]


@pytest.mark.parametrize("change", ["third_worker", "wrong_parent", "negative_handle", "unknown_node", "child_spawn"])
def test_owned_pool_refuses_undeclared_worker_authority(change):
    import os
    from scripts.run_owned_resource_tests import GROUP_NODES, OwnedPolicy
    policy = object.__new__(OwnedPolicy)
    policy.manifest = {"groups": GROUP_NODES}
    policy.current = GROUP_NODES["pool"][0]
    policy.spawn_count = 0
    policy.child = False
    request = {"parent_pid": os.getpid(), "pipe_handle": 123}
    if change == "third_worker":
        policy.spawn_count = 2
    elif change == "wrong_parent":
        request["parent_pid"] += 1
    elif change == "negative_handle":
        request["pipe_handle"] = -1
    elif change == "unknown_node":
        policy.current = "not-an-authorized-node"
    else:
        policy.child = True
    with pytest.raises(PermissionError):
        policy.validate_worker_request(request)


@pytest.mark.parametrize("option", ["argv", "shell", "executable", "no_node"])
def test_owned_node_refuses_unbound_launch_before_process_creation(tmp_path, option):
    from scripts.run_owned_resource_tests import GROUP_NODES, OwnedPolicy
    policy = object.__new__(OwnedPolicy)
    policy.current = GROUP_NODES["node"][0]
    policy.manifest = {"groups": GROUP_NODES, "node_plans": {
        policy.current: ["node.exe", "--input-type=module", "--eval", "fixed", "none"]}}
    policy.root = tmp_path
    policy.output = tmp_path
    policy.group = "node"
    policy.child = False
    command = ["node.exe", "--input-type=module", "--eval", "different", "none"]
    options = {}
    if option == "shell":
        options["shell"] = True
    elif option == "executable":
        options["executable"] = "other.exe"
    elif option == "no_node":
        policy.current = "not-an-authorized-node"
    with pytest.raises(PermissionError):
        policy._validate(command, options)


def test_owned_tool_and_output_paths_fail_closed(tmp_path):
    from scripts.run_owned_resource_tests import OwnedPolicy
    tool = tmp_path / "node.exe"
    tool.write_bytes(b"changed-tool")
    policy = object.__new__(OwnedPolicy)
    policy.output = tmp_path
    policy.manifest = {"tools": {"node": {"path": str(tool), "sha256": "0" * 64}}}
    with pytest.raises(PermissionError, match="identity changed"):
        policy.tool("node")
    with pytest.raises(PermissionError, match="outside owned"):
        policy.own(tmp_path.parent / "unowned-output")


@pytest.mark.parametrize("change", ["inactive", "wrong_path", "wrong_root", "extra_capability", "unknown_node"])
def test_owned_gui_permit_preserves_exact_real_scope(tmp_path, monkeypatch, change):
    from pathlib import Path
    import scripts.run_owned_resource_tests as owned
    root = Path(__file__).resolve().parents[1]
    path = root / "tests/test_reentrancy_audit.py"
    policy = object.__new__(owned.OwnedPolicy)
    policy.child = False
    policy.group = "tk"
    policy.root = root
    policy.manifest = {"groups": owned.GROUP_NODES, "source_pins": {
        "tests/test_reentrancy_audit.py": owned.digest(path)}}
    monkeypatch.setattr(owned, "_ACTIVE", policy)
    item = SimpleNamespace(path=path, config=SimpleNamespace(rootpath=root),
                           nodeid=owned.GROUP_NODES["tk"][0], _lv_real_requirements=("native_gui",))
    if change == "inactive":
        monkeypatch.setattr(owned, "_ACTIVE", None)
    elif change == "wrong_path":
        copy = tmp_path / path.name
        copy.write_bytes(path.read_bytes())
        item.path = copy
    elif change == "wrong_root":
        item.config.rootpath = tmp_path
    elif change == "extra_capability":
        item._lv_real_requirements = ("native_gui", "labview")
    else:
        item.nodeid = "tests/test_other.py::test_gui"
    assert owned.NativeGuiPermit(policy).allows(item) is False


@pytest.mark.parametrize("failure", ["member", "image", "hash", "open", "query", "creation",
                                     "terminate", "wait", "exit", "close", "none"])
def test_owned_compiler_auxiliary_requires_held_identity_and_confirmed_exit(tmp_path, failure):
    pytest.importorskip("_winapi")
    from scripts.run_owned_resource_tests import WindowsJob, digest
    image = tmp_path / "vctip.exe"
    image.write_bytes(b"pinned compiler auxiliary")
    calls = []

    class Function:
        def __init__(self, name, result):
            self.name, self.result = name, result

        def __call__(self, *args):
            calls.append(self.name)
            return self.result(*args)

    def query(handle, flags, buffer, length):
        buffer.value = str(image if failure != "image" else tmp_path / "other.exe")
        return failure != "query"

    def member(handle, job, result):
        result._obj.value = failure != "member"
        return True

    def creation(handle, *stamps):
        stamps[0]._obj.dwLowDateTime = 1234
        return failure != "creation"

    def exit_code(handle, result):
        result._obj.value = 259 if failure == "exit" else 74
        return True

    kernel = SimpleNamespace(**{
        name: Function(name, result) for name, result in {
            "OpenProcess": lambda *args: 0 if failure == "open" else 123,
            "QueryFullProcessImageNameW": query, "IsProcessInJob": member,
            "GetProcessTimes": creation,
            "TerminateProcess": lambda *args: failure != "terminate",
            "WaitForSingleObject": lambda *args: 258 if failure == "wait" else 0,
            "GetExitCodeProcess": exit_code,
            "CloseHandle": lambda *args: failure != "close",
        }.items()
    })
    job = object.__new__(WindowsJob)
    job.kernel, job.handle, job.planned_helper_cleanup = kernel, 456, []
    pin = {"path": str(image), "sha256": "0" * 64 if failure == "hash" else digest(image)}
    if failure == "none":
        job.close_expected_helper(pin, 999)
        row = job.planned_helper_cleanup[0]
        assert row["membership_verified_on_held_handle"] and row["creation_filetime"] == 1234
        assert row["termination_requested"] and row["actual_exit_code"] == 74
        assert row["wait_result"] == 0 and row["held_handle_closed"]
    else:
        with pytest.raises((OSError, RuntimeError, PermissionError)):
            job.close_expected_helper(pin, 999)
    if failure in ("member", "image", "hash", "open", "query", "creation"):
        assert "TerminateProcess" not in calls
    if failure != "open":
        assert calls[-1] == "CloseHandle"


@pytest.mark.parametrize("failure", ["group", "guard", "direct_exit", "direct_wait"])
def test_owned_compiler_auxiliary_is_unavailable_before_direct_success(monkeypatch, failure):
    _winapi = pytest.importorskip("_winapi")
    from scripts.run_owned_resource_tests import expected_compiler_helper
    monkeypatch.setattr(_winapi, "WaitForSingleObject", lambda *args: 258 if failure == "direct_wait" else 0)
    monkeypatch.setattr(_winapi, "GetExitCodeProcess", lambda *args: 1 if failure == "direct_exit" else 0)
    policy = SimpleNamespace(group="node" if failure == "group" else "c",
                             violations=["denied"] if failure == "guard" else [],
                             process_handles=[({}, 123)], manifest={"tools": {"vctip": {"path": "unused"}}})
    assert expected_compiler_helper(policy) is None


@pytest.mark.parametrize("mode,flags,expected", [
    ("r", 0, True), ("rb", 0, True), (None, 0, True),
    ("r+", 0, False), ("w", 0, False), ("a", 0, False),
    (None, os.O_WRONLY, False), (None, os.O_RDWR, False), (None, os.O_CREAT, False),
    (None, os.O_APPEND, False),
])
def test_synthetic_config_loader_open_mode_is_read_only(mode, flags, expected):
    from scripts.run_config_loader_tests import readonly_open
    assert readonly_open(("fixture", mode, flags)) is expected


@pytest.mark.parametrize("failure", [
    "node", "phase", "thread", "reused", "code_identity", "code_name",
    "code_file", "missing_path", "relative_path", "outside", "layout", "environment",
])
def test_synthetic_config_loader_admission_fails_closed(tmp_path, monkeypatch, failure):
    import os
    from pathlib import Path
    from scripts.run_config_loader_tests import ConfigLoaderPolicy, FUNCTION, NODE, ROOT
    policy = ConfigLoaderPolicy(ROOT, tmp_path)
    folder = tmp_path / "profile" / "temp" / "tmp-owned"
    folder.mkdir(parents=True)
    path = folder / "ai_config.json"
    path.write_text("{}", encoding="utf-8")
    code = SimpleNamespace(co_name=FUNCTION, co_filename=str(ROOT / NODE.split("::")[0]))
    policy.expected_code = code
    policy.current_node = NODE
    policy.in_call = True
    caller = SimpleNamespace(f_code=code)
    with monkeypatch.context() as patch:
        patch.setattr(os, "environ", {})
        if failure == "node":
            policy.current_node = "tests/test_other.py::test_other"
        elif failure == "phase":
            policy.in_call = False
        elif failure == "thread":
            policy.owner_thread = -1
        elif failure == "reused":
            policy.used = True
        elif failure == "code_identity":
            caller = SimpleNamespace(f_code=SimpleNamespace(**vars(code)))
        elif failure == "code_name":
            code.co_name = "test_other"
        elif failure == "code_file":
            code.co_filename = str(ROOT / "tests" / "test_test_layers.py")
        elif failure == "missing_path":
            path = None
        elif failure == "relative_path":
            path = Path("ai_config.json")
        elif failure == "outside":
            path = tmp_path / "ai_config.json"
        elif failure == "layout":
            path = folder / "different.json"
        elif failure == "environment":
            patch.setattr(os, "environ", {"UNRELATED_SYNTHETIC": "present"})
        with pytest.raises(PermissionError, match="synthetic config loader denied"):
            policy.validate_request(path, caller)
    assert len(policy.violations) == 1
    assert policy.loader_receipts == []


@pytest.mark.parametrize("failure", ["other_file", "write", "descriptor"])
def test_synthetic_config_loader_active_read_has_no_io_fallback(tmp_path, failure):
    from scripts.run_config_loader_tests import ConfigLoaderPolicy, ROOT
    policy = ConfigLoaderPolicy(ROOT, tmp_path)
    policy.reading_fixture = True
    policy.fixture_path = tmp_path / "ai_config.json"
    args = (str(policy.fixture_path), "r", 0)
    if failure == "other_file":
        args = (str(tmp_path / "default.json"), "r", 0)
    elif failure == "write":
        args = (str(policy.fixture_path), "w", 0)
    else:
        args = (3, "r", 0)
    with pytest.raises(PermissionError, match="unapproved-loader-open"):
        policy.audit("open", args)
    assert policy.fixture_reads == 0
    assert policy.violations == ["config-loader:unapproved-loader-open"]


def test_synthetic_config_loader_keeps_original_external_operation_denial(tmp_path):
    from scripts.run_config_loader_tests import ConfigLoaderPolicy, ROOT
    policy = ConfigLoaderPolicy(ROOT, tmp_path)
    with pytest.raises(PermissionError, match="external operation"):
        policy.audit("subprocess.Popen", ("python", [], None, None))
    with pytest.raises(PermissionError, match="external operation"):
        policy.audit("socket.connect", (None, ("127.0.0.1", 1)))
    assert policy.violations == ["subprocess.Popen", "socket.connect"]


@pytest.mark.parametrize("event", ["os.mkdir", "os.remove", "os.rename", "os.link", "os.truncate", "os.utime"])
def test_synthetic_config_loader_active_read_rejects_owned_mutation(tmp_path, event):
    from scripts.run_config_loader_tests import ConfigLoaderPolicy, ROOT
    policy = ConfigLoaderPolicy(ROOT, tmp_path)
    policy.reading_fixture = True
    with pytest.raises(PermissionError, match="loader-filesystem-mutation"):
        policy.audit(event, (str(tmp_path / "owned"),))
    assert policy.violations == ["config-loader:loader-filesystem-mutation"]


@pytest.mark.skipif(os.name != "nt", reason="Windows read-sharing profile")
def test_synthetic_config_loader_holds_same_file_against_write_and_delete(tmp_path):
    import hashlib
    from scripts.run_config_loader_tests import HeldFixture
    path = tmp_path / "synthetic.json"
    data = b"bounded synthetic fixture"
    path.write_bytes(data)
    held = HeldFixture(path, len(data), hashlib.sha256(data).hexdigest())
    with held:
        assert path.read_bytes() == data
        with pytest.raises(PermissionError):
            path.write_bytes(b"replacement")
        with pytest.raises(PermissionError):
            path.unlink()
        assert held.receipt["write_delete_sharing_denied"] is True
        assert held.receipt["closed"] is False
    assert held.receipt["closed"] is True
    assert path.read_bytes() == data
    path.write_bytes(b"after close")
    assert path.read_bytes() == b"after close"


@pytest.mark.skipif(os.name != "nt", reason="Windows read-sharing profile")
@pytest.mark.parametrize("failure", ["size", "digest"])
def test_synthetic_config_loader_bad_fixture_closes_handle(tmp_path, failure):
    import hashlib
    from scripts.run_config_loader_tests import HeldFixture
    path = tmp_path / "synthetic.json"
    data = b"bounded synthetic fixture"
    path.write_bytes(data)
    size = len(data) + 1 if failure == "size" else len(data)
    sha = "0" * 64 if failure == "digest" else hashlib.sha256(data).hexdigest()
    held = HeldFixture(path, size, sha)
    with pytest.raises(PermissionError, match="fixture.*mismatch"):
        with held:
            pytest.fail("bad fixture must not enter loader")
    assert held.receipt["closed"] is True
    assert held.handle is None
    path.write_bytes(b"after rejected load")


def test_synthetic_config_loader_unconfirmed_close_cannot_pass(tmp_path):
    from scripts.run_config_loader_tests import FIXTURE_SHA256, HeldFixture, complete_load
    held = HeldFixture(tmp_path / "synthetic.json")
    held.handle = 1
    held.kernel = SimpleNamespace(CloseHandle=lambda handle: False)
    with pytest.raises(PermissionError, match="CloseHandle failed"):
        held.close()
    assert held.receipt["closed"] is False
    receipt = {"real_loader_called": True, "fixture": dict(held.receipt, sha256=FIXTURE_SHA256)}
    assert complete_load([receipt], 1) is False


@pytest.mark.parametrize("failure", ["missing", "wrong_node", "duplicate_phase"])
def test_synthetic_config_loader_phase_identity_is_required(failure):
    from scripts.run_config_loader_tests import NODE, complete_phases
    phases = [{"nodeid": NODE, "when": when, "outcome": "passed"}
              for when in ("setup", "call", "teardown")]
    assert complete_phases([NODE], phases) is True
    if failure == "missing":
        phases.pop()
    elif failure == "wrong_node":
        phases[1]["nodeid"] = "tests/test_other.py::test_other"
    else:
        phases[1]["when"] = "setup"
    assert complete_phases([NODE], phases) is False


@pytest.mark.parametrize("failure", ["mode", "flags", "caller", "loader"])
def test_synthetic_config_loader_read_pattern_requires_exact_call_chain(failure):
    from scripts.run_config_loader_tests import approved_read_event, fixture_read_pattern
    loader_code = object()
    for expected in fixture_read_pattern():
        chain = SimpleNamespace(f_code=loader_code, f_back=None)
        for code in reversed(expected[2]):
            chain = SimpleNamespace(f_code=code, f_back=chain)
        args = ("fixture", expected[0], expected[1])
        assert approved_read_event(args, chain, expected, (loader_code,)) is True
        if failure == "mode":
            args = ("fixture", "rb", expected[1])
        elif failure == "flags":
            args = ("fixture", expected[0], expected[1] | os.O_APPEND)
        elif failure == "caller":
            chain.f_code = object()
        else:
            loader_code = object()
        assert approved_read_event(args, chain, expected, (loader_code,)) is False


@pytest.mark.parametrize("expected,observed,valid", [(1, 1, True), (2, 2, True),
                                                   (2, 1, False), (2, 3, False)])
def test_synthetic_config_loader_read_audits_must_match_frozen_pattern(expected, observed, valid):
    from scripts.run_config_loader_tests import FIXTURE_SHA256, complete_load
    receipt = {"real_loader_called": True, "fixture": {"closed": True, "sha256": FIXTURE_SHA256}}
    assert complete_load([receipt], observed, expected) is valid
