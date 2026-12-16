"""Managed runtime files: real isolated disk/catalog, no COM/model/profile IO."""

import ast
from dataclasses import replace
from pathlib import Path
import threading

import pytest

pytestmark = pytest.mark.integration

from lv_trans.workbench.errors import WorkbenchError, WorkbenchErrorCode
from lv_trans.workbench.storage import ManagedStorage, StoragePolicy, default_storage_root


def test_shared_output_port_budgets_workers_binary_and_atomic_guards(tmp_path):
    from lv_trans.common.atomic import atomic_write_text
    from lv_trans.common.output import open_output_stream, write_output_text, write_output_bytes
    service = storage(tmp_path, workspace_max_bytes=2000)
    try:
        unit = service.begin("worker")
        target = unit.path / "worker.txt"
        errors = []
        def worker():
            try:
                write_output_text(target, "worker", encoding="utf-8")
                write_output_bytes(unit.path / "binary.bin", b"\xff\x00")
            except Exception as error:
                errors.append(error)
        thread = threading.Thread(target=worker)
        thread.start(); thread.join(timeout=5)
        assert not thread.is_alive() and not errors
        assert (unit.path / "binary.bin").read_bytes() == b"\xff\x00"
        with open_output_stream(unit.path / "stream.bin", "wb") as stream:
            stream.write(b"first")
            stream.write(b"second")
        assert (unit.path / "stream.bin").read_bytes() == b"firstsecond"
        with pytest.raises(WorkbenchError), open_output_stream(unit.path / "oversize.bin", "wb") as stream:
            stream.write(b"x" * 2001)
        assert not (unit.path / "oversize.bin").exists()
        with pytest.raises(WorkbenchError) as blocked:
            write_output_bytes(unit.path / "large.bin", b"x" * 2001)
        assert blocked.value.details["metric"] == "workspace_max_bytes"
        assert blocked.value.details["requested"] > blocked.value.details["limit"]
        from contextlib import contextmanager
        @contextmanager
        def cancelled_commit():
            raise InterruptedError("cancel before replace")
            yield
        with pytest.raises(InterruptedError):
            atomic_write_text(target, "replacement", commit_guard=cancelled_commit)
        assert target.read_text(encoding="utf-8") == "worker"
        assert not list(unit.path.glob("*.tmp"))
        service.finish(unit.unit_id)
        with pytest.raises(OSError):
            write_output_text(target, "late writer", encoding="utf-8")
        with service.lease(unit.unit_id), pytest.raises(OSError):
            write_output_text(target, "reader is not a writer", encoding="utf-8")
        assert target.read_text(encoding="utf-8") == "worker"
        legacy = tmp_path / "legacy.txt"
        assert write_output_text(legacy, "legacy", encoding="utf-8") == 6
    finally:
        service.close()


def test_worker_writes_account_for_each_file_and_reject_late_commits(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager

    from lv_trans.common.atomic import atomic_write_text
    from lv_trans.common.output import write_output_bytes

    service = storage(tmp_path, workspace_max_bytes=8192)
    try:
        unit = service.begin("workers")
        before = service.snapshot()["groups"]["active"]

        def publish(index):
            target = unit.path / str(index)
            data = bytes([index]) * 64
            assert write_output_bytes(target, data) == len(data)
            assert target.read_bytes() == data

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(publish, range(32)))
        after = service.snapshot()["groups"]["active"]
        assert after["files"] == before["files"] + 32
        assert after["bytes"] == before["bytes"] + 32 * 64
        target = unit.path / "1"
        original = target.read_bytes()
        entered = []

        @contextmanager
        def guard():
            entered.append(True)
            assert target.read_bytes() == original
            assert any(p.read_bytes() == b"new" for p in unit.path.glob("*.tmp"))
            yield
            assert target.read_bytes() == b"new"

        with pytest.raises(WorkbenchError) as blocked:
            atomic_write_text(target, "x" * 8192, commit_guard=guard)
        assert blocked.value.code == WorkbenchErrorCode.storage_quota
        assert not entered
        atomic_write_text(target, "new", commit_guard=guard)
        assert entered == [True]
        service.finish(unit.unit_id)
        with pytest.raises(OSError):
            write_output_bytes(target, b"late")
        assert target.read_bytes() == b"new"
    finally:
        service.close()


def test_output_accounting_reconciles_a_producer_rename(tmp_path):
    service = storage(tmp_path)
    try:
        unit = service.begin("rename")
        one, two = unit.path / "one.txt", unit.path / "two.txt"
        unit.write_text(one, "x" * 100)
        one.replace(two)
        unit.write_text(one, "y" * 200)
        group = service.snapshot()["groups"]["active"]
        assert group["bytes"] == sum(path.stat().st_size for path in unit.path.iterdir())
        assert group["files"] == 3
        service.finish(unit.unit_id)
    finally:
        service.close()


def test_atomic_temporary_does_not_repeat_a_long_target_filename(tmp_path):
    service = storage(tmp_path)
    try:
        unit = service.begin("long-filename")
        length = 247 - len(str(unit.path)) - 5
        if length < 16:
            service.finish(unit.unit_id)
            pytest.skip("Test workspace itself leaves no room below MAX_PATH")
        target = unit.path / ("a" * length + ".txt")
        assert len(str(target)) < 250
        unit.write_text(target, "bounded atomic temporary")
        assert target.read_text(encoding="utf-8") == "bounded atomic temporary"
        service.finish(unit.unit_id)
    finally:
        service.close()


def test_managed_batch_writes_do_not_rescan_every_previous_file(tmp_path, monkeypatch):
    service = storage(tmp_path)
    try:
        unit = service.begin("large-batch")
        real, scans = service._inventory, []
        def inventory(row):
            scans.append(row["id"])
            return real(row)
        monkeypatch.setattr(service, "_inventory", inventory)
        for index in range(100):
            unit.write_text(unit.path / (str(index) + ".json"), "{}")
        assert scans == []
        unit.checkpoint()
        assert scans == [unit.unit_id]
        service.finish(unit.unit_id)
    finally:
        service.close()


def test_sdk_signatures_are_borrowed_across_runs_without_mutating_history(tmp_path):
    from dataclasses import asdict
    import json
    from lv_trans.concurrency import ComExtractionBroker
    from lv_trans.workbench.production import WorkbenchToolRegistry
    from lv_trans.sdk.library import SubVISignature
    service, broker = storage(tmp_path), ComExtractionBroker()
    try:
        unit = service.begin("sdk-producer")
        signature = SubVISignature(path="C:/synthetic.vi", description="cached-interface")
        unit.write_text(unit.path / "sdk_cache/subvi_signatures.json", json.dumps({"synthetic": asdict(signature)}))
        unit.write_text(unit.path / "sdk_cache/sig_mtimes.json", json.dumps({"synthetic": 1234}))
        service.finish(unit.unit_id)
        material(service, "newer-analysis-without-sdk")
        registry = WorkbenchToolRegistry(storage=service, com_broker=broker,
            conversations=None, output_root=tmp_path / "legacy")
        assert registry._sdk.subvi_signatures["synthetic"].description == "cached-interface"
        assert registry._sig_mtimes["synthetic"] == 1234
        assert not registry._sdk.converted_python
        assert registry._sdk_cache_dir == (tmp_path / "legacy/sdk_cache")
        assert not any(service._leases.values())
        service.collect(clear=True)
        empty = WorkbenchToolRegistry(storage=service, com_broker=broker,
            conversations=None, output_root=tmp_path / "legacy")
        assert not empty._sdk.subvi_signatures
    finally:
        broker.close(wait=True); service.close()


def test_optional_sdk_cache_quota_does_not_break_the_producer(tmp_path):
    from types import SimpleNamespace
    from lv_trans.concurrency import ComExtractionBroker
    from lv_trans.workbench.production import WorkbenchToolRegistry
    from lv_trans.sdk.library import SubVISignature
    service, broker = storage(tmp_path, workspace_max_bytes=1024), ComExtractionBroker()
    try:
        registry = WorkbenchToolRegistry(storage=service, com_broker=broker,
            conversations=None, output_root=tmp_path / "legacy")
        registry._wb_execution = SimpleNamespace(context=SimpleNamespace(request_id="optional-sdk-cache"))
        registry._sdk.subvi_signatures["large"] = SubVISignature(path="synthetic.vi", description="x" * 2000)
        registry._save_sdk_cache()
        assert not (tmp_path / "legacy").exists()
        assert not (registry.output_root / "sdk_cache/subvi_signatures.json").exists()
        registry.finish_storage()
        assert service.snapshot()["groups"]["active"]["units"] == 0
    finally:
        broker.close(wait=True); service.close()


def storage(tmp_path, **changes):
    policy = replace(StoragePolicy(), **changes)
    return ManagedStorage(tmp_path / "owned", policy=policy, maintenance_seconds=0)


def material(service, owner="request", text="sample"):
    unit = service.begin(owner)
    unit.write_text(unit.path / "report.json", text)
    service.finish(unit.unit_id)
    return unit


def test_repeated_runs_bound_physical_bytes_files_and_catalog(tmp_path):
    service = storage(tmp_path, cache_max_bytes=2048, cache_max_files=12, cache_max_units=3)
    try:
        recent = []
        for index in range(100):
            recent.append(material(service, str(index), "x" * 450))
            group = service.snapshot()["groups"]["cache"]
            actual = list(service.objects.rglob("*"))
            assert group["bytes"] <= 2048 and group["files"] <= 12 and group["units"] <= 3
            assert sum(p.stat().st_size for p in actual if p.is_file()) == group["bytes"]
            assert sum(p.is_file() for p in actual) == group["files"]
        assert service._db.execute("SELECT COUNT(*) FROM units").fetchone()[0] <= 3
        assert all(unit.path.exists() for unit in recent[-3:])
        assert all(not unit.path.exists() for unit in recent[:-3])
    finally:
        service.close()


def test_preview_and_running_owner_prevent_deletion_until_released(tmp_path):
    service = storage(tmp_path)
    try:
        unit = material(service)
        with service.lease(unit.unit_id):
            result = service.collect(clear=True)
            assert result["skipped_units"] == 1 and (unit.path / "report.json").exists()
            with pytest.raises(WorkbenchError) as error:
                with service.lease(unit.unit_id):
                    pass
            assert error.value.code is WorkbenchErrorCode.artifact_expired
        assert service.collect()["removed_units"] == 1
        active = service.begin("still-physical")
        ready = threading.Event()
        service.finish(active.unit_id, released=ready.is_set)
        service.collect(clear=True)
        assert active.path.exists() and service.snapshot()["groups"]["active"]["units"] == 1
        ready.set()
        service.collect(clear=True)
        assert not active.path.exists()
    finally:
        service.close()


def test_retained_and_foreign_files_survive_manual_and_ttl_cleanup(tmp_path):
    service = storage(tmp_path, cache_ttl_seconds=1)
    try:
        kept = material(service)
        service.retain(kept.unit_id)
        foreign = service.objects / "not-enrolled"
        foreign.mkdir(); (foreign / "personal.txt").write_text("keep", encoding="utf-8")
        material(service, "other")
        service.collect(clear=True)
        assert (kept.path / "report.json").read_text(encoding="utf-8") == "sample"
        assert (foreign / "personal.txt").read_text(encoding="utf-8") == "keep"
        assert service.state(kept.unit_id) == "retained"
    finally:
        service.close()


def test_write_admission_and_policy_cas_are_atomic(tmp_path):
    service = storage(tmp_path, workspace_max_bytes=1000)
    try:
        unit = service.begin("writer")
        with pytest.raises(WorkbenchError) as error:
            unit.write_text(unit.path / "too-large.txt", "x" * 1001)
        assert error.value.code is WorkbenchErrorCode.storage_quota
        assert not (unit.path / "too-large.txt").exists()
        unit.write_text(unit.path / "small.txt", "before")
        with pytest.raises(WorkbenchError):
            unit.write_text(unit.path / "small.txt", "x" * 1000)
        assert (unit.path / "small.txt").read_text(encoding="utf-8") == "before"
        with pytest.raises(ValueError):
            unit.write_text(tmp_path / "outside", "forbidden")
        baseline = service.snapshot()
        updated = service.update_policy({"cache_max_files": 4}, baseline["revision"])
        with pytest.raises(WorkbenchError) as stale:
            service.update_policy({"cache_max_files": 1}, baseline["revision"])
        assert stale.value.code is WorkbenchErrorCode.stale_revision
        assert service.snapshot() == updated
        service.finish(unit.unit_id)
    finally:
        service.close()


def test_cleanup_batches_survive_restart_and_finish_without_new_clear(tmp_path):
    service = storage(tmp_path, sweep_max_files=1)
    unit = service.begin("batch")
    for index in range(7):
        unit.write_text(unit.path / "nested" / (str(index) + ".txt"), "value")
    service.finish(unit.unit_id)
    result = service.collect(clear=True)
    assert result["pending"] and unit.path.exists()
    service.close()
    reopened = storage(tmp_path)
    try:
        for _ in range(12):
            reopened.collect()
        assert not unit.path.exists()
        assert reopened.snapshot()["groups"]["deleting"]["units"] == 0
    finally:
        reopened.close()


def test_orphan_grace_ttl_and_backwards_clock(tmp_path):
    now = [1000.0]
    root = tmp_path / "owned"
    service = ManagedStorage(root, clock=lambda: now[0], maintenance_seconds=0)
    unit = material(service)
    service._db.execute("UPDATE units SET role='active',session='previous-process' WHERE id=?", (unit.unit_id,))
    service.close()
    service = ManagedStorage(root, clock=lambda: now[0], maintenance_seconds=0)
    try:
        assert service.state(unit.unit_id) == "orphan"
        now[0] = 900
        service.collect()
        assert unit.path.exists()
        now[0] = 1000 + service.policy.orphan_grace_seconds
        service.collect()
        assert not unit.path.exists()
    finally:
        service.close()


def test_marker_tamper_and_delete_failure_are_protected_and_retryable(tmp_path, monkeypatch):
    service = storage(tmp_path)
    try:
        unit = material(service)
        marker = unit.path / ".lvagent-owned.json"
        original = marker.read_text(encoding="utf-8")
        marker.write_text("{}", encoding="utf-8")
        assert service.collect(clear=True)["failed_units"] == 1
        assert (unit.path / "report.json").exists()
        marker.write_text(original, encoding="utf-8")
        real = Path.unlink
        def blocked(path, *args, **kwargs):
            if path.name == "report.json":
                raise PermissionError("locked")
            return real(path, *args, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", blocked)
            assert service.collect()["failed_units"] == 1
        assert service.collect()["removed_units"] == 1
    finally:
        service.close()


def test_link_inside_owned_tree_never_deletes_target(tmp_path):
    service = storage(tmp_path)
    try:
        unit = material(service)
        target = tmp_path / "private.txt"
        target.write_text("private", encoding="utf-8")
        link = unit.path / "link"
        try:
            link.symlink_to(target)
        except OSError:
            pytest.skip("Host cannot create symlinks")
        assert service.collect(clear=True)["failed_units"] == 1
        assert target.read_text(encoding="utf-8") == "private"
        link.unlink()
        service.collect()
    finally:
        service.close()


def test_os_owner_lock_and_read_lease_fence_shutdown(tmp_path):
    service = storage(tmp_path)
    try:
        with pytest.raises(WorkbenchError) as error:
            storage(tmp_path)
        assert error.value.code is WorkbenchErrorCode.instance_locked
        unit = material(service)
        with service.lease(unit.unit_id):
            with pytest.raises(WorkbenchError):
                service.close()
            assert service.state(unit.unit_id) == "cache"
    finally:
        service.close()


def test_pending_writer_holds_historical_readers_until_actual_release(tmp_path):
    service = storage(tmp_path)
    try:
        historical = material(service)
        reader = service.lease(historical.unit_id)
        reader.__enter__()
        current = service.begin("pending-owner")
        ready = threading.Event()
        service.finish(current.unit_id, released=ready.is_set,
            on_released=lambda: reader.__exit__(None, None, None))
        assert service.collect(clear=True)["skipped_units"] == 1
        assert historical.path.exists()
        ready.set()
        service.collect()
        assert not historical.path.exists() and not current.path.exists()
    finally:
        service.close()


def test_changed_files_do_not_masquerade_as_a_live_writer(tmp_path):
    service = storage(tmp_path)
    unit = service.begin("changed-during-run")
    marker = unit.path / ".lvagent-owned.json"
    marker.write_text("{", encoding="utf-8")
    service.finish(unit.unit_id)
    assert service.snapshot()["cleanup_failed"] is True
    assert service.state(unit.unit_id) == "orphan"
    service.close()  # Real writer is released; changed directory remains protected.
    assert unit.path.exists()


def test_retention_intent_survives_an_unreadable_marker_at_finish(tmp_path):
    service = storage(tmp_path)
    try:
        unit = service.begin("retained-output")
        unit.write_text(unit.path / "output.py", "pass")
        marker = unit.path / ".lvagent-owned.json"
        original = marker.read_text(encoding="utf-8")
        marker.write_text("{", encoding="utf-8")
        service.finish(unit.unit_id, retained=True)
        marker.write_text(original, encoding="utf-8")
        service.collect(clear=True)
        assert service.state(unit.unit_id) == "retained"
        assert (unit.path / "output.py").read_text(encoding="utf-8") == "pass"
    finally:
        service.close()


def test_collection_cursor_moves_past_locked_groups(tmp_path, monkeypatch):
    service = storage(tmp_path, sweep_max_units=1)
    try:
        locked = [material(service, "locked-one"), material(service, "locked-two")]
        disposable = material(service, "unlocked")
        real = Path.unlink
        def unlink(path, *args, **kwargs):
            if path.name == "report.json" and any(unit.path in path.parents for unit in locked):
                raise PermissionError("busy")
            return real(path, *args, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", unlink)
            service.collect(clear=True)
            for _ in range(4):
                service.collect()
            assert not disposable.path.exists()
            assert all(unit.path.exists() for unit in locked)
        for _ in range(4):
            service.collect()
    finally:
        service.close()


def test_artifact_binding_expiration_and_legacy_compatibility(tmp_path):
    from lv_trans.workbench.service import WorkbenchService
    from lv_trans.workbench.models import CreateRunInput
    service = storage(tmp_path)
    wb = WorkbenchService.open(tmp_path / "workbench.db", launch_session="storage-test", storage=service)
    try:
        conversation = wb.create_conversation()
        # Use the repository's actual run acceptance, without a model or scheduler.
        result = wb.runs.create_run(CreateRunInput(conversation_id=conversation.id,
            idempotency_key="storage-test", request_digest="storage-test"))
        unit = service.begin(result.record.request_id)
        path = unit.path / "report.json"
        unit.write_text(path, "{}")
        artifact = wb.artifacts.register(result.record.request_id, output_root=str(unit.path),
            backend_path=str(path), target="", kind="report")
        service.finish(unit.unit_id)
        assert wb.artifacts.preview(artifact.artifact_id).text == "{}"
        assert wb.artifacts.get(artifact.artifact_id).to_dto()["storage_state"] == "cache"
        service.collect(clear=True)
        assert wb.artifacts.get(artifact.artifact_id).to_dto()["storage_state"] == "expired"
        with pytest.raises(WorkbenchError) as error:
            wb.artifacts.preview(artifact.artifact_id)
        assert error.value.code is WorkbenchErrorCode.artifact_expired
        assert wb.get_conversation(conversation.id) is not None
    finally:
        wb.close(); service.close()


def test_profile_roots_are_explicit_and_isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    one, two = tmp_path / "profile-one", tmp_path / "profile-two"
    assert default_storage_root(one) != default_storage_root(two)
    assert default_storage_root(one, isolated=True) == one / "runtime"


def test_existing_runtime_moves_with_its_catalog_and_old_references(tmp_path, monkeypatch):
    from lv_trans.workbench.locking import SingleInstanceLock
    from lv_trans.workbench.models import CreateRunInput
    from lv_trans.workbench.service import WorkbenchService
    from lv_trans.workbench.storage import legacy_storage_root, relocate_storage_root

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    profile = tmp_path / "roaming" / "LVAgent"
    profile.mkdir(parents=True)
    db_path = profile / "workbench.db"
    legacy = legacy_storage_root(profile)
    old = ManagedStorage(legacy)
    wb = WorkbenchService.open(db_path, launch_session="before", storage=old)
    try:
        conversation = wb.create_conversation()
        run = wb.runs.create_run(CreateRunInput(conversation_id=conversation.id,
            idempotency_key="before", request_digest="before")).record
        unit = old.begin(run.request_id)
        previous_path = unit.path / "report.txt"
        unit.write_text(previous_path, "kept")
        artifact = wb.artifacts.register(run.request_id, output_root=str(unit.path),
            backend_path=str(previous_path), target="", kind="report")
        old.finish(unit.unit_id, retained=True)
    finally:
        wb.close()
        old.close()

    lock = SingleInstanceLock(profile / "workbench.lock")
    assert lock.acquire()
    try:
        for _ in range(2):  # Opening again after the move keeps old references valid.
            root, previous = relocate_storage_root(profile, lock)
            assert root == profile / "runtime"
            assert previous == legacy and not legacy.exists()
            current = ManagedStorage(root, previous_root=previous)
            wb = WorkbenchService.open(db_path, launch_session="after", storage=current)
            try:
                path = current.resolve_history_path(previous_path)
                assert wb.artifacts.get(artifact.artifact_id).canonical_path == str(path)
                assert wb.artifacts.preview(artifact.artifact_id).text == "kept"
                assert current.artifact_binding(path, run.request_id) == unit.unit_id
            finally:
                wb.close()
                current.close()
    finally:
        lock.release()


def _direct_write(node: ast.Call) -> bool:
    if isinstance(node.func, ast.Name) and node.func.id == "open":
        position = 1
    elif isinstance(node.func, ast.Attribute):
        if node.func.attr in ("write_text", "write_bytes"):
            return True
        if node.func.attr != "open":
            return False
        position = 0
        if isinstance(node.func.value, ast.Name) and node.func.value.id in ("io", "builtins", "Path"):
            position = 1
    else:
        return False
    mode = next((item.value for item in node.keywords if item.arg == "mode"), None)
    if len(node.args) > position:
        mode = node.args[position]
    return (isinstance(mode, ast.Constant) and isinstance(mode.value, str)
            and any(flag in mode.value for flag in "wax+"))


@pytest.mark.parametrize("source,expected", [
    ('open(path, "ab")', True), ('path.open("wb")', True),
    ('path.open(mode="r+b")', True), ('io.open(path, "x")', True),
    ('Path.open(path, "w")', True), ('path.write_bytes(data)', True),
    ('path.open("rb")', False), ('open(path)', False),
])
def test_output_lint_modes(source, expected):
    assert _direct_write(ast.parse(source, mode="eval").body) is expected


def test_producer_modules_do_not_bypass_the_shared_output_port():
    root = Path(__file__).resolve().parents[1] / "lv_trans"
    # Separate publication stores own their locks, projections and exports.
    owned = {
        ("delivery/bundle_store.py", "create", "xb+"),
        ("delivery/runtime_store.py", "create", "xb+"),
        ("delivery/runtime_store.py", "open_owned", "rb+"),
        ("delivery/runtime_store.py", "create_projection", "xb"),
        ("delivery/publication.py", "export_bundle", "xb"),
        ("delivery/publication.py", "safe_report_file", "x"),
    }
    bypasses = []
    for path in root.rglob("*.py"):
        relative = path.relative_to(root)
        if any(part in relative.parts for part in ("workbench", "llm", "desktop", "common")):
            continue
        if path.name in ("desktop_client.py", "desktop_tools.py", "desktop_secrets.py"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not _direct_write(node):
                continue
            if (isinstance(node.func, ast.Attribute) and node.func.attr == "open"
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "path"
                    and node.args and isinstance(node.args[0], ast.Constant)):
                owner = next((fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)
                              and fn.lineno <= node.lineno <= fn.end_lineno), None)
                key = (relative.as_posix(), owner, node.args[0].value)
                if key in owned:
                    owned.remove(key)
                    continue
            bypasses.append((str(relative), node.lineno))
    assert not bypasses, "Generated files must use common.output/atomic: {}".format(bypasses)


@pytest.mark.parametrize("outcome", ["completed", "failed", "canceled", "retained", "missing", "subtask"])
def test_real_registry_and_engine_finish_the_owned_workspace(tmp_path, monkeypatch, outcome):
    from concurrent.futures import Future
    from lv_trans.common.output import write_output_text
    from lv_trans.concurrency import ComExtractionBroker
    from lv_trans.desktop_tools import DesktopToolRegistry
    from lv_trans.workbench.production import WorkbenchToolRegistry
    from lv_trans.workbench.service import WorkbenchService
    class Scheduler:
        def submit(self, target, **kwargs):
            self.target, self.future = target, Future()
            return self.future
        def cancel(self, future):
            return future.cancel()
        def close(self, **kwargs):
            if not self.future.done():
                self.future.cancel()
        def run(self):
            self.future.set_running_or_notify_cancel()
            try:
                self.future.set_result(self.target())
            except BaseException as error:
                self.future.set_exception(error)
    def produce(registry, name, arguments):
        path = registry.output_root / ("generated.py" if outcome == "retained" else "report.json")
        write_output_text(path, "{}", encoding="utf-8")
        if outcome in ("retained", "missing"):
            return dict(ok=True, target="python", source_file=str(path if outcome == "retained" else registry.output_root / "missing.py"),
                        validation={"artifacts": {"python": {"generated": True, "code_review": "passed"}}})
        return dict(ok=True, report_file=str(path))
    monkeypatch.setattr(DesktopToolRegistry, "_execute_authorized", produce)
    class Client:
        def agent_stream(self, messages, stop, registry, **kwargs):
            from lv_trans.composition.agent_host import LegacyAgentHostAdapter
            host = LegacyAgentHostAdapter(registry)  # Captured before the first tool.
            output = host.resolve()
            write_output_text(Path(output.path) / "subtask.json", "{}", encoding="utf-8")
            assert registry.output_root == Path(output.path)
            if outcome == "subtask":
                yield "cached material analysis"
                return
            registry._allowed_conversion_target = "python"
            tool = "convert_vi" if outcome in ("retained", "missing") else "inspect_vi"
            kwargs["on_tool"]("start", tool, {})
            result = registry._execute_authorized(tool, {})
            kwargs["on_tool"]("done", tool, result)
            if outcome == "failed":
                raise RuntimeError("producer failed after writing")
            if outcome == "canceled":
                stop.set()
            yield "analysis"
    managed = storage(tmp_path)
    queued_cache = material(managed, "previous-request")
    scheduler, broker, cell = Scheduler(), ComExtractionBroker(), {}
    wb = WorkbenchService.open(tmp_path / "engine.db", launch_session="owned-engine",
        storage=managed, client_factory=Client, scheduler_factory=lambda: scheduler,
        registry_factory=lambda: WorkbenchToolRegistry(storage=managed, com_broker=broker,
            conversations=cell["wb"].conversations, output_root=tmp_path / "legacy"))
    cell["wb"] = wb
    try:
        conversation = wb.create_conversation()
        run = wb.send_message(conversation.id, "synthetic producer", idempotency_key="once")
        assert managed.snapshot()["groups"]["active"]["units"] == 0  # Lazy allocation.
        deferred = managed.collect(clear=True)
        assert deferred["pending"] and deferred["freed_files"] == 0
        assert queued_cache.path.exists()  # Queued requests without output are busy too.
        scheduler.run()
        assert scheduler.future.exception() is None
        expected = "completed" if outcome in ("retained", "missing", "subtask") else outcome
        assert wb.runs.get_run(run.request_id).status == expected
        if outcome == "missing":
            from lv_trans.workbench.events import EventType
            assert any(event.type == EventType.tool_failed.value for event in wb.runs.load_events(run.request_id))
            assert not wb.artifacts.list_for_run(run.request_id)
        groups = managed.snapshot()["groups"]
        assert groups["active"]["units"] == 0
        assert groups["retained" if outcome == "retained" else "cache"]["units"] == 1
        managed.collect(clear=True)
        assert not queued_cache.path.exists()
        assert sum(managed.snapshot()["groups"][role]["units"] for role in groups) == int(outcome == "retained")
    finally:
        wb.close(); broker.close(wait=True); managed.close()


@pytest.mark.parametrize("value", [False, 0, -1, 1.5])
def test_policy_rejects_non_integer_and_invalid_limits(value):
    with pytest.raises(ValueError):
        StoragePolicy(cache_max_bytes=value)


def test_active_capacity_is_independent_of_cache_retention_count(tmp_path):
    service = storage(tmp_path, cache_max_units=1, active_max_units=2)
    try:
        one, two = service.begin("one"), service.begin("two")
        with pytest.raises(WorkbenchError) as error:
            service.begin("third")
        assert error.value.code is WorkbenchErrorCode.storage_quota
        service.finish(one.unit_id); service.finish(two.unit_id)
    finally:
        service.close()


def test_retired_shards_allow_next_request_and_keep_reusable_cache(tmp_path):
    service = storage(tmp_path, cache_max_files=3, sweep_max_files=1,
                      workspace_max_bytes=500, active_max_bytes=560, active_max_units=2)
    warm = material(service, "warm")
    activity = service.begin_activity()
    try:
        shard = service.begin("python")
        for index in range(4):
            shard.write_text(shard.path / ("part-%d" % index), "x" * 80)
        service.finish(shard.unit_id, discard=True)
        activity.finish()

        activity = service.begin_activity()
        next_workspace = service.begin("c")
        groups = service.snapshot()["groups"]
        assert groups["deleting"]["files"] == 5
        assert groups["cache"]["files"] == 2
        assert service.collect()["freed_files"] == 0
        with pytest.raises(WorkbenchError) as error:
            next_workspace.write_text(next_workspace.path / "too-large", "x" * 230)
        assert error.value.code is WorkbenchErrorCode.storage_quota
        assert not (next_workspace.path / "too-large").exists()
        next_workspace.write_text(next_workspace.path / "report", "ok")
        with pytest.raises(WorkbenchError) as error:
            service.begin("third")
        assert error.value.code is WorkbenchErrorCode.storage_quota

        activity.finish()
        assert service.collect()["freed_files"] == 1
        assert service.snapshot()["groups"]["cache"]["files"] == 2
        assert (warm.path / "report.json").is_file()
        service.finish(next_workspace.unit_id, discard=True)
    finally:
        activity.finish()
        service.close()


def test_busy_tasks_defer_manual_policy_and_automatic_collection(tmp_path, monkeypatch):
    service = storage(tmp_path)
    cached = material(service, "previous")
    one, two = service.begin_activity(), service.begin_activity()
    released = threading.Event()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(service, "_inventory", lambda row: pytest.fail("Busy maintenance scanned a tree"))
            assert service.collect()["pending"]
            result = service.collect(clear=True)
            assert result["pending"] and result["freed_files"] == result["freed_bytes"] == 0
            snapshot = service.snapshot()
            service.update_policy(dict(cache_max_bytes=1000), snapshot["revision"])
            assert cached.path.exists()
            one.finish()
            assert service.collect()["pending"] and cached.path.exists()
            two.finish(released=released.is_set)
            assert service.collect()["pending"] and cached.path.exists()
            with pytest.raises(WorkbenchError):
                service.close()  # Logical completion is not physical idle.
        released.set()
        service.collect()
        assert not cached.path.exists()
    finally:
        one.finish(); two.finish(); released.set()
        service.close()


def test_new_task_preempts_a_running_cleanup_between_file_operations(tmp_path, monkeypatch):
    service = storage(tmp_path)
    cached = material(service, "old")
    for index in range(5):
        # Reopen only fixture material; production cache writes remain prohibited.
        (cached.path / ("extra-%d.txt" % index)).write_text("fixture", encoding="utf-8")
    deleting, allow_delete, admitted = threading.Event(), threading.Event(), threading.Event()
    real_unlink = Path.unlink
    first = [True]
    results, activities, failures = [], [], []
    def unlink(path, *args, **kwargs):
        if cached.path in path.parents and first[0]:
            first[0] = False
            deleting.set()
            assert allow_delete.wait(5)
        return real_unlink(path, *args, **kwargs)
    def collect():
        try:
            results.append(service.collect(clear=True))
        except BaseException as error:
            failures.append(error)
    def begin():
        activities.append(service.begin_activity())
        admitted.set()
    collector = threading.Thread(target=collect)
    foreground = threading.Thread(target=begin)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", unlink)
            collector.start()
            assert deleting.wait(5)
            foreground.start()
            assert service._activity_busy.wait(5)
            assert not admitted.is_set()  # One already-running disk operation must finish.
            allow_delete.set()
            assert admitted.wait(5)
            collector.join(5); foreground.join(5)
        assert not failures and not collector.is_alive() and not foreground.is_alive()
        assert results[0]["pending"] and results[0]["freed_files"] == 1
        unit = service.begin("foreground")
        unit.write_text(unit.path / "result.txt", "current")
        service.finish(unit.unit_id)
        assert cached.path.exists()
        activities[0].finish()
        service.collect()
        assert not cached.path.exists()
    finally:
        allow_delete.set()
        if collector.ident is not None:
            collector.join(5)
        if foreground.ident is not None:
            foreground.join(5)
        for activity in activities:
            activity.finish()
        service.close()


def test_last_task_release_wakes_the_idle_collector(tmp_path, monkeypatch):
    service = ManagedStorage(tmp_path / "owned", policy=StoragePolicy(sweep_max_files=1),
                             maintenance_seconds=3600)
    cached = material(service, "previous")
    activity = service.begin_activity()
    removed = threading.Event()
    real = Path.rmdir
    def rmdir(path, *args, **kwargs):
        result = real(path, *args, **kwargs)
        if path == cached.path:
            removed.set()
        return result
    try:
        service.collect(clear=True)
        assert cached.path.exists()
        with monkeypatch.context() as patch:
            patch.setattr(Path, "rmdir", rmdir)
            activity.finish()
            assert removed.wait(5)  # Both files are removed across bounded passes.
    finally:
        activity.finish()
        service.close()
