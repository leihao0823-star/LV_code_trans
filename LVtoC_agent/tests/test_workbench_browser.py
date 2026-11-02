"""Oracles and fail-closed boundaries for the maintained offline browser fixture."""
import ast
import importlib.util
import json
import os
import subprocess
from pathlib import Path
import struct
import sys
import time
import zlib
import zipfile

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/run_workbench_browser.py"
SPEC = importlib.util.spec_from_file_location("workbench_browser", str(SCRIPT))
browser = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(browser)


@pytest.mark.parametrize("scope", ["chat", "agent", "conversion"])
def test_fixture_settings_exposes_capabilities_used_by_real_session_route(scope):
    source = (browser.FIXTURE / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    settings = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Settings")
    namespace = {}
    exec(compile(ast.Module(body=[settings], type_ignores=[]), "fixture-settings", "exec"), namespace)
    value = namespace["Settings"](scope)
    assert value.capabilities == {"secret_write": False}
    exported = value.to_dto()
    exported["capabilities"]["secret_write"] = True
    assert value.capabilities["secret_write"] is False


def test_failed_reopen_preserves_cached_creation_exit_and_invalidates_identity(monkeypatch):
    class Handle:
        closed = False

        def times(self):
            return 100, 200

        def close(self):
            self.closed = True

    handle = Handle()
    handles = {42: handle}

    def unavailable(pid):
        raise OSError("already exited")

    monkeypatch.setattr(browser, "WindowsProcessHandle", unavailable)
    created, exited, observation, faults = browser.sample_process_identity(handles, 42)
    assert (created, exited) == (100, 200)
    assert handles[42] is handle and not handle.closed
    assert observation["cached_times"] == [100, 200]
    assert observation["stage"] == "open_replacement" and observation["error"]
    assert faults == ["identity_unreadable:42"]


def test_pid_replacement_is_queried_before_old_identity_handle_is_closed(monkeypatch):
    events = []

    class Handle:
        def __init__(self, created, exited):
            self.created, self.exited = created, exited

        def times(self):
            events.append(("times", self.created))
            return self.created, self.exited

        def close(self):
            events.append(("close", self.created))

    previous, replacement = Handle(100, 200), Handle(300, 0)
    handles = {42: previous}
    monkeypatch.setattr(browser, "WindowsProcessHandle", lambda pid: replacement)
    created, exited, observation, faults = browser.sample_process_identity(handles, 42)
    assert (created, exited) == (300, 0) and handles[42] is replacement and not faults
    assert observation["cached_times"] == [100, 200] and observation["queried_times"] == [300, 0]
    assert events == [("times", 100), ("times", 300), ("close", 100)]


@pytest.mark.parametrize("size,expected", [
    (10000, "4a2e4420330f76c6143baf9fd702d78ab8425a325a334039c8ef6f5c5d2c1a21"),
    (100000, "7d30fb8d57cdc1a5a7dbeca874e85aa7e37591592e45d6162eb5205a982c339d"),
    (1000000, "eb0c37a406f0d5797cb9e9e0af3a09fc937e7600d8e0166c24df8ea940921f9c"),
])
def test_frozen_samples_are_full_ascii_source(size, expected):
    data = browser.sample_code(size)
    assert len(data) == size
    assert browser.digest(data) == expected
    assert b"\r" not in data
    compile(data.decode("ascii"), "synthetic.py", "exec")


@pytest.mark.parametrize("size", [0, -1, 9999, 1048576, True, "10000"])
def test_undeclared_size_cannot_enter_protocol(size):
    with pytest.raises(ValueError):
        browser.sample_code(size)


def test_manifest_tampering_fails_before_launch(tmp_path):
    value = browser.load_manifest(browser.FIXTURE / "manifest.json")
    value["samples"][2]["sha256"] = "0" * 64
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(ValueError, match="generator/hash"):
        browser.load_manifest(p)


@pytest.mark.parametrize("count", [1, 5, 10, 50])
def test_abba_balances_each_phase_without_sorting_results(count):
    values = browser.phase_order(count)
    assert values.count("H0S1") == values.count("H1S1") == count
    assert values[:min(4, len(values))] == ["H0S1", "H1S1", "H1S1", "H0S1"][:min(4, len(values))]


def test_statistics_preserve_raw_and_nearest_rank_tail():
    raw = list(range(50, 0, -1))
    result = browser.summarize(raw)
    assert result["raw"] == raw and result["p50"] == 25.5 and result["p95"] == 48


@pytest.mark.parametrize("values", [[], [float("nan")], [float("inf")], [-1]])
def test_invalid_values_cannot_be_silent_missing_samples(values):
    with pytest.raises(ValueError):
        browser.summarize(values)


def test_noisy_improvement_is_not_a_pass():
    assert browser.compare([1, 100] * 25, [1, 2] * 25)["status"] == "noise_blocked"
    assert browser.compare([100] * 50, [106] * 50)["status"] == "regression"
    assert browser.compare([100] * 50, [105] * 50)["status"] == "passed"
    assert browser.compare([0] * 50, [100] * 50)["status"] == "invalid_zero_baseline"
    assert browser.compare([100] * 50, [0] * 50)["status"] == "invalid_zero_after"


def test_pid_reuse_and_unrelated_processes_are_not_owned():
    processes = {10: dict(parent=1, created=100), 11: dict(parent=10, created=101),
                 12: dict(parent=11, created=102), 13: dict(parent=10, created=99),
                 14: dict(parent=1, created=110)}
    assert set(browser.owned_tree(processes, 10, 100)) == {10, 11, 12}
    assert browser.owned_tree(processes, 10, 99) == {}
    processes[15] = dict(parent=12, created=101)
    assert 15 not in browser.owned_tree(processes, 10, 100)
    processes[16] = dict(parent=12, created=0)
    with pytest.raises(ValueError, match="unidentified"):
        browser.owned_tree(processes, 10, 100)


def memory_state(rows):
    return dict(ticks=rows, identities={}, window_start=dict(epoch_ms=0), window_stop=dict(epoch_ms=100))


def test_memory_peak_is_sum_at_one_tick_not_sum_of_process_maxima(tmp_path):
    rows = [dict(start_ns=0, end_ns=0, end_wall_ns=0, missing=[], tree_missing=False, total=100),
            dict(start_ns=100000000, end_ns=100000000, end_wall_ns=100000000, missing=[], tree_missing=False, total=110)]
    browser.BrowserMemorySampler.finish(tmp_path, memory_state(rows))
    value = json.loads((tmp_path / "memory.json").read_text())
    assert value["status"] == "sampled" and value["sampled_peak"] == 110


@pytest.mark.parametrize("gap,missing", [(251000000, []), (100000000, [123])])
def test_sampling_gap_or_missing_process_invalidates_memory(tmp_path, gap, missing):
    rows = [dict(start_ns=0, end_ns=0, end_wall_ns=0, missing=[], tree_missing=False, total=100),
            dict(start_ns=gap, end_ns=gap, end_wall_ns=gap, missing=missing, tree_missing=False, total=110)]
    browser.BrowserMemorySampler.finish(tmp_path, memory_state(rows))
    assert json.loads((tmp_path / "memory.json").read_text())["status"] == "invalid"


def test_one_tick_or_uncovered_window_is_invalid(tmp_path):
    rows = [dict(start_ns=0, end_ns=0, end_wall_ns=0, missing=[], tree_missing=False, total=100)]
    browser.BrowserMemorySampler.finish(tmp_path, memory_state(rows))
    assert json.loads((tmp_path / "memory.json").read_text())["status"] == "invalid"


def test_slow_cumulative_wall_drift_is_not_hidden_by_small_adjacent_deltas(tmp_path):
    rows = [dict(start_ns=i * 100000000, end_ns=i * 100000000, end_wall_ns=i * 120000000,
                 missing=[], tree_missing=False, total=100) for i in range(4)]
    state = memory_state(rows)
    state["window_stop"] = dict(epoch_ms=300)
    browser.BrowserMemorySampler.finish(tmp_path, state)
    result = json.loads((tmp_path / "memory.json").read_text())
    assert result["status"] == "invalid" and result["maximum_wall_clock_drift_ms"] == 60


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native measurement profile")
def test_precise_windows_epoch_matches_unix_epoch():
    before = time.time_ns()
    actual = browser.windows_time_ns()
    after = time.time_ns()
    assert before - 50000000 <= actual <= after + 50000000


def test_complete_schedule_counts_and_retest_projection():
    assert browser.build_schedule("diagnostic") == [dict(phase="H0S1", size=10000, concurrency=1, history=100)]
    with pytest.raises(ValueError):
        browser.build_schedule("diagnostic", True)
    with pytest.raises(ValueError):
        browser.build_schedule("diagnostic", cell=0)
    assert len(browser.build_schedule("smoke")) == 18
    readiness = browser.build_schedule("readiness")
    assert len(readiness) == 30
    for phase in ("H0S1", "H1S1"):
        assert sum(x["phase"] == phase and x["sample_kind"] == "formal" for x in readiness) == 10
    assert len(browser.build_schedule("readiness", True)) == 110
    matrix = browser.build_schedule("measure")
    assert len(matrix) == 1430 and {x["cell"] for x in matrix} == set(range(13))
    assert all(x["history"] == 1000 for x in matrix if x["cell"] == 12)
    retest = browser.build_schedule("measure", True, 12)
    assert len(retest) == 110 and {x["cell"] for x in retest} == {12}
    with pytest.raises(ValueError):
        browser.build_schedule("measure", True)


def test_analysis_without_bound_complete_run_cannot_pass(tmp_path):
    result = browser.analyze_run(tmp_path)
    assert result["status"] == "invalid" and result["performance_accepted"] is False


def png(raw, width=2, height=1):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


@pytest.mark.parametrize("mode,encoded", [(0, bytes([10, 20, 30, 15, 25, 35])),
                                        (1, bytes([10, 20, 30, 5, 5, 5])),
                                        (2, bytes([10, 20, 30, 15, 25, 35])),
                                        (3, bytes([10, 20, 30, 10, 15, 20])),
                                        (4, bytes([10, 20, 30, 5, 5, 5]))])
def test_compositor_png_filters_have_pixel_oracle(mode, encoded):
    value = browser.png_pixels(png(bytes([mode]) + encoded))
    assert value["rows"] == [bytes([10, 20, 30, 15, 25, 35])]


def test_corrupt_crc_and_inflated_pixel_count_fail_closed():
    data = bytearray(png(b"\0" + b"\0" * 6))
    data[40] ^= 1
    with pytest.raises(ValueError, match="chunk"):
        browser.png_pixels(bytes(data))
    with pytest.raises(ValueError):
        browser.png_pixels(png(b"\0" * 10000))


def test_paint_requires_request_bound_actual_colored_pixels(tmp_path):
    def write(name, value):
        (tmp_path / name).write_text(json.dumps(value), encoding="utf-8")
    color = bytes([215, 58, 73])
    (tmp_path / "red.png").write_bytes(png((b"\0" + color * 2) * 2, height=2))
    (tmp_path / "black.png").write_bytes(png((b"\0" + b"\0" * 6) * 2, height=2))
    pattern = b"\0" + color * 2 + b"\0" + color + b"\0\0\0"
    (tmp_path / "preview.png").write_bytes(png(pattern, height=2))
    value = dict(success=True, inputObservation=dict(navigationOrigin=1000000, now=100),
                 requests=[dict(type="Document", path="/", timestamp=500, wallTime=1000),
                           dict(type="Fetch", path="/api/v1/artifacts/target-preview/preview", timestamp=500.2, wallTime=1000.2)],
                 completed=[dict(path="/", timestamp=500.05, encodedDataLength=1000),
                            dict(path="/api/v1/conversations", timestamp=500.06, encodedDataLength=999999)],
                 clock=dict(metrics=[dict(name="NavigationStart", value=500)]),
                 highlightObservation=dict(color="rgb(215, 58, 73)", visible=True, token="def", rect=dict(x=0, y=0, width=2, height=2)),
                 spec=dict(width=2, height=2), frames=[dict(file="red.png", metadata=dict(timestamp=1000.1)),
                                                     dict(file="black.png", metadata=dict(timestamp=1000.21)),
                                                     dict(file="red.png", metadata=dict(timestamp=1000.25)),
                                                     dict(file="preview.png", metadata=dict(timestamp=1000.35))],
                 highlightWindowEndEpochMs=1000400,
                 releaseStartedMonotonicNs="1000000", backgroundVisibleMonotonicNs="3000000")
    write("memory.json", dict(status="sampled", sampled_peak=123, observation_version=browser.MEMORY_OBSERVATION_VERSION))
    value["memory"] = dict(raw_sha256=browser.digest((tmp_path / "memory.json").read_bytes()))
    value["edgeExit"] = value["serverExit"] = dict(code=0, signal=None)
    write("result.json", value)
    result = browser.observe_round(tmp_path)
    assert result["highlight_observed_ms"] == pytest.approx(150)
    assert result["first_screen_static_bytes"] == 1000
    assert result["background_takeover_ms"] == 2
    assert not (tmp_path / "paint-observation.json").exists()
    assert browser.observe_round(tmp_path) == result
    value["highlightWindowEndEpochMs"] = 1000300
    write("result.json", value)
    with pytest.raises(ValueError, match="no compositor"):
        browser.observe_round(tmp_path)
    value["highlightWindowEndEpochMs"] = 1000400
    value["clock"]["metrics"][0]["value"] = 499
    write("result.json", value)
    with pytest.raises(ValueError, match="clock disagreement"):
        browser.observe_round(tmp_path)


def build_source_pair(tmp_path, changed):
    names = ["web/scripts/browser-build.mjs", "web/src/CodeBlock.tsx",
             "tests/fixtures/workbench_browser/manifest.json",
             "tests/fixtures/workbench_browser/reference-CodeBlock.tsx",
             "web/scripts/browser-driver.mjs", "scripts/run_workbench_browser.py"]
    old = dict(protocol=browser.PROTOCOL, files=[])
    current = dict(protocol=browser.PROTOCOL, files=[])
    archive = tmp_path / "build.zip"
    with zipfile.ZipFile(str(archive), "w") as stream:
        for name in names:
            before = ("original:" + name).encode("utf8")
            after = before + b" changed" if name == changed else before
            old["files"].append(dict(path=name, size=len(before), sha256=browser.digest(before)))
            current["files"].append(dict(path=name, size=len(after), sha256=browser.digest(after)))
            stream.writestr(name, before)
    return json.dumps(old).encode(), archive, json.dumps(current).encode()


def test_build_reuse_separately_binds_changed_measurement_harness(tmp_path):
    before, archive, after = build_source_pair(tmp_path, "web/scripts/browser-driver.mjs")
    binding = browser.verify_build_sources(before, archive, after)
    assert binding["build_source_manifest_sha256"] == browser.digest(before)
    assert binding["measurement_source_manifest_sha256"] == browser.digest(after)
    assert binding["measurement_only_changes"][0]["path"] == "web/scripts/browser-driver.mjs"
    assert len(binding["measurement_only_changes"]) == 1


@pytest.mark.parametrize("changed", ["web/scripts/browser-build.mjs", "web/src/CodeBlock.tsx",
                                   "tests/fixtures/workbench_browser/manifest.json",
                                   "tests/fixtures/workbench_browser/reference-CodeBlock.tsx"])
def test_build_reuse_rejects_product_builder_reference_and_manifest_changes(tmp_path, changed):
    before, archive, after = build_source_pair(tmp_path, changed)
    with pytest.raises(ValueError, match="build-bound source changed"):
        browser.verify_build_sources(before, archive, after)


def test_build_reuse_rejects_pathset_duplicate_and_archive_tampering(tmp_path):
    before, archive, after = build_source_pair(tmp_path, "scripts/run_workbench_browser.py")
    current = json.loads(after)
    current["files"].pop()
    with pytest.raises(ValueError, match="input set mismatch"):
        browser.verify_build_sources(before, archive, json.dumps(current).encode())
    current = json.loads(after)
    current["files"].append(current["files"][0])
    with pytest.raises(ValueError, match="duplicate source"):
        browser.verify_build_sources(before, archive, json.dumps(current).encode())
    with zipfile.ZipFile(str(archive), "a") as stream:
        stream.writestr("extra.txt", b"not declared")
    with pytest.raises(ValueError, match="ZIP input set mismatch"):
        browser.verify_build_sources(before, archive, after)


def sequence_blob(rows):
    data = bytearray(48 * len(rows))
    for index, (pid, parent, sequence) in enumerate(rows):
        offset = index * 48
        struct.pack_into("<I", data, offset, 48 if index + 1 < len(rows) else 0)
        struct.pack_into("<QQQ", data, offset + 8, pid, parent, sequence)
    return bytes(data)


def test_public_sequence_parser_rejects_duplicate_pid_generation_and_bad_bounds():
    data = sequence_blob([(10, 1, 100), (11, 10, 90)])
    assert browser.parse_process_sequences(data, 4096)[11] == dict(parent=10, sequence=90)
    for rows in ([(10, 1, 100), (10, 1, 101)], [(10, 1, 100), (11, 10, 100)]):
        with pytest.raises(ValueError, match="duplicate"):
            browser.parse_process_sequences(sequence_blob(rows), 4096)
    for truncated in (data[:47], data[:50]):
        with pytest.raises(ValueError):
            browser.parse_process_sequences(truncated, 4096)
    malformed = bytearray(data)
    struct.pack_into("<I", malformed, 0, 49)
    with pytest.raises(ValueError, match="bounds"):
        browser.parse_process_sequences(bytes(malformed), 4096)
    malformed = bytearray(data)
    struct.pack_into("<HHQ", malformed, 32, 2, 2, 0)
    with pytest.raises(ValueError):
        browser.parse_process_sequences(bytes(malformed), 4096)


def capture_tree_case(monkeypatch, before, after=None, created=None, read_fail=None, exited=None, previous=None, identities=None, read_hook=None):
    created = created or {1: 50, 10: 100, 11: 101, 12: 102}
    exited, reads = exited or {}, []

    class Handle:
        def __init__(self, pid):
            self.pid = pid
            self.created = created[pid]

        def times(self):
            return self.created, exited.get(self.pid, 0)

        def close(self):
            pass

    class Sequences:
        def __init__(self):
            self.values = iter([before, after if after is not None else before])

        def snapshot(self):
            now = time.monotonic_ns()
            wall = browser.windows_time_ns()
            return next(self.values), dict(start_ns=now, end_ns=now, start_wall_ns=wall, end_wall_ns=wall)

    class Reader:
        def read(self, handle):
            reads.append(handle.pid)
            if read_hook is not None:
                read_hook(handle, exited)
            if handle.pid == read_fail:
                raise OSError("controlled EX2 failure")
            now = time.monotonic_ns()
            return dict(private_ws=handle.pid * 10, start_ns=now, end_ns=now, read_access=0x1000)

    monkeypatch.setattr(browser, "WindowsProcessHandle", Handle)
    state = dict(pid=10, parent_pid=1, created=100, parent_created=50, parent_handle=Handle(1),
                 handles={pid: Handle(pid) for pid in ({10} | set(previous or []))},
                 previous_owned=set(previous or []), identities=identities or {}, window_start=dict(epoch_ms=0))
    row, owned = browser.sample_handle_bound_tree(state, Sequences(), Reader())
    return row, owned, reads, state


def recursive_sequence_tree():
    return {1: dict(parent=0, sequence=999), 10: dict(parent=1, sequence=500),
            11: dict(parent=10, sequence=300), 12: dict(parent=11, sequence=100)}


def test_handle_memory_reads_complete_three_level_tree_without_sorting_sequences(monkeypatch):
    row, owned, reads, _ = capture_tree_case(monkeypatch, recursive_sequence_tree())
    assert set(owned) == {10, 11, 12} and reads == [10, 11, 12]
    assert row["total"] == 330 and not row["faults"] and not row["missing"]
    assert row["observation_version"] == browser.MEMORY_OBSERVATION_VERSION


@pytest.mark.parametrize("change", ["new_grandchild", "missing_grandchild", "pid_reuse", "parent_reuse"])
def test_handle_memory_rejects_mid_tick_tree_and_generation_changes(monkeypatch, change):
    before = recursive_sequence_tree()
    after = {pid: dict(row) for pid, row in before.items()}
    if change == "new_grandchild":
        before.pop(12)
    elif change == "missing_grandchild":
        after.pop(12)
    elif change == "pid_reuse":
        after[12]["sequence"] = 101
    else:
        after[11]["sequence"] = 301
    row, _, _, _ = capture_tree_case(monkeypatch, before, after)
    assert row["faults"] and any("sequence_or_parent_changed" in x for x in row["faults"])


def test_handle_memory_excludes_child_older_than_current_parent_identity(monkeypatch):
    row, owned, reads, _ = capture_tree_case(monkeypatch, recursive_sequence_tree(),
                                           created={1: 50, 10: 100, 11: 99, 12: 102})
    assert set(owned) == {10} and reads == [10] and row["total"] == 100


def test_handle_memory_fails_closed_on_unread_stable_grandchild(monkeypatch):
    row, owned, reads, _ = capture_tree_case(monkeypatch, recursive_sequence_tree(), read_fail=12)
    assert set(owned) == {10, 11, 12} and reads == [10, 11, 12]
    assert row["missing"] == [12] and "private_resident_read_failed:12" in row["faults"]


def test_handle_memory_rejects_known_live_or_historical_orphan_descendant(monkeypatch):
    before = recursive_sequence_tree()
    before.pop(11)
    row, _, _, _ = capture_tree_case(monkeypatch, before, previous={12})
    assert "known_live_identity_missing:12" in row["faults"]
    row, _, _, _ = capture_tree_case(monkeypatch, before, identities={"11:101": dict(parent=10, created=101)})
    assert "historical_descendant_without_live_parent_chain" in row["faults"]


@pytest.mark.parametrize("fault", ["old_sequence", "wrong_creation", "unbracketed_read"])
def test_handle_memory_rejects_cached_identity_or_unbracketed_reads(monkeypatch, fault):
    before = recursive_sequence_tree()
    _, _, _, state = capture_tree_case(monkeypatch, before)
    if fault == "old_sequence":
        state["known_sequences"][(12, 102)] = 99
    if fault == "wrong_creation":
        state["generation_creations"][(12, 100)] = 103
    class Sequences:
        def snapshot(self):
            now = time.monotonic_ns()
            return before, dict(start_ns=now, end_ns=now, start_wall_ns=0, end_wall_ns=0)
    class Reader:
        def read(self, handle):
            now = time.monotonic_ns()
            return dict(private_ws=10, start_ns=0 if fault == "unbracketed_read" else now, end_ns=now)
    row, _ = browser.sample_handle_bound_tree(state, Sequences(), Reader())
    expected = {"old_sequence": "sequence_changed_for_cached_creation:12",
                "wrong_creation": "creation_changed_for_same_sequence:12",
                "unbracketed_read": "private_resident_read_outside_tick"}
    assert expected[fault] in row["faults"]


@pytest.mark.parametrize("pid", [1, 12])
def test_handle_memory_rejects_owner_or_descendant_exit_during_tick(monkeypatch, pid):
    def exit_during_read(handle, exited):
        if handle.pid == 12:
            exited[pid] = 200
    row, _, _, _ = capture_tree_case(monkeypatch, recursive_sequence_tree(), read_hook=exit_during_read)
    expected = "owner_parent_changed_during_tick" if pid == 1 else "owned_identity_exited_during_tick:12"
    assert expected in row["faults"]


def test_memory_cleanup_attempts_every_owned_handle_and_preserves_failure():
    closed = []
    class Handle:
        def __init__(self, name):
            self.name = name
        def close(self):
            closed.append(self.name)
            if self.name == "child":
                raise OSError("controlled close failure")
    state = dict(handles={10: Handle("root"), 11: Handle("child")}, parent_handle=Handle("owner"))
    errors = browser.close_memory_state(state)
    assert closed == ["root", "child", "owner"] and len(errors) == 1 and "controlled close failure" in errors[0]
    assert browser.close_memory_state(state) == []


def test_failed_old_handle_close_does_not_lose_unregistered_replacement(monkeypatch):
    class Handle:
        def __init__(self, created, exited, fail=False):
            self.created, self.exited, self.fail, self.closed = created, exited, fail, False
        def times(self):
            return self.created, self.exited
        def close(self):
            if self.fail:
                raise OSError("controlled old close failure")
            self.closed = True
    old, new = Handle(100, 200, True), Handle(300, 0)
    monkeypatch.setattr(browser, "WindowsProcessHandle", lambda pid: new)
    handles, pending = {42: old}, []
    _, _, observation, faults = browser.sample_process_identity(handles, 42, pending)
    assert handles[42] is old and new.closed and not pending
    assert faults == ["identity_unreadable:42"] and "controlled old close failure" in observation["error"]["message"]


def test_failed_replacement_close_remains_registered_for_final_cleanup(monkeypatch):
    class Handle:
        created = 100
        def times(self):
            raise OSError("controlled identity failure")
        def close(self):
            raise OSError("controlled replacement close failure")
    replacement, pending = Handle(), []
    monkeypatch.setattr(browser, "WindowsProcessHandle", lambda pid: replacement)
    _, _, observation, faults = browser.sample_process_identity({}, 42, pending)
    assert pending == [replacement] and faults
    assert "controlled replacement close failure" in observation["replacement_cleanup_error"]


def test_finish_failure_cannot_skip_any_state_or_handle_cleanup():
    closed = []
    class Handle:
        def __init__(self, name):
            self.name = name
        def close(self):
            closed.append(self.name)
    active = {Path("first"): dict(handles={10: Handle("first-root")}, parent_handle=Handle("first-owner")),
              Path("second"): dict(handles={20: Handle("second-root")}, parent_handle=Handle("second-owner"))}
    def finish(folder, state, interrupted):
        raise OSError("controlled output failure:" + str(folder))
    errors = browser.finalize_memory_states(active, finish)
    assert closed == ["first-root", "first-owner", "second-root", "second-owner"]
    assert len(errors) == 2 and all("controlled output failure" in error for error in errors)


def test_json_artifact_is_complete_before_exclusive_publication(tmp_path, monkeypatch):
    destination = tmp_path / "memory.json"
    publisher = "rename" if os.name == "nt" else "link"
    real_publish = getattr(os, publisher)
    observed = []
    def publish(source, target):
        assert not destination.exists()
        observed.append(json.loads(Path(source).read_text(encoding="utf-8")))
        real_publish(source, target)
    monkeypatch.setattr(browser.os, publisher, publish)
    browser.write_json(destination, dict(rows=list(range(10000))))
    assert observed == [json.loads(destination.read_text(encoding="utf-8"))]
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize("failure", ["publish", "serialize", "existing"])
def test_json_publication_failure_never_leaves_partial_or_replaces_destination(tmp_path, monkeypatch, failure):
    destination = tmp_path / "memory.json"
    if failure == "existing":
        destination.write_bytes(b'{"original":true}')
    if failure == "publish":
        def unavailable(*args):
            raise OSError("exclusive publication unsupported")
        monkeypatch.setattr(browser.os, "rename" if os.name == "nt" else "link", unavailable)
    value = dict(value=float("nan")) if failure == "serialize" else dict(value=1)
    with pytest.raises((OSError, ValueError)):
        browser.write_json(destination, value)
    if failure == "existing":
        assert destination.read_bytes() == b'{"original":true}'
    else:
        assert not destination.exists()
    assert not list(tmp_path.glob("*.partial")) and not list(tmp_path.glob(".*.partial"))


def test_json_temp_cleanup_failure_does_not_delete_complete_published_artifact(tmp_path, monkeypatch):
    destination = tmp_path / "memory.json"
    destination.write_bytes(b'{"complete":true}')
    real_unlink = os.unlink
    pending = []
    def denied(path):
        pending.append(path)
        raise OSError("controlled temporary cleanup failure")
    monkeypatch.setattr(browser.os, "unlink", denied)
    try:
        with pytest.raises(OSError, match="controlled temporary cleanup"):
            browser.write_json(destination, dict(complete=True))
        assert json.loads(destination.read_text(encoding="utf-8")) == dict(complete=True)
        assert len(pending) == 1 and Path(pending[0]).is_file()
    finally:
        for path in pending:
            real_unlink(path)


@pytest.mark.parametrize("failure", ["none", "memory_parse", "memory_stop", "server_stop", "server_parse", "edge_wait", "server_wait", "round_write", "jobs", "launch_log_first"])
def test_actual_driver_cleanup_stages_continue_after_injected_failures(failure):
    node = Path("D:/Program Files/nodejs/node.exe")
    if not node.is_file():
        pytest.skip("declared Windows Node profile unavailable")
    source = (browser.ROOT / "web/scripts/browser-driver.mjs").read_text(encoding="utf-8")
    helper = source[source.index("async function continueCleanup("):source.index("\nasync function round(")]
    start = source.index("await continueCleanup([")
    stages = source[start:source.index("], result);", start) + len("], result);")]
    setup = r"""
import path from "node:path";
const failure = process.argv[1], trace = [], folder = "own-round", memoryObservationVersion = "a16-handle-ex2-sequence-v2";
const input = { mode: "diagnostic" }, result = { success: true, failures: [], ...(["none", "launch_log_first"].includes(failure) ? {} : { error: "original primary failure" }) };
const sha = () => "checked-elsewhere", sleep = async () => {};
const write = (target) => { const name = path.basename(target); trace.push("write:" + name); if ((failure === "memory_stop" && name === "memory-stop.signal") || (failure === "round_write" && name === "result.json")) throw new Error("injected " + name); };
const fs = {
 existsSync: (target) => target.endsWith("memory.json") || target.endsWith("server-results.json"),
 closeSync: (descriptor) => { trace.push("close-log:" + descriptor); if (failure === "launch_log_first" && descriptor === 5) throw new Error("injected launch log close"); },
 writeFileSync: (target) => { trace.push("write:" + path.basename(target)); if (failure === "server_stop") throw new Error("injected server stop"); },
 readFileSync: (target) => {
  const memory = target.endsWith("memory.json"); trace.push("read:" + path.basename(target));
  if ((memory && failure === "memory_parse") || (!memory && failure === "server_parse")) return Buffer.from("{");
  return Buffer.from(JSON.stringify(memory ? { status: "sampled", observation_version: memoryObservationVersion, sampled_peak: 10 } : { guard: [], requests: [] }));
 }
};
const cdp = async () => { trace.push("browser-close"); };
const closeOwnedManagement = async () => { trace.push("management-close"); };
const browser = { unref: () => trace.push("edge-unref") }, server = { stdout: { destroy: () => trace.push("server-stream-destroy") }, unref: () => trace.push("server-unref") };
const browserExit = Promise.resolve({ code: 0, signal: null }), serverExit = Promise.resolve({ code: 0, signal: null });
const deadline = async (promise, timeout, label) => { trace.push("wait:" + label); if ((failure === "edge_wait" && label.startsWith("Edge")) || (failure === "server_wait" && label.startsWith("server"))) throw new Error("injected " + label); return promise; };
const serverLog = failure === "launch_log_first" ? 5 : null, edgeLog = failure === "launch_log_first" ? 6 : null;
const socket = { close: () => trace.push("socket-close") }, pending = new Map([[1, { timer: undefined, reject: () => trace.push("pending-reject") }]]);
const job = failure === "jobs" ? Promise.reject(new Error("injected observer failure")) : Promise.resolve();
job.catch(() => {});
const jobs = [job];
"""
    code = setup + helper + stages + '\nconsole.log(JSON.stringify({ trace, result, pending: pending.size, jobs: jobs.length }));'
    env = {name: os.environ[name] for name in ("SystemRoot", "WINDIR", "SystemDrive", "COMSPEC", "PATHEXT") if name in os.environ}
    env.update(PATH="C:/Windows/System32")
    process = subprocess.run([str(node), "--input-type=module", "--eval", code, failure], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    assert process.returncode == 0, process.stderr.decode("utf-8", errors="replace")
    value = json.loads(process.stdout)
    for operation in ("browser-close", "socket-close", "write:stop.signal", "wait:server cleanup unconfirmed", "read:server-results.json", "write:result.json"):
        assert operation in value["trace"], (failure, operation, value)
    assert value["pending"] == value["jobs"] == 0
    if failure == "none":
        assert value["result"]["success"] and not value["result"]["cleanupErrors"]
    else:
        assert not value["result"]["success"] and value["result"]["cleanupErrors"]
        if failure == "launch_log_first":
            assert "injected launch log close" in value["result"]["error"]
            assert "close-log:5" in value["trace"] and "close-log:6" in value["trace"]
        else:
            assert value["result"]["error"] == "original primary failure"


@pytest.mark.parametrize("index", [0, 7, 8, 17])
def test_diagnostic_projection_selects_one_original_case_without_qualifying(index):
    original = browser.build_schedule("smoke")
    assert browser.build_schedule("diagnostic", diagnostic_case=index) == [original[index]]
    assert len(original) == 18
    with pytest.raises(ValueError):
        browser.build_schedule("smoke", diagnostic_case=index)
    with pytest.raises(ValueError):
        browser.build_schedule("diagnostic", retest=True, diagnostic_case=index)
    with pytest.raises(ValueError):
        browser.build_schedule("diagnostic", cell=0, diagnostic_case=index)


@pytest.mark.parametrize("index", [-1, 18, True, "7"])
def test_diagnostic_projection_rejects_undeclared_indices(index):
    with pytest.raises(ValueError):
        browser.build_schedule("diagnostic", diagnostic_case=index)


@pytest.mark.parametrize("mutation", ["none", "canonical", "wrong_case", "multiple", "out_of_range", "retest", "cell", "formal"])
def test_actual_driver_rejects_tampered_or_qualifying_diagnostic_projection(mutation):
    node = Path("D:/Program Files/nodejs/node.exe")
    if not node.is_file():
        pytest.skip("declared Windows Node profile unavailable")
    source = (browser.ROOT / "web/scripts/browser-driver.mjs").read_text(encoding="utf-8")
    helper = source[source.index("function validateDiagnosticSchedule("):source.index("\nasync function continueCleanup(")]
    original = browser.build_schedule("smoke")
    config = dict(mode="diagnostic", diagnostic_smoke_case=7, diagnostic_smoke_schedule=original)
    schedule = [dict(original[7])]
    if mutation == "canonical":
        config["diagnostic_smoke_schedule"][0]["size"] = 9999
    elif mutation == "wrong_case":
        schedule = [original[8]]
    elif mutation == "multiple":
        schedule *= 2
    elif mutation == "out_of_range":
        config["diagnostic_smoke_case"] = 18
    elif mutation == "retest":
        config["retest"] = True
    elif mutation == "cell":
        config["retest_cell"] = 0
    elif mutation == "formal":
        config["mode"] = "smoke"
    payload = json.dumps(dict(input=config, schedule=schedule), separators=(",", ":"))
    setup = 'import crypto from "node:crypto"; const sha = (value) => crypto.createHash("sha256").update(value).digest("hex");\n'
    code = setup + helper + '\nconst value = JSON.parse(process.argv[1]); let rejected = false; try { validateDiagnosticSchedule(value.input, value.schedule); } catch { rejected = true; } console.log(JSON.stringify({rejected}));'
    env = {name: os.environ[name] for name in ("SystemRoot", "WINDIR", "SystemDrive", "COMSPEC", "PATHEXT") if name in os.environ}
    env.update(PATH="C:/Windows/System32")
    process = subprocess.run([str(node), "--input-type=module", "--eval", code, payload], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    assert process.returncode == 0, process.stderr.decode("utf-8", errors="replace")
    assert json.loads(process.stdout)["rejected"] is (mutation != "none")


def historical_pid_branch():
    return {1: dict(parent=0, sequence=999), 10: dict(parent=1, sequence=500),
            12: dict(parent=11, sequence=100), 13: dict(parent=12, sequence=200),
            14: dict(parent=10, sequence=300)}


def test_historical_pid_collision_excludes_only_individually_proven_pre_root_identities(monkeypatch):
    row, owned, reads, _ = capture_tree_case(
        monkeypatch, historical_pid_branch(),
        created={1: 50, 10: 100, 12: 90, 13: 95, 14: 103},
        identities={"11:105": dict(parent=10, created=105, sequence=400)})
    assert set(owned) == {10, 14} and reads == [10, 14]
    assert not row["faults"] and not row["missing"]
    assert row["disproven_preexisting_identities"] == [
        dict(pid=12, created=90, parent=11, sequence=100, root_created=100, handle_after=[90, 0]),
        dict(pid=13, created=95, parent=12, sequence=200, root_created=100, handle_after=[95, 0])]
    assert {x["pid"] for x in row["sequence_before"]} == {1, 10, 12, 13, 14}
    assert row["total"] == 240


@pytest.mark.parametrize("created", [0, 100, 101, 106])
def test_historical_identity_not_proven_older_than_root_remains_invalid(monkeypatch, created):
    row, _, _, _ = capture_tree_case(
        monkeypatch, historical_pid_branch(),
        created={1: 50, 10: 100, 12: created, 13: 107, 14: 103},
        identities={"11:105": dict(parent=10, created=105, sequence=400)})
    assert "historical_descendant_without_live_parent_chain" in row["faults"]
    assert row["disproven_preexisting_identities"] == []


def test_young_child_of_preexisting_branch_is_not_silently_excluded(monkeypatch):
    row, _, _, _ = capture_tree_case(
        monkeypatch, historical_pid_branch(),
        created={1: 50, 10: 100, 12: 90, 13: 102, 14: 103},
        identities={"11:105": dict(parent=10, created=105, sequence=400)})
    assert "historical_descendant_without_live_parent_chain" in row["faults"]
    assert [item["pid"] for item in row["disproven_preexisting_identities"]] == [12]


@pytest.mark.parametrize("change", ["new_descendant", "generation", "parent"])
def test_preexisting_proof_cannot_hide_mid_tick_candidate_changes(monkeypatch, change):
    before = historical_pid_branch()
    after = {pid: dict(row) for pid, row in before.items()}
    if change == "new_descendant":
        after[15] = dict(parent=12, sequence=150)
    elif change == "generation":
        after[12]["sequence"] = 101
    else:
        after[12]["parent"] = 10
    row, _, _, _ = capture_tree_case(
        monkeypatch, before, after,
        created={1: 50, 10: 100, 12: 90, 13: 95, 14: 103},
        identities={"11:105": dict(parent=10, created=105, sequence=400)})
    assert any("sequence_or_parent_changed" in value for value in row["faults"])


@pytest.mark.parametrize("failure", ["exited", "changed_creation", "unreadable"])
def test_preexisting_candidate_requires_final_same_live_handle_identity(monkeypatch, failure):
    original = browser.sample_process_identity

    def sample_identity(handles, pid, pending=None):
        value = original(handles, pid, pending)
        if pid == 12:
            if failure == "unreadable":
                def failed_times():
                    raise OSError("controlled final identity failure")
                handles[pid].times = failed_times
            else:
                handles[pid].times = lambda: (90, 200) if failure == "exited" else (91, 0)
        return value

    monkeypatch.setattr(browser, "sample_process_identity", sample_identity)
    row, _, _, _ = capture_tree_case(
        monkeypatch, historical_pid_branch(),
        created={1: 50, 10: 100, 12: 90, 13: 95, 14: 103},
        identities={"11:105": dict(parent=10, created=105, sequence=400)})
    assert "historical_descendant_without_live_parent_chain" in row["faults"]
    assert [item["pid"] for item in row["disproven_preexisting_identities"]] == [13]
    if failure == "unreadable":
        assert "preexisting_identity_unreadable:12" in row["faults"]
