"""Declared bundle bytes and real opt-in producer capture; no real qualification."""
from dataclasses import FrozenInstanceError, replace
import hashlib
from pathlib import Path
import sqlite3
import threading

import pytest

from lv_trans.delivery.bundle_store import (
    BundleCapturePlan, BundleStorageError, BundleStorageLimits, BundleStore,
    DependencyManifest, DependencyNode,
)
from lv_trans.delivery.contracts import (
    BundleFile, CandidateBundle, DeliveryScope, FileRole, FrozenBundle,
    MaterialIdentity, Target,
)


pytestmark = pytest.mark.integration
H = "a" * 64
LIMITS = BundleStorageLimits(32, 1024 * 1024, 4 * 1024 * 1024, 256 * 1024)


def material(**values):
    fields = dict(source_snapshot_id="owned-offline-declaration",
                  source_binding_hash=H, extraction_hash=H, interface_hash=H,
                  ir_hash=H, semantic_hash=H, operation_ledger_hash=H,
                  dependency_hash=H, graph_hash=H)
    fields.update(values)
    return MaterialIdentity(**fields)


def entry(role, name, payload):
    return BundleFile(role, name, hashlib.sha256(payload).hexdigest(), len(payload))


def sample(target=Target.PYTHON):
    suffix = ".py" if target is Target.PYTHON else ".c"
    payloads = {"main" + suffix: b"x = 1\n", "deps/leaf" + suffix: b"leaf bytes",
                "helpers/readme.txt": b"helper"}
    files = [entry(FileRole.SOURCE, "main" + suffix, payloads["main" + suffix]),
             entry(FileRole.DEPENDENCY, "deps/leaf" + suffix, payloads["deps/leaf" + suffix]),
             entry(FileRole.HELPER, "helpers/readme.txt", payloads["helpers/readme.txt"])]
    root_files = ("main" + suffix, "helpers/readme.txt")
    if target is Target.C:
        payloads["main.h"] = b"int main(void);\n"
        files.append(entry(FileRole.HEADER, "main.h", payloads["main.h"]))
        root_files += ("main.h",)
    candidate = CandidateBundle(target, DeliveryScope.COMPONENT, "component",
                                material(), tuple(files))
    dependencies = DependencyManifest(target, H, ("root",), (
        DependencyNode("root", target, root_files, ("leaf",)),
        DependencyNode("leaf", target, ("deps/leaf" + suffix,)),
    ))
    return candidate, payloads, dependencies


def mutate(store, sql, arguments=()):
    """A raw external DB writer is not protected by append-only API triggers."""
    db = sqlite3.connect(str(store.path), isolation_level=None)
    try:
        triggers = list(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
        db.execute("BEGIN IMMEDIATE")
        for name, _ in triggers:
            db.execute("DROP TRIGGER " + name)
        db.execute(sql, arguments)
        for _, statement in triggers:
            db.execute(statement)
        db.execute("COMMIT")
    finally:
        db.close()


class DbProxy:
    def __init__(self, db, callback):
        self.db, self.callback, self.statements = db, callback, []

    def execute(self, sql, parameters=()):
        self.statements.append(sql)
        self.callback(sql, parameters)
        return self.db.execute(sql, parameters)

    def close(self):
        return self.db.close()


@pytest.mark.parametrize("target", [Target.PYTHON, Target.C])
def test_complete_declared_bytes_roundtrip_and_reopen(tmp_path, target):
    candidate, payloads, dependencies = sample(target)
    path = tmp_path / "bytes.db"
    with BundleStore.create(path) as store:
        frozen = store.freeze(candidate, payloads, dependencies, LIMITS)
        snapshot = store.read(frozen, LIMITS)
        assert frozen.candidate is candidate
        assert dict(snapshot.members) == payloads
        assert snapshot.dependencies.to_dict() == dependencies.to_dict()
        assert snapshot.dependency_digest == dependencies.bind(candidate)
        assert store.freeze(candidate, dict(reversed(list(payloads.items()))),
                            dependencies, LIMITS) == frozen
        assert store._db.execute("SELECT count(*) FROM bundles").fetchone()[0] == 1
        payloads["main.py" if target is Target.PYTHON else "main.c"] = b"later"
        assert snapshot.read_file(candidate.files[0].relative_path) == b"x = 1\n"
        with pytest.raises(FrozenInstanceError):
            snapshot.members = ()
    assert store.closed
    with BundleStore.open_readonly(path) as reader:
        assert reader.read(frozen, LIMITS) == snapshot
        with pytest.raises(BundleStorageError, match="store_readonly"):
            reader.freeze(candidate, dict(snapshot.members), dependencies, LIMITS)
    with pytest.raises(BundleStorageError):
        reader.read(frozen, LIMITS)


def test_full_candidate_identity_not_only_old_bundle_hash(tmp_path):
    candidate, payloads, dependencies = sample()
    variants = [candidate, replace(candidate, component_id="other"),
                replace(candidate, scope=DeliveryScope.PROJECT),
                replace(candidate, material=replace(candidate.material, graph_hash="b" * 64))]
    assert len({c.bundle_hash for c in variants}) == 1
    with BundleStore.create(tmp_path / "bytes.db") as store:
        frozen = [store.freeze(c, payloads, dependencies, LIMITS) for c in variants]
        assert len({f.storage_ref for f in frozen}) == 4
        wrong = FrozenBundle(variants[1], frozen[0].storage_ref)
        with pytest.raises(BundleStorageError, match="manifest_binding"):
            store.read(wrong, LIMITS)


@pytest.mark.parametrize("fault", ["missing", "extra", "mutable", "wrong_hash", "wrong_size"])
def test_exact_payload_coverage_and_bytes_fail_before_commit(tmp_path, fault):
    candidate, payloads, dependencies = sample()
    name = candidate.files[0].relative_path
    if fault == "missing":
        del payloads[name]
    elif fault == "extra":
        payloads["extra.py"] = b"extra"
    elif fault == "mutable":
        payloads[name] = bytearray(payloads[name])
    elif fault == "wrong_hash":
        payloads[name] = b"y = 1\n"
    else:
        payloads[name] += b"extra"
    with BundleStore.create(tmp_path / "bytes.db") as store:
        with pytest.raises(BundleStorageError):
            store.freeze(candidate, payloads, dependencies, LIMITS)
        assert store._db.execute("SELECT count(*) FROM bundles").fetchone()[0] == 0


@pytest.mark.parametrize("fault", ["missing_file", "extra_file", "duplicate_file", "material"])
def test_declared_dependencies_bind_exact_files_and_original_material(tmp_path, fault):
    candidate, payloads, dependencies = sample()
    root, leaf = dependencies.nodes
    if fault == "missing_file":
        root = replace(root, files=("main.py",))
    elif fault == "extra_file":
        root = replace(root, files=root.files + ("ghost.py",))
    elif fault == "duplicate_file":
        root = replace(root, files=root.files + leaf.files)
    else:
        dependencies = replace(dependencies, source_dependency_hash="b" * 64)
    dependencies = replace(dependencies, nodes=(root, leaf))
    with BundleStore.create(tmp_path / "bytes.db") as store:
        with pytest.raises(BundleStorageError):
            store.freeze(candidate, payloads, dependencies, LIMITS)
        assert store._db.execute("SELECT count(*) FROM bundles").fetchone()[0] == 0


@pytest.mark.parametrize("fault", ["unknown", "unreachable", "duplicate", "target"])
def test_dependency_reference_and_alias_rejection(fault):
    _, _, deps = sample()
    root, leaf = deps.nodes
    with pytest.raises(BundleStorageError):
        if fault == "unknown":
            replace(deps, nodes=(replace(root, requires=("missing",)), leaf))
        elif fault == "unreachable":
            replace(deps, nodes=(replace(root, requires=()), leaf))
        elif fault == "duplicate":
            replace(deps, nodes=(root, replace(leaf, node_id="ROOT")))
        else:
            replace(deps, nodes=(root, replace(leaf, target=Target.C)))


def test_declared_cycles_and_identity_changes_do_not_grant_qualification(tmp_path):
    candidate, payloads, deps = sample()
    root, leaf = deps.nodes
    cyclic = replace(deps, nodes=(root, replace(leaf, requires=("root",))))
    assert cyclic.bind(candidate) != deps.bind(candidate)
    with BundleStore.create(tmp_path / "bytes.db") as store:
        plain = store.freeze(candidate, payloads, deps, LIMITS)
        cycle = store.freeze(candidate, payloads, cyclic, LIMITS)
        assert plain != cycle and plain.candidate == cycle.candidate
        assert not hasattr(store.read(cycle, LIMITS), "published")
        assert not hasattr(cycle, "receipt_id")


@pytest.mark.parametrize("field", [
    "max_files", "max_file_bytes", "max_total_bytes", "max_manifest_bytes",
])
def test_explicit_limits_reject_without_partial_rows(tmp_path, field):
    candidate, payloads, deps = sample()
    limits = replace(LIMITS, **{field: 1})
    with BundleStore.create(tmp_path / "bytes.db") as store:
        with pytest.raises(BundleStorageError):
            store.freeze(candidate, payloads, deps, limits)
        assert store._db.execute("SELECT count(*) FROM bundles").fetchone()[0] == 0


@pytest.mark.parametrize("value", [True, 0, -1, 1.5, None])
def test_limits_are_positive_exact_integers(value):
    with pytest.raises(BundleStorageError, match="invalid_limits"):
        replace(LIMITS, max_total_bytes=value)


@pytest.mark.parametrize("sql,arguments", [
    ("UPDATE members SET payload=? WHERE path='main.py'", (b"corrupted",)),
    ("DELETE FROM members WHERE path='deps/leaf.py'", ()),
    ("INSERT INTO members SELECT identity,'extra.txt',X'00' FROM bundles", ()),
    ("UPDATE bundles SET manifest=X'00'", ()),
])
def test_raw_storage_corruption_is_not_accepted(tmp_path, sql, arguments):
    candidate, payloads, deps = sample()
    with BundleStore.create(tmp_path / "bytes.db") as store:
        frozen = store.freeze(candidate, payloads, deps, LIMITS)
        with pytest.raises(sqlite3.IntegrityError, match="append_only"):
            store._db.execute("UPDATE members SET payload=X'00'")
        mutate(store, sql, arguments)
        with pytest.raises(BundleStorageError):
            store.read(frozen, LIMITS)


@pytest.mark.parametrize("sql,arguments", [
    ("UPDATE members SET payload=zeroblob(2000000) WHERE path='main.py'", ()),
    ("UPDATE members SET payload=? WHERE path='main.py'", ("not a blob",)),
    ("INSERT INTO members SELECT identity,?,X'00' FROM bundles", ("x" * 3000,)),
])
def test_member_limits_and_types_checked_before_fetching_blob(tmp_path, sql, arguments):
    candidate, payloads, deps = sample()
    with BundleStore.create(tmp_path / "bytes.db") as store:
        frozen = store.freeze(candidate, payloads, deps, LIMITS)
        mutate(store, sql, arguments)
        proxy = DbProxy(store._db, lambda *_: None)
        store._db = proxy
        with pytest.raises(BundleStorageError, match="payload_limit"):
            store.read(frozen, LIMITS)
        assert not any(q.startswith("SELECT path,payload") for q in proxy.statements)


@pytest.mark.parametrize("point", ["member", "commit", "cancel"])
def test_transaction_fault_and_cancel_preserve_original_and_rollback(tmp_path, point):
    candidate, payloads, deps = sample()
    original = KeyboardInterrupt("owned cancellation") if point == "cancel" else RuntimeError(point)
    calls = [0]
    def fault(sql, parameters):
        if ((point == "member" and sql.startswith("INSERT INTO members"))
                or (point == "commit" and sql == "COMMIT")):
            raise original
    def checkpoint():
        calls[0] += 1
        if point == "cancel" and calls[0] == 3:
            raise original
    with BundleStore.create(tmp_path / "bytes.db") as store:
        store._db = DbProxy(store._db, fault)
        with pytest.raises(BaseException) as raised:
            store.freeze(candidate, payloads, deps, LIMITS, checkpoint=checkpoint)
        assert raised.value is original
        assert store.cleanup_error is None
        assert store._db.execute("SELECT count(*) FROM bundles").fetchone()[0] == 0
        assert store._db.execute("SELECT count(*) FROM members").fetchone()[0] == 0


def test_post_commit_refusal_is_not_relabelled_as_rollback(tmp_path, monkeypatch):
    candidate, payloads, deps = sample()
    with BundleStore.create(tmp_path / "bytes.db") as store:
        check = store._check_file
        calls = [0]
        def changed(**kwargs):
            calls[0] += 1
            if calls[0] == 3:
                raise BundleStorageError("post_commit_refused")
            return check(**kwargs)
        monkeypatch.setattr(store, "_check_file", changed)
        with pytest.raises(BundleStorageError, match="post_commit_refused"):
            store.freeze(candidate, payloads, deps, LIMITS)
        assert store._db.execute("SELECT count(*) FROM bundles").fetchone()[0] == 1
        assert store.cleanup_error is None and not store._broken


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_sidecars_rejected_before_new_create_and_readonly_open(tmp_path, suffix):
    path = tmp_path / "bytes.db"
    sidecar = Path(str(path) + suffix)
    sidecar.write_bytes(b"owned incomplete marker, not a qualified journal")
    with pytest.raises(BundleStorageError, match="store_sidecar"):
        BundleStore.create(path)
    assert not path.exists()
    sidecar.unlink()
    with BundleStore.create(path):
        pass
    original = path.read_bytes()
    sidecar.write_bytes(b"owned marker")
    with pytest.raises(BundleStorageError, match="store_sidecar"):
        BundleStore.open_readonly(path)
    assert path.read_bytes() == original


def test_current_schema_unknown_object_and_changed_reference_fail_closed(tmp_path):
    candidate, payloads, deps = sample()
    with BundleStore.create(tmp_path / "bytes.db") as store:
        frozen = store.freeze(candidate, payloads, deps, LIMITS)
        store._db.execute("CREATE TABLE sqliteXextra (value BLOB)")
        with pytest.raises(BundleStorageError, match="store_schema"):
            store.read(frozen, LIMITS)
    with pytest.raises(FileExistsError):
        BundleStore.create(tmp_path / "bytes.db")


def test_construction_failure_closes_both_preserves_original(tmp_path, monkeypatch):
    import lv_trans.delivery.bundle_store as module
    primary, cleanup = RuntimeError("construct"), RuntimeError("close")
    anchors = []
    original_open = Path.open
    def capture_open(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        if path == tmp_path / "bytes.db":
            anchors.append(handle)
        return handle
    class BadDb:
        def execute(self, *_):
            raise primary
        def close(self):
            raise cleanup
    monkeypatch.setattr(Path, "open", capture_open)
    monkeypatch.setattr(module.sqlite3, "connect", lambda *a, **k: BadDb())
    with pytest.raises(RuntimeError) as raised:
        BundleStore.create(tmp_path / "bytes.db")
    assert raised.value is primary and primary.bundle_cleanup_errors == (cleanup,)
    assert len(anchors) == 1 and anchors[0].closed


def test_context_close_failure_does_not_replace_body_error(tmp_path):
    original, cleanup = RuntimeError("body"), RuntimeError("close")
    store = BundleStore.create(tmp_path / "bytes.db")
    db = store._db
    class CloseFailure:
        def close(self):
            db.close()
            raise cleanup
    store._db = CloseFailure()
    with pytest.raises(RuntimeError) as raised:
        with store:
            raise original
    assert raised.value is original and store._anchor.closed and not store.closed
    with pytest.raises(BundleStorageError, match="close_failed"):
        store.close()


def test_concurrent_same_content_is_one_bundle(tmp_path):
    candidate, payloads, deps = sample()
    results, errors = [], []
    with BundleStore.create(tmp_path / "bytes.db") as store:
        def call():
            try:
                results.append(store.freeze(candidate, payloads, deps, LIMITS))
            except BaseException as error:
                errors.append(error)
        threads = [threading.Thread(target=call) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()
        assert not errors and len(results) == 3 and len(set(results)) == 1
        assert store._db.execute("SELECT count(*) FROM bundles").fetchone()[0] == 1


def test_read_snapshot_and_cooperative_writer_busy_are_explicit(tmp_path):
    candidate, payloads, deps = sample()
    other = replace(candidate, component_id="other")
    began, finished = threading.Event(), threading.Event()
    errors = []
    with BundleStore.create(tmp_path / "bytes.db") as writer:
        frozen = writer.freeze(candidate, payloads, deps, LIMITS)
        with BundleStore.open_readonly(writer.path) as reader:
            def concurrent():
                assert began.wait(5)
                try:
                    writer.freeze(other, payloads, deps, LIMITS)
                except BaseException as error:
                    errors.append(error)
                finally:
                    finished.set()
            thread = threading.Thread(target=concurrent)
            def pause(sql, parameters):
                if sql.startswith("SELECT manifest FROM"):
                    began.set()
                    assert finished.wait(5)
            reader._db = DbProxy(reader._db, pause)
            thread.start()
            snapshot = reader.read(frozen, LIMITS)
            thread.join(5)
            assert not thread.is_alive()
            assert dict(snapshot.members) == payloads
            assert len(errors) == 1 and isinstance(errors[0], sqlite3.OperationalError)
            assert "locked" in str(errors[0]).lower()
        assert writer._db.execute("SELECT count(*) FROM bundles").fetchone()[0] == 1


def make_plan(vi, target):
    names = ("main.py",) if target is Target.PYTHON else ("main.c", "main.h")
    deps = DependencyManifest(target, H, ("root",),
                              (DependencyNode("root", target, names),))
    return BundleCapturePlan(str(vi), target, DeliveryScope.VI, "owned-component",
                             material(), deps, names[0],
                             names[1] if target is Target.C else None)


def pipeline_with_capture(tmp_path, targets):
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.ai.service import resolve_ai_runtime
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    vi = tmp_path / "main.vi"
    vi.write_bytes(b"owned offline placeholder; no VI qualification")
    store = BundleStore.create(tmp_path / "bytes.db")
    runtime = resolve_ai_runtime(AiClient(AiConfig()), use_ai=False)
    app = compose_conversion(ai_runtime=runtime, bundle_store=store,
                             bundle_plans=tuple(make_plan(vi, target) for target in targets),
                             bundle_limits=LIMITS)
    pipeline = SingleVIPipeline(output_dir=tmp_path / "out", ai_runtime=runtime,
                                conversion_application=app, use_llm_codegen=False)
    return vi, store, app, pipeline


@pytest.mark.parametrize("targets", [
    (Target.PYTHON,), (Target.C,), (Target.PYTHON, Target.C),
])
def test_real_single_final_generated_bytes_enter_and_leave_concrete_store(tmp_path, targets):
    from lv_trans.contracts.targets import TargetLanguage
    vi, store, app, pipeline = pipeline_with_capture(tmp_path, targets)
    try:
        if targets == (Target.C,):
            result = pipeline.run_target(vi, TargetLanguage.C, pseudo="x = 1",
                                         subvi_info="", export_ir=False)
        else:
            result = pipeline.run(vi, pseudo="x = 1", subvi_info="", export_ir=False,
                                  emit_c=Target.C in targets)
        assert not result.errors, result.errors
        assert len(app.bundle_snapshots) == len(targets)
        assert not app.bundle_capture_unavailable
        for snapshot in app.bundle_snapshots:
            target = snapshot.frozen.candidate.target.value
            artifact = result.validation["artifacts"][target]
            source_name = "main.py" if target == "python" else "main.c"
            assert snapshot.read_file(source_name) == Path(artifact["source_file"]).read_bytes()
            if target == "c":
                assert snapshot.read_file("main.h") == Path(artifact["header_file"]).read_bytes()
            assert snapshot == store.read(snapshot.frozen, LIMITS)
        assert not hasattr(result, "published_bundle")
        assert app.child().bundle_snapshots is app.bundle_snapshots
        assert app.child().bundle_store is store
    finally:
        store.close()


def test_real_single_capture_uses_final_exec_fix_and_retains_legacy_result(tmp_path, monkeypatch):
    import lv_trans.pipeline.single_vi as single
    vi, store, app, pipeline = pipeline_with_capture(tmp_path, (Target.PYTHON,))
    calls = []
    def controlled_exec(*a, **k):
        calls.append(1)
        return {"run_ok": len(calls) == 2, "error": "" if len(calls) == 2 else "owned repair"}
    monkeypatch.setattr(single, "exec_python_file", controlled_exec)
    monkeypatch.setattr(single, "try_auto_fix", lambda source, result: source + "\n# final owned repair\n")
    try:
        result = pipeline.run(vi, pseudo="x = 1", subvi_info="", export_ir=False, run_exec=True)
        assert not result.errors and len(calls) == 2
        snapshot = app.bundle_snapshots[0]
        assert snapshot.read_file("main.py") == Path(result.source_file).read_bytes()
        assert snapshot.read_file("main.py").endswith(b"# final owned repair\n")
        assert result.validation["artifacts"]["python"]["post_gate_repair"] is True
    finally:
        store.close()


def test_unconfigured_capture_does_not_read_store_or_change_public_fields(tmp_path, monkeypatch):
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    def forbidden(*args, **kwargs):
        raise AssertionError("default conversion must not open the blob store")
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    result_pipeline = SingleVIPipeline(output_dir=tmp_path / "out",
                                      ai_client=AiClient(AiConfig()), use_ai=False)
    vi = tmp_path / "main.vi"
    vi.write_bytes(b"owned placeholder")
    result = result_pipeline.run(vi, pseudo="x = 1", subvi_info="", export_ir=False)
    assert not result.errors
    assert result_pipeline._application.bundle_store is None
    assert result_pipeline._application.bundle_snapshots == ()
    assert set(vars(result)) == {"vi_path", "vi_name", "ast_ops", "subvi_deps", "source_file",
                                "validation", "steps", "errors", "warnings", "registration_facts"}


def test_oversized_manifest_rejected_before_fetch(tmp_path):
    candidate, payloads, deps = sample()
    with BundleStore.create(tmp_path / "bytes.db") as store:
        frozen = store.freeze(candidate, payloads, deps, LIMITS)
        proxy = DbProxy(store._db, lambda *_: None)
        store._db = proxy
        with pytest.raises(BundleStorageError, match="manifest_limit_or_type"):
            store.read(frozen, replace(LIMITS, max_manifest_bytes=1))
        assert not any(q.startswith("SELECT manifest FROM") for q in proxy.statements)


def test_rollback_failure_preserves_primary_and_quarantines_store(tmp_path):
    candidate, payloads, deps = sample()
    primary, cleanup = RuntimeError("owned insert"), RuntimeError("owned rollback")
    with BundleStore.create(tmp_path / "bytes.db") as store:
        real = store._db
        def fault(sql, parameters):
            if sql.startswith("INSERT INTO members"):
                raise primary
            if sql == "ROLLBACK":
                raise cleanup
        store._db = DbProxy(real, fault)
        with pytest.raises(RuntimeError) as raised:
            store.freeze(candidate, payloads, deps, LIMITS)
        assert raised.value is primary and store.cleanup_error is cleanup
        assert store._broken
        with pytest.raises(BundleStorageError, match="store_unavailable_or_changed"):
            store.read(FrozenBundle(candidate, "bundle-bytes-v1:" + H), LIMITS)


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_sidecar_added_to_active_store_refuses_before_transaction(tmp_path, suffix):
    candidate, payloads, deps = sample()
    with BundleStore.create(tmp_path / "bytes.db") as store:
        frozen = store.freeze(candidate, payloads, deps, LIMITS)
        marker = Path(str(store.path) + suffix)
        marker.write_bytes(b"unknown owned marker")
        try:
            with pytest.raises(BundleStorageError, match="store_sidecar"):
                store.read(frozen, LIMITS)
        finally:
            marker.unlink()
        assert store.read(frozen, LIMITS).frozen == frozen


def test_unknown_schema_version_and_invalid_storage_reference(tmp_path):
    candidate, payloads, deps = sample()
    with BundleStore.create(tmp_path / "bytes.db") as store:
        frozen = store.freeze(candidate, payloads, deps, LIMITS)
        with pytest.raises(BundleStorageError, match="invalid_frozen_reference"):
            store.read(FrozenBundle(candidate, "../other.db"), LIMITS)
        store._db.execute("PRAGMA user_version=2")
        with pytest.raises(BundleStorageError, match="store_schema"):
            store.read(frozen, LIMITS)
    with pytest.raises(BundleStorageError, match="store_schema"):
        BundleStore.open_readonly(tmp_path / "bytes.db")


def test_opted_in_storage_failure_does_not_rerun_real_codegen(tmp_path, monkeypatch):
    import lv_trans.pipeline.single_vi as single
    vi, store, app, pipeline = pipeline_with_capture(tmp_path, (Target.PYTHON,))
    calls = []
    generate = single.generate_from_ir
    def counted(*args, **kwargs):
        calls.append(1)
        return generate(*args, **kwargs)
    monkeypatch.setattr(single, "generate_from_ir", counted)
    primary = RuntimeError("owned storage fault")
    def fail(sql, parameters):
        if sql.startswith("INSERT INTO members"):
            raise primary
    store._db = DbProxy(store._db, fail)
    try:
        with pytest.raises(RuntimeError) as raised:
            pipeline.run(vi, pseudo="x = 1", subvi_info="", export_ir=False)
        assert raised.value is primary
        assert len(calls) == 1 and not app.bundle_snapshots
        assert store._db.execute("SELECT count(*) FROM bundles").fetchone()[0] == 0
    finally:
        store.close()


def test_actual_child_uses_shared_capture_and_unmatched_plan_is_explicit(tmp_path):
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    vi, store, root, pipeline = pipeline_with_capture(tmp_path, (Target.PYTHON,))
    child = root.child()
    pipeline.bind_conversion_application(child)
    try:
        result = pipeline.run(vi, pseudo="x = 1", subvi_info="", export_ir=False)
        assert not result.errors and len(root.bundle_snapshots) == 1
        assert root.bundle_snapshots is child.bundle_snapshots
        other = tmp_path / "other.vi"
        other.write_bytes(b"owned placeholder without declared bundle materials")
        result2 = pipeline.run(other, pseudo="x = 1", subvi_info="", export_ir=False)
        assert not result2.errors and len(root.bundle_snapshots) == 1
        assert (str(other), "plan_unavailable") in root.bundle_capture_unavailable
        assert store._db.execute("SELECT count(*) FROM bundles").fetchone()[0] == 1
    finally:
        store.close()


def test_capture_cancellation_after_commit_returns_no_authority_or_snapshot(tmp_path, monkeypatch):
    from lv_trans.application.context import AdmissionRejected
    vi, store, app, pipeline = pipeline_with_capture(tmp_path, (Target.PYTHON,))
    read = store.read
    def late(frozen, limits):
        snapshot = read(frozen, limits)
        app.context.cancel()
        return snapshot
    monkeypatch.setattr(store, "read", late)
    try:
        with pytest.raises(AdmissionRejected):
            pipeline.run(vi, pseudo="x = 1", subvi_info="", export_ir=False)
        assert not app.bundle_snapshots
        # A committed internal orphan is not a publication or a rollback success.
        assert store._db.execute("SELECT count(*) FROM bundles").fetchone()[0] == 1
    finally:
        store.close()
