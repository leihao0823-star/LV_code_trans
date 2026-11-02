"""Long-lived W0 measurement identity, statistics, guard and source recovery."""
from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from scripts import run_architecture_benchmark as benchmark


def test_process_api_still_supports_asyncio_style_subclassing():
    class AsyncioStyleProcess(subprocess.Popen):
        pass
    assert issubclass(AsyncioStyleProcess, subprocess.Popen)


def test_manifest_material_is_deterministic_and_hash_bound():
    manifest = benchmark.load_manifest(benchmark.DEFAULT_MANIFEST)
    for spec in manifest["samples"]:
        first = benchmark.canonical_bytes(benchmark.sample_material(spec))
        second = benchmark.canonical_bytes(benchmark.sample_material(spec))
        assert first == second
        assert benchmark.digest_bytes(first) == spec["input_sha256"]
    chain = benchmark.graph_material(manifest["samples"][0])
    assert chain["edges"]["n00000.vi"] == ["n00001.vi"]
    assert chain["edges"]["n01199.vi"] == []


def test_history_fixture_preserves_tool_pairs_and_fixed_coverage():
    rows = benchmark.history_material(100)
    assert len(rows) == 100
    for start in range(0, 100, 5):
        assert rows[start + 1]["tool_calls"][0]["id"] == rows[start + 2]["tool_call_id"]
        assert rows[start + 4]["kind"] == "tool_memory"


def test_summary_uses_nearest_rank_tail_and_retains_zero():
    result = benchmark.summarize(list(range(30)))
    assert result["p95"] == 28
    assert result["p50"] == 14.5
    assert result["n"] == 30
    assert benchmark.summarize([0, 0])["cv"] is None


@pytest.mark.parametrize("values", [[], [-1], [float("nan")], [float("inf")]])
def test_summary_rejects_invalid_measurements(values):
    with pytest.raises(ValueError):
        benchmark.summarize(values)


def test_comparison_never_turns_failure_zero_or_noise_into_speedup():
    assert benchmark.compare_metric([0, 0], [0, 0])["ratio"] is None
    assert benchmark.compare_metric([10, 10], [1, 1], valid=False)["ratio"] is None
    noisy = benchmark.compare_metric([1, 10], [1, 1])
    assert noisy["status"] == "needs_retest"
    assert noisy["regression_budget_passed"] is False
    assert noisy["optimization_threshold_observed"] is False
    stable = benchmark.compare_metric([10] * 30, [9] * 30)
    assert stable["optimization_threshold_observed"]
    assert "not established" in stable["significance"]
    assert not benchmark.compare_metric([10] * 30, [11] * 30)["regression_budget_passed"]


@pytest.mark.parametrize("before,after,valid", [
    ([1, 10], [1, 1], True), ([10, 10], [1, 8], True),
    ([0, 0], [0, 0], True), ([10, 10], [1, 1], False),
])
def test_comparison_reducer_cannot_accept_noise_zero_or_failed_semantics(before, after, valid):
    comparison = benchmark.compare_metric(before, after, valid=valid)
    for result in (comparison, benchmark.reduce_metric_comparisons([comparison])):
        assert result["regression_budget_passed"] is False
        assert result["optimization_threshold_observed"] is False


def test_comparison_reducer_requires_every_metric_and_rejects_stale_true_flags():
    stable = benchmark.compare_metric([10] * 30, [9] * 30)
    failed = benchmark.compare_metric([10] * 30, [11] * 30)
    assert benchmark.reduce_metric_comparisons([stable])["regression_budget_passed"] is True
    assert benchmark.reduce_metric_comparisons([stable])["optimization_threshold_observed"] is True
    for items in ([], [stable, failed], [stable, dict(stable, status="needs_retest")],
                  [dict(stable, status="unknown")]):
        result = benchmark.reduce_metric_comparisons(items)
        assert result["regression_budget_passed"] is False
        assert result["optimization_threshold_observed"] is False


@pytest.mark.parametrize("event,args", [
    ("socket.connect", ()), ("subprocess.Popen", ()),
    ("open", ("mock/mock_lock.py", "r", 0)),
    ("open", ("config/ai.json", "r", 0)),
    ("open", (".claude/settings.local.json", "r", 0)),
    ("open", ("lv_trans/__init__.py", "w", 0)),
    ("os.remove", ("lv_trans/__init__.py",)),
])
def test_offline_policy_rejects_external_or_sensitive_actions(event, args):
    policy = benchmark.OfflinePolicy(benchmark.ROOT, benchmark.ROOT / "output/fixture")
    with pytest.raises(PermissionError):
        policy.audit(event, args)
    assert len(policy.violations) == 1


def test_offline_policy_allows_source_reads_and_isolated_output_writes():
    policy = benchmark.OfflinePolicy(benchmark.ROOT, benchmark.ROOT / "output/fixture")
    policy.audit("open", (str(benchmark.ROOT / "lv_trans/__init__.py"), "r", 0))
    policy.audit("open", (str(benchmark.ROOT / "output/fixture/data.json"), "w", 0))
    assert policy.violations == []


def test_process_denial_diagnostics_redact_arguments_and_preserve_rejection():
    policy = benchmark.OfflinePolicy(benchmark.ROOT, benchmark.ROOT / "output/fixture")
    executable = r"C:\Windows\system32\cmd.exe"
    commands = ['"{}" /c "{}"'.format(executable, probe)
                for probe in ("ver", "command /c ver", "cmd /c ver")]
    for command, probe in zip(commands, ("ver", "command /c ver", "cmd /c ver")):
        assert benchmark.redacted_process_command(None, command)["command"] == '<cmd.exe> /c "' + probe + '"'
    secret = "private-test-value"
    commands.extend(['"{}" /c "ver & echo {}"'.format(executable, secret),
                     ["python", "--token", secret]])
    for command in commands:
        with pytest.raises(PermissionError, match="Offline guard denied external operation"):
            policy.audit("subprocess.Popen", (executable, command, secret, {"TOKEN": secret}))
    assert policy.violations == ["subprocess.Popen"] * len(commands)
    assert [row["process"]["command"] for row in policy.denial_sites[:3]] == [
        '<cmd.exe> /c "{}"'.format(probe) for probe in ("ver", "command /c ver", "cmd /c ver")]
    assert all(row["process"]["command"] == "<redacted>" for row in policy.denial_sites[3:])
    assert secret not in json.dumps(policy.denial_sites)
    assert all(set(frame) == {"file", "line", "function"}
               for row in policy.denial_sites for frame in row["stack"])
    assert all(any(frame["function"] == "test_process_denial_diagnostics_redact_arguments_and_preserve_rejection"
                   for frame in row["stack"]) for row in policy.denial_sites)
    for _ in range(35):
        with pytest.raises(PermissionError):
            policy.audit("subprocess.Popen", ())
    assert len(policy.denial_sites) == 32
    assert len(policy.violations) == 40


def test_test_io_requires_a_live_process_owned_listener(tmp_path):
    policy = benchmark.OfflinePolicy(benchmark.ROOT, tmp_path, allow_test_io=True)
    with socket.socket() as listener, socket.socket() as client:
        listener.bind(("127.0.0.1", 0))
        address = listener.getsockname()
        with pytest.raises(PermissionError):
            policy.audit("socket.connect", (client, address))
        policy.audit("socket.bind", (listener, address))
        with pytest.raises(PermissionError):
            policy.audit("socket.connect", (client, address))
        listener.listen()
        policy.audit("socket.connect", (client, address))
        policy.audit("socket.connect_ex", (client, address))
        with socket.socket(type=socket.SOCK_DGRAM) as datagram:
            for invalid in (None, datagram):
                with pytest.raises(PermissionError):
                    policy.audit("socket.connect", (invalid, address))
        strict = benchmark.OfflinePolicy(benchmark.ROOT, tmp_path)
        with pytest.raises(PermissionError):
            strict.audit("socket.connect", (client, address))
    with pytest.raises(PermissionError):
        policy.audit("socket.connect", (client, address))
    assert policy.test_connections == 2


@pytest.mark.parametrize("event,address", [
    ("socket.connect", ("203.0.113.1", 443)),
    ("socket.connect_ex", ("127.0.0.1", 1)),
    ("socket.connect", ("localhost", 1)),
    ("socket.connect", ("::ffff:127.0.0.1", 1, 0, 0)),
    ("socket.getaddrinfo", ("example.invalid", 443, 0, 0, 0)),
    ("socket.getnameinfo", (("203.0.113.1", 443), 0)),
    ("socket.bind", ("0.0.0.0", 0)),
])
def test_test_io_never_allows_external_or_unowned_endpoints(tmp_path, event, address):
    policy = benchmark.OfflinePolicy(benchmark.ROOT, tmp_path, allow_test_io=True)
    with socket.socket() as sock:
        args = address if event in ("socket.getaddrinfo", "socket.getnameinfo") else (sock, address)
        with pytest.raises(PermissionError):
            policy.audit(event, args)
    assert policy.violations == [event]


def _resource_child(tmp_path):
    archive = tmp_path / "agent-resource-fixture.zip"
    root = benchmark.ROOT / "lv_trans/agent"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("lv_trans/__init__.py", b"")
        for name in ("__init__.py", "skills.py", "tool_definitions.py", "contracts.py", "resources/__init__.py"):
            bundle.write(root / name, "lv_trans/agent/" + name)
        for path in (root / "resources").glob("*.txt"):
            bundle.write(path, "lv_trans/agent/resources/" + path.name)
    return [sys.executable, "-B", "-I", "-c", benchmark.RESOURCE_CHILD_SOURCE, str(archive)]


def test_resource_child_requires_exact_source_and_options(tmp_path):
    command = _resource_child(tmp_path)
    policy = benchmark.OfflinePolicy(benchmark.ROOT, tmp_path, allow_test_io=True)
    options = {"cwd": str(tmp_path), "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    assert policy._fixture_child(command, options)[2] == "resource"
    assert benchmark.OfflinePolicy(benchmark.ROOT, tmp_path)._fixture_child(command, options) is None
    for extra in ({"shell": True}, {"executable": sys.executable}, {"env": {}},
                  {"preexec_fn": object()}, {"cwd": str(benchmark.ROOT)}):
        assert policy._fixture_child(command, dict(options, **extra)) is None
    for changed in (["other"] + command[1:], command + ["extra"],
                    command[:4] + [command[4] + "; pass", command[5]],
                    command[:5] + [str(benchmark.ROOT / "outside.zip")]):
        assert policy._fixture_child(changed, options) is None
    with zipfile.ZipFile(command[-1], "a") as bundle:
        bundle.writestr("unexpected.py", "raise AssertionError('must not run')")
    assert policy._fixture_child(command, options) is None


def test_test_io_cannot_be_enabled_for_benchmarks(tmp_path):
    with pytest.raises(SystemExit) as error:
        benchmark.main(["--mode", "benchmark", "--test-io", "--out", str(tmp_path / "unused")])
    assert error.value.code == 2
    assert not (tmp_path / "unused").exists()


def test_source_snapshot_roundtrip_and_tamper_fail_closed(tmp_path, monkeypatch):
    root = tmp_path / "source"
    (root / "lv_trans").mkdir(parents=True)
    (root / "lv_trans/example.py").write_bytes(b"value = 6.28319\r\n")
    (root / "mock").mkdir()
    (root / "mock/secret.py").write_text("not archived", encoding="utf-8")
    monkeypatch.setattr(benchmark, "ROOT", root)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    record = benchmark.create_snapshot(snapshot)
    assert [entry["path"] for entry in record["files"]] == ["lv_trans/example.py"]
    output = tmp_path / "restore"
    output.mkdir()
    restored = benchmark.verify_snapshot(snapshot / "source-baseline.zip",
                                         snapshot / "source-baseline-manifest.json", output)
    assert restored["files"] == 1
    assert (output / "restored-source/lv_trans/example.py").read_bytes() == b"value = 6.28319\r\n"
    (snapshot / "source-baseline.zip").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="archive hash"):
        benchmark.verify_snapshot(snapshot / "source-baseline.zip",
                                  snapshot / "source-baseline-manifest.json", output)


def test_source_snapshot_rejects_zip_path_escape(tmp_path):
    archive = tmp_path / "source.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("../escape.py", b"no")
    manifest = tmp_path / "manifest.json"
    benchmark.write_json(manifest, {"archive_sha256": benchmark.digest_bytes(archive.read_bytes()),
        "source_identity_sha256": "fixture", "files": [{"path": "../escape.py", "bytes": 2,
        "sha256": benchmark.digest_bytes(b"no")}]})
    with pytest.raises(ValueError, match="Unsafe archive"):
        benchmark.verify_snapshot(archive, manifest, tmp_path)


def test_known_failure_is_retained_and_never_ratio_eligible(tmp_path, monkeypatch):
    from lv_trans.graph import dependency

    def fail_graph(*args, **kwargs):
        raise RecursionError("injected historical failure")

    monkeypatch.setattr(dependency, "find_scc_groups", fail_graph)
    spec = {"id": "deep", "kind": "graph", "shape": "chain", "nodes": 1200,
            "known_errors": ["RecursionError"], "input_sha256": "fixture"}
    result = benchmark.measure(spec, argparse.Namespace(concurrency=1, samples=2, warmup=0, phase="before", cache="warm"), tmp_path)
    assert result["status"] == "known_defect"
    assert not result["performance_ratio_eligible"]
    assert len(result["rounds"]) == 2
    assert all(item["workers"][0]["error"] == "RecursionError" for item in result["rounds"])


def test_concurrent_history_preserves_rows_with_one_shared_database(tmp_path):
    spec = {"id": "history", "kind": "history", "messages": 100, "batch": 1, "input_sha256": "fixture"}
    result = benchmark.measure(spec, argparse.Namespace(concurrency=3, samples=2, warmup=0,
                                                       phase="before", cache="warm"), tmp_path)
    assert result["status"] == "measured"
    assert len(list(tmp_path.rglob("fixture.db"))) == 1
    for round_data in result["rounds"]:
        assert len(round_data["workers"]) == 3
        assert all(worker["result"]["rows"] == 100 for worker in round_data["workers"])
        assert all(worker["result"]["pages"] == 1 for worker in round_data["workers"])
        assert all(worker["result"]["boundary_reads"] == 1 for worker in round_data["workers"])
        assert all(worker["result"]["snapshot_reads"] == 0 for worker in round_data["workers"])
        assert all(worker["result"]["history_reads"] == 2 for worker in round_data["workers"])


def _native_history_plan(tmp_path, monkeypatch, *, samples=30):
    from scripts import run_native_history_benchmark as native

    root = tmp_path / "native-source"
    script = root / "scripts/run_native_history_benchmark.py"
    script.parent.mkdir(parents=True)
    script.write_text("# bound fixture driver", encoding="utf-8")
    monkeypatch.setattr(native, "ROOT", root)
    monkeypatch.setattr(native, "SCRIPT", script)
    monkeypatch.setattr(native, "_machine", lambda: {"synthetic": True})
    monkeypatch.setattr(native, "_source_pins", lambda: {
        script.relative_to(root).as_posix(): native._digest(script)})
    path, digest = native.make_plan(root / "output/frozen", Path(sys.executable),
                                    Path(sys.executable), "before", samples=samples)
    return native, path, digest, script


def test_native_history_plan_preserves_scope_and_command_identity(tmp_path, monkeypatch):
    native, path, digest, _ = _native_history_plan(tmp_path, monkeypatch)
    plan = json.loads(path.read_bytes())
    assert len(plan["jobs"]) == 88
    assert sum(job["scenario"]["mode"] == "complete" for job in plan["jobs"]) == 72
    assert {job["scenario"]["messages"] for job in plan["jobs"]} == {100, 1000, 10000}
    assert {job["interpreter"]["bits"] for job in plan["jobs"]} == {32, 64}
    assert all(job["warmup"] == 5 and job["samples"] == 30 for job in plan["jobs"])
    first, second = plan["jobs"][:2]
    command1 = native.worker_argv(path, digest, first)
    command2 = native.worker_argv(path, digest, second)
    assert command1[-1] == first["id"]
    assert command2[-1] == second["id"]
    command1[-1] = "changed"
    assert command2[-1] == second["id"]
    assert all("argv" not in job for job in plan["jobs"])
    assert "worker_source" not in plan and "outer_source" not in plan
    loaded, job, actual = native.read_job(path, digest, first["id"])
    assert actual == path and job["pins"] == loaded["source_pins"]


def test_native_history_plan_refuses_stale_source_before_output(tmp_path, monkeypatch):
    native, path, digest, script = _native_history_plan(tmp_path, monkeypatch)
    plan = json.loads(path.read_bytes())
    script.write_text("# changed source", encoding="utf-8")
    with pytest.raises(ValueError, match="Source SHA256 mismatch"):
        native.read_job(path, digest, plan["jobs"][0]["id"])
    assert not Path(plan["jobs"][0]["output"]).exists()


@pytest.mark.parametrize("change", [
    "executable_source", "command", "duplicate", "output", "samples", "threshold",
])
def test_native_history_plan_rejects_changed_contract(tmp_path, monkeypatch, change):
    native, path, _, _ = _native_history_plan(tmp_path, monkeypatch)
    plan = json.loads(path.read_bytes())
    first = plan["jobs"][0]
    if change == "executable_source":
        plan["worker_source"] = "raise AssertionError"
    elif change == "command":
        first["argv"] = ["untrusted-command"]
    elif change == "duplicate":
        plan["jobs"][1]["id"] = first["id"]
    elif change == "output":
        first["output"] = str(path.parent.parent / "escape")
    elif change == "samples":
        first["samples"] = 1
    else:
        plan["rules"]["noise_cv_limit"] = .10
    path.write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(ValueError):
        native.read_job(path, native._digest(path), first["id"])
    assert not (path.parent.parent / "escape").exists()


def test_native_history_plan_hash_is_checked_before_contract(tmp_path, monkeypatch):
    native, path, _, _ = _native_history_plan(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Plan SHA256 mismatch"):
        native.read_job(path, "0" * 64, "not-a-job")


def test_native_history_tail50_keeps_scope_and_thresholds(tmp_path, monkeypatch):
    native, path, digest, _ = _native_history_plan(tmp_path, monkeypatch, samples=50)
    plan = json.loads(path.read_bytes())
    assert len(plan["jobs"]) == 88
    assert all(job["samples"] == 50 and job["warmup"] == 5 for job in plan["jobs"])
    assert plan["rules"]["noise_cv_limit"] == .05
    assert plan["rules"]["python_allocator_tracing"] is False
    assert plan["rules"]["target_improvement_min"] == .10
    assert plan["rules"]["non_target_regression_max"] == .05
    # Cancellation names must pass the same identity gate as ordinary groups.
    job = next(job for job in plan["jobs"] if job["scenario"]["mode"] == "cancel_queued")
    _, actual, _ = native.read_job(path, digest, job["id"])
    assert actual["samples"] == 50


def _native_owned_fixture_argv(mode):
    """Fixed inert observer/worker pairs; no history, application or service work."""
    child = "import time; time.sleep({})".format(.02 if mode == "normal" else 30)
    if mode == "nested":
        source = ("import sys,os,json\nsys.path.insert(0," + repr(str(benchmark.ROOT)) + ")\n"
                  "from scripts.run_native_history_benchmark import _OwnedProcessTree\n"
                  "inner={}\nwith _OwnedProcessTree([sys.executable,'-I','-B','-c',"
                  + repr(child) + "],cwd=os.getcwd(),record=inner):\n"
                  " print(json.dumps(inner),flush=True)\n os._exit(23)\n")
        return [sys.executable, "-I", "-B", "-c", source]
    source = (
        "import subprocess,sys,time; "
        "child=subprocess.Popen([sys.executable,'-I','-B','-c'," + repr(child) + "],"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,"
        "creationflags=0x8); "
        "print('READY',flush=True); "
        + ("assert child.wait(timeout=5)==0" if mode == "normal" else
           "sys.exit(0)" if mode == "orphan" else "time.sleep(30)"))
    return [sys.executable, "-I", "-B", "-c", source]


@pytest.fixture
def native_owned_profile(request):
    from scripts import run_native_history_benchmark as native

    if sys.platform != "win32":
        pytest.skip("Owned Windows Job fixtures require Windows")
    profile = getattr(request.config, "_native_owned_fixture", None)
    if profile is None:
        pytest.skip("Requires the explicit fixed-child native ownership test profile")
    assert profile == {"driver_sha256": native._digest(native.SCRIPT),
                       "tests_sha256": native._digest(Path(__file__).resolve())}


@pytest.mark.integration
@pytest.mark.parametrize("mode", ["normal", "timeout", "interrupt", "construct", "drain_failure"])
def test_native_owned_tree_preserves_primary_and_reaps_descendants(
        tmp_path, monkeypatch, native_owned_profile, request, mode):
    import _winapi
    from scripts import run_native_history_benchmark as native

    ownership = {}
    request.node.user_properties.append(("owned_job", ownership))
    argv = _native_owned_fixture_argv(mode)
    original_create, original_close = _winapi.CreateProcess, _winapi.CloseHandle
    original_error = None
    if mode == "construct":
        original_error = RuntimeError("fixed Popen construction barrier")
        close_pipes = subprocess.Popen._close_pipe_fds

        def fail_after_pipe_close(process, *args):
            close_pipes(process, *args)
            raise original_error

        monkeypatch.setattr(subprocess.Popen, "_close_pipe_fds", fail_after_pipe_close)
    receipt = tmp_path / "ownership.json"
    tree = native._OwnedProcessTree(argv, cwd=tmp_path, record=ownership, receipt=receipt)
    caught = None
    try:
        with tree as process:
            assert process.stdout.readline().rstrip(b"\r\n") == b"READY"
            if mode == "normal":
                process.communicate(timeout=10)
            elif mode == "timeout":
                try:
                    process.communicate(timeout=.05)
                except subprocess.TimeoutExpired as error:
                    original_error = error
                    raise
            else:
                original_error = KeyboardInterrupt("fixed owned interrupt")
                if mode == "drain_failure":
                    def fail_drain(*args, **kwargs):
                        raise OSError("fixed drain failure")
                    monkeypatch.setattr(process, "communicate", fail_drain)
                raise original_error
    except BaseException as error:
        caught = error
    assert caught is original_error
    assert _winapi.CreateProcess is original_create
    assert _winapi.CloseHandle is original_close
    assert ownership["limit_flags"] == 0x2000
    assert ownership["assigned_before_resume"] and ownership["resumed"]
    assert ownership["after_cleanup"]["active_processes"] == 0
    total = ownership["after_cleanup"]["total_processes"]
    assert total in (1, 2) if mode == "construct" else total == 2
    assert ownership["direct_process_reaped"]
    assert ownership["process_handle_closed"] and ownership["thread_handle_closed"]
    assert ownership["job_handle_closed"] and ownership["pipes_closed"]
    assert bool(ownership["cleanup_errors"]) == (mode == "drain_failure")
    assert ownership["actual_exit"] == (0 if mode == "normal" else 74)
    assert json.loads(receipt.read_text(encoding="utf-8")) == ownership


@pytest.mark.integration
def test_native_owned_tree_rejects_normal_exit_with_live_descendant(
        tmp_path, native_owned_profile, request):
    from scripts import run_native_history_benchmark as native

    ownership = {}
    request.node.user_properties.append(("owned_job", ownership))
    with pytest.raises(RuntimeError, match="not a clean normal exit"):
        with native._OwnedProcessTree(_native_owned_fixture_argv("orphan"),
                                      cwd=tmp_path, record=ownership) as process:
            process.communicate(timeout=10)
    assert ownership["actual_exit"] == 0
    assert ownership["termination_requested"]
    assert ownership["after_cleanup"]["total_processes"] == 2
    assert ownership["after_cleanup"]["active_processes"] == 0
    assert ownership["direct_process_reaped"] and ownership["job_handle_closed"]


@pytest.mark.integration
@pytest.mark.parametrize("barrier", ["assign", "resume"])
def test_native_owned_tree_refuses_launch_before_bound_resume(
        tmp_path, monkeypatch, native_owned_profile, request, barrier):
    import ctypes
    from scripts import run_native_history_benchmark as native

    ownership = {}
    request.node.user_properties.append(("owned_job", ownership))
    tree = native._OwnedProcessTree(_native_owned_fixture_argv("interrupt"),
                                    cwd=tmp_path, record=ownership)
    open_job = tree._open_job

    def inject():
        open_job()
        def refused(*args):
            ctypes.set_last_error(5)
            return 0 if barrier == "assign" else 0xFFFFFFFF
        setattr(tree.kernel, "AssignProcessToJobObject" if barrier == "assign"
                else "ResumeThread", refused)

    monkeypatch.setattr(tree, "_open_job", inject)
    with pytest.raises((OSError, RuntimeError)):
        with tree:
            pytest.fail("Unbound suspended process must not execute fixture code")
    assert not ownership.get("resumed")
    assert ownership["assigned_before_resume"] == (barrier == "resume")
    assert ownership["after_cleanup"]["active_processes"] == 0
    assert ownership["direct_process_reaped"]
    assert ownership["process_handle_closed"] and ownership["thread_handle_closed"]
    assert ownership["job_handle_closed"] and not ownership["cleanup_errors"]


@pytest.mark.integration
def test_native_owned_nested_job_closes_worker_on_observer_hard_exit(
        tmp_path, native_owned_profile, request):
    from scripts import run_native_history_benchmark as native

    ownership = {}
    request.node.user_properties.append(("owned_job", ownership))
    with native._OwnedProcessTree(_native_owned_fixture_argv("nested"),
                                  cwd=tmp_path, record=ownership) as process:
        stdout, stderr = process.communicate(timeout=10)
    assert not stderr
    inner = json.loads(stdout)
    request.node.user_properties.append(("inner_job_before_hard_exit", inner))
    assert inner["limit_flags"] == 0x2000
    assert inner["assigned_before_resume"] and inner["resumed"]
    assert ownership["actual_exit"] == 23
    assert ownership["after_cleanup"]["total_processes"] == 2
    assert ownership["after_cleanup"]["active_processes"] == 0
    assert ownership["direct_process_reaped"] and ownership["job_handle_closed"]
    assert ownership["process_handle_closed"] and ownership["thread_handle_closed"]
    assert not ownership["cleanup_errors"]


@pytest.mark.integration
@pytest.mark.parametrize("fault", ["assign_and_query", "job_close"])
def test_native_owned_cleanup_failures_do_not_replace_primary(
        tmp_path, monkeypatch, native_owned_profile, request, fault):
    from scripts import run_native_history_benchmark as native

    ownership = {}
    request.node.user_properties.append(("owned_job", ownership))
    tree = native._OwnedProcessTree(_native_owned_fixture_argv("interrupt"),
                                    cwd=tmp_path, record=ownership)
    primary = OSError("fixed assign failure") if fault == "assign_and_query" else KeyboardInterrupt("fixed interrupt")
    open_job = tree._open_job
    actual_close = None
    close_attempts = []

    def inject():
        nonlocal actual_close
        open_job()
        actual_close = tree.kernel.CloseHandle
        if fault == "assign_and_query":
            def refuse(*args):
                raise primary
            monkeypatch.setattr(tree.kernel, "AssignProcessToJobObject", refuse)
            account = tree._account
            def first_query_fails():
                monkeypatch.setattr(tree, "_account", account)
                raise RuntimeError("fixed first accounting failure")
            monkeypatch.setattr(tree, "_account", first_query_fails)
        else:
            def fail_close(handle):
                close_attempts.append(int(handle))
                raise RuntimeError("fixed close failure before native API")
            monkeypatch.setattr(tree.kernel, "CloseHandle", fail_close)

    monkeypatch.setattr(tree, "_open_job", inject)
    caught = None
    try:
        with tree as process:
            assert process.stdout.readline().rstrip(b"\r\n") == b"READY"
            raise primary
    except BaseException as error:
        caught = error
    assert caught is primary
    assert ownership["cleanup_errors"]
    assert ownership["after_cleanup"]["active_processes"] == 0
    assert ownership["direct_process_reaped"] and ownership["process_handle_closed"]
    assert ownership["thread_handle_closed"]
    assert tree.__exit__(None, None, None) is False
    if fault == "job_close":
        assert len(close_attempts) == 1 and ownership["job_close_unknown"]
        assert not ownership["job_handle_closed"]
        # The fixture knows its injected function never called the API; the helper does not retry.
        assert actual_close(tree.handle)
        tree.handle = None
        request.node.user_properties.append(("fixture_released_known_unclosed_job", True))
    else:
        assert not ownership["assigned_before_resume"] and ownership["actual_exit"] == 74
        assert ownership["job_handle_closed"]
