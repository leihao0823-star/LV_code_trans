import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from lv_trans.workbench.errors import WorkbenchError, WorkbenchErrorCode
from lv_trans.workbench.locking import SingleInstanceLock
from lv_trans.workbench.store import WorkbenchStore

TABLES = (
    "schema_migrations",
    "conversations",
    "conversation_state",
    "messages",
    "runs",
    "run_events",
    "approvals",
    "artifacts",
    "settings_metadata",
    "import_records",
)


@pytest.fixture
def store(tmp_path):
    workbench = WorkbenchStore(tmp_path / "workbench.db")
    yield workbench
    workbench.close()


def test_open_creates_schema_v1_with_all_tables(store):
    assert store.schema_versions() == [1, 2]

    def _tables(connection):
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        return {row[0] for row in rows}

    names = store.execute(_tables)
    for table in TABLES:
        assert table in names


def test_reopen_is_idempotent(tmp_path):
    db_path = tmp_path / "workbench.db"
    first = WorkbenchStore(db_path)
    first.close()
    second = WorkbenchStore(db_path)
    try:
        assert second.schema_versions() == [1, 2]
        rows = second.execute(
            lambda connection: connection.execute(
                "SELECT COUNT(*) FROM schema_migrations"
            ).fetchone()[0]
        )
        assert rows == 2
    finally:
        second.close()


def test_existing_v1_database_upgrades_without_rewriting_checksum(tmp_path):
    from lv_trans.workbench.store import MIGRATIONS
    path = tmp_path / "v1.db"
    connection = sqlite3.connect(str(path))
    version, statements, checksum = MIGRATIONS[0]
    connection.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, checksum TEXT NOT NULL)")
    for statement in statements:
        connection.execute(statement)
    connection.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (version, "original", checksum))
    connection.execute("INSERT INTO conversations(id,title,created_at,updated_at,revision) VALUES('legacy','v1','now','now',1)")
    connection.execute("INSERT INTO conversation_state(conversation_id,draft_json,attachment_refs_json,vi_permission_mode,approved_vi_paths_json,approved_vi_folders_json,legacy_extras_json) VALUES('legacy','{}','[]','ask','[]','[]','{}')")
    connection.commit()
    connection.close()
    upgraded = WorkbenchStore(path)
    try:
        assert upgraded.schema_versions() == [1, 2]
        assert upgraded.execute(lambda conn: conn.execute("SELECT checksum,applied_at FROM schema_migrations WHERE version=1").fetchone()) == (checksum, "original")
        assert upgraded.execute(lambda conn: conn.execute("SELECT agent_mode FROM conversation_state WHERE conversation_id='legacy'").fetchone()[0]) == "auto"
        assert upgraded.execute(lambda conn: conn.execute("SELECT count(*) FROM run_acceptances").fetchone()[0]) == 0
    finally:
        upgraded.close()


def test_v2_migration_failure_rolls_back_entire_append(tmp_path, monkeypatch):
    from lv_trans.workbench import store as module
    path = tmp_path / "rollback.db"
    monkeypatch.setattr(module, "MIGRATIONS", module.MIGRATIONS[:1])
    first = WorkbenchStore(path)
    first.close()
    broken = (2, ("ALTER TABLE conversation_state ADD COLUMN agent_mode TEXT DEFAULT 'auto'", "NOT VALID SQL"), "broken")
    monkeypatch.setattr(module, "MIGRATIONS", module.MIGRATIONS + (broken,))
    with pytest.raises(sqlite3.OperationalError):
        WorkbenchStore(path)
    connection = sqlite3.connect(str(path))
    try:
        assert [row[0] for row in connection.execute("SELECT version FROM schema_migrations")] == [1]
        assert "agent_mode" not in {row[1] for row in connection.execute("PRAGMA table_info(conversation_state)")}
    finally:
        connection.close()


def test_pragmas_are_enforced(store):
    journal = store.execute(
        lambda connection: connection.execute("PRAGMA journal_mode").fetchone()[0]
    )
    synchronous = store.execute(
        lambda connection: connection.execute("PRAGMA synchronous").fetchone()[0]
    )
    foreign_keys = store.execute(
        lambda connection: connection.execute("PRAGMA foreign_keys").fetchone()[0]
    )
    busy_timeout = store.execute(
        lambda connection: connection.execute("PRAGMA busy_timeout").fetchone()[0]
    )
    assert journal == "wal"
    assert synchronous == 2  # FULL
    assert foreign_keys == 1
    assert busy_timeout >= 1000


def test_future_schema_is_rejected(store, tmp_path):
    store.execute(
        lambda connection: connection.execute(
            "INSERT INTO schema_migrations (version, applied_at, checksum)"
            " VALUES (99, '2026-01-01T00:00:00+00:00', 'x')"
        )
    )
    store.close()
    with pytest.raises(WorkbenchError) as error:
        WorkbenchStore(tmp_path / "workbench.db")
    assert error.value.code == WorkbenchErrorCode.db_schema_future


def test_checksum_mismatch_is_rejected(store, tmp_path):
    store.execute(
        lambda connection: connection.execute(
            "UPDATE schema_migrations SET checksum = 'tampered' WHERE version = 1"
        )
    )
    store.close()
    with pytest.raises(WorkbenchError) as error:
        WorkbenchStore(tmp_path / "workbench.db")
    assert error.value.code == WorkbenchErrorCode.schema_checksum_mismatch


def test_operations_run_on_dedicated_executor_thread(store):
    thread_name = store.execute(
        lambda connection: threading.current_thread().name
    )
    assert thread_name == "workbench-store"


def test_foreign_keys_are_enforced(store):
    def _insert(connection):
        connection.execute(
            "INSERT INTO messages (id, conversation_id, request_id, ordinal,"
            " role, kind, payload_version, payload_json)"
            " VALUES ('m1', 'missing', NULL, 1, 'user', 'message', 1, '{}')"
        )

    with pytest.raises(sqlite3.IntegrityError):
        store.execute(_insert)


def test_concurrent_create_conversations_is_exact(tmp_path, store):
    from lv_trans.workbench.conversations import ConversationRepository

    repository = ConversationRepository(store)
    barrier = threading.Barrier(8)
    errors = []

    def _worker(index):
        barrier.wait()
        for _ in range(200):
            try:
                repository.create("并发会话 {}".format(index))
            except BaseException as error:  # pragma: no cover - failure path
                errors.append(error)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
    total = store.execute(
        lambda connection: connection.execute(
            "SELECT COUNT(*) FROM conversations"
        ).fetchone()[0]
    )
    assert total == 8 * 200


def test_closed_store_rejects_operations(tmp_path):
    workbench = WorkbenchStore(tmp_path / "workbench.db")
    workbench.close()
    with pytest.raises(WorkbenchError) as error:
        workbench.schema_versions()
    assert error.value.code == WorkbenchErrorCode.store_closed


# -- single instance lock ------------------------------------------------------


def test_lock_acquire_release_and_second_handle(tmp_path):
    lock_path = tmp_path / "workbench.lock"
    first = SingleInstanceLock(lock_path)
    second = SingleInstanceLock(lock_path)
    assert first.acquire() is True
    assert second.acquire() is False
    first.release()
    assert second.acquire() is True
    second.release()


def test_lock_require_raises_when_not_held(tmp_path):
    lock = SingleInstanceLock(tmp_path / "workbench.lock")
    with pytest.raises(WorkbenchError) as error:
        lock.require("测试动作")
    assert error.value.code == WorkbenchErrorCode.instance_locked


def test_lock_context_manager(tmp_path):
    lock_path = tmp_path / "workbench.lock"
    with SingleInstanceLock(lock_path):
        other = SingleInstanceLock(lock_path)
        assert other.acquire() is False
    assert SingleInstanceLock(lock_path).acquire() is True


def test_lock_is_released_when_owner_process_dies(tmp_path):
    lock_path = tmp_path / "workbench.lock"
    child_code = (
        "import os, sys, time\n"
        "path = sys.argv[1]\n"
        "handle = open(path, 'a+b')\n"
        "os.lseek(handle.fileno(), 0, os.SEEK_SET)\n"
        "import msvcrt\n"
        "msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)\n"
        "print('locked', flush=True)\n"
        "time.sleep(60)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", child_code, str(lock_path)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "locked"
        parent_view = SingleInstanceLock(lock_path)
        assert parent_view.acquire() is False  # 子进程持有期间不可获取
    finally:
        process.kill()
        process.wait(timeout=30)
    survivor = SingleInstanceLock(lock_path)
    # Windows may signal the process handle before asynchronous file-object
    # cleanup releases its byte lock. Wait only for the real OS lock: no PID
    # takeover, lock-file deletion or weakening of the live-owner assertion.
    deadline = time.monotonic() + 2.0
    acquired = survivor.acquire()
    while not acquired and time.monotonic() < deadline:
        time.sleep(0.01)
        acquired = survivor.acquire()
    try:
        assert acquired is True  # 进程死亡后 OS 必须在有界时间内自动释放
    finally:
        survivor.release()
        process.stdout.close()


def _owned_recovery_store(tmp_path):
    from lv_trans.workbench.recovery import MaintenanceFence, RecoveryLimits
    fence = MaintenanceFence(tmp_path / "maintenance.json")
    store = WorkbenchStore(tmp_path / "workbench.db", maintenance=fence)
    return store, fence, RecoveryLimits(8 * 1024 * 1024, 10000, 5.0)


def _owned_recovery_run(store):
    from lv_trans.workbench.conversations import ConversationRepository
    from lv_trans.workbench.models import CreateRunInput
    from lv_trans.workbench.runs import RunRepository
    conversation = ConversationRepository(store).create("owned recovery fixture")
    record = RunRepository(store).create_run(CreateRunInput(
        conversation_id=conversation.id, idempotency_key="owned", request_digest="owned")).record
    return record.request_id


@pytest.mark.parametrize("target", ["python", "c"])
def test_original_store_snapshot_binds_task_plan_and_creates_only_closed_candidate(tmp_path, target):
    import hashlib
    import json
    from lv_trans.application.task_plan import PlanStep, TaskPlan
    from lv_trans.workbench.recovery import capture_store, assess_candidate, diagnose_database
    store, fence, limits = _owned_recovery_store(tmp_path)
    try:
        request_id = _owned_recovery_run(store)
        digest = "a" * 64
        plan = TaskPlan("owned-plan", request_id, (("source", digest),), digest,
                        (("guide", digest),), digest,
                        (PlanStep("generate", "generate", target, ("source",),
                                  permissions=("generate_" + target,)),))
        snapshot = capture_store(store, fence, tmp_path / "snapshot", limits=limits, task_plan=plan)
        assert TaskPlan.from_json((snapshot.folder / "task-plan.json").read_text(encoding="utf-8")) == plan
        manifest = json.loads((snapshot.folder / "manifest.json").read_bytes())
        assert manifest["files"]["task-plan.json"] == hashlib.sha256(plan.to_json().encode()).hexdigest()
        assert manifest["observation"]["event_tips"] == [[request_id, 1]]
        with pytest.raises(WorkbenchError) as blocked:
            store.execute(lambda connection: pytest.fail("ordinary callback entered fence"))
        assert blocked.value.code is WorkbenchErrorCode.migration_recovery_pending
        with pytest.raises(WorkbenchError):
            store.transaction(lambda connection: pytest.fail("transaction entered fence"))
        candidate = assess_candidate(store, snapshot, tmp_path / "candidate.sqlite", limits=limits)
        assert candidate.status == "candidate_ready" and candidate.candidate_file
        assert candidate.resume_allowed is False and candidate.export_allowed is False
        assert "independent_authority_log_missing" in candidate.blockers
        assert diagnose_database(candidate.candidate_file, limits=limits)["logical_sha256"] == manifest["observation"]["logical_sha256"]
        assert fence.state_path.is_file()
    finally:
        store.close()


@pytest.mark.parametrize("fact", ["new_run", "cancel"])
def test_recovery_original_store_preserves_new_run_and_cancel_facts(tmp_path, fact):
    from lv_trans.workbench.recovery import capture_store, assess_candidate
    from lv_trans.workbench.runs import RunRepository
    from lv_trans.workbench.events import EventType
    from lv_trans.workbench.models import RunStatus
    store, fence, limits = _owned_recovery_store(tmp_path)
    outsider = None
    try:
        request_id = _owned_recovery_run(store)
        snapshot = capture_store(store, fence, tmp_path / "snapshot", limits=limits)
        # This explicitly models a legacy writer that has not opted into the fence.
        outsider = WorkbenchStore(tmp_path / "workbench.db")
        if fact == "new_run":
            _owned_recovery_run(outsider)
        else:
            runs = RunRepository(outsider)
            runs.append_events(request_id, [(EventType.run_cancel_requested, {"request_id": request_id})])
            runs.set_status(request_id, RunStatus.canceling)
            runs.set_status(request_id, RunStatus.canceled)
        before = outsider.execute(lambda conn: (conn.execute("SELECT count(*) FROM runs").fetchone()[0],
                                                conn.execute("SELECT count(*) FROM run_events").fetchone()[0]))
        result = assess_candidate(store, snapshot, tmp_path / "candidate.sqlite", limits=limits)
        assert result.status == "recovery_pending" and "new_facts_or_state" in result.blockers
        assert not (tmp_path / "candidate.sqlite").exists() and not result.resume_allowed and not result.export_allowed
        assert outsider.execute(lambda conn: (conn.execute("SELECT count(*) FROM runs").fetchone()[0],
                                              conn.execute("SELECT count(*) FROM run_events").fetchone()[0])) == before
        if fact == "cancel":
            assert RunRepository(outsider).get_run(request_id).projection["cancel_requested"] is True
        assert fence.state_path.exists()
    finally:
        if outsider is not None:
            outsider.close()
        store.close()


@pytest.mark.parametrize("version", [1, 2])
def test_recovery_diagnostic_reads_original_schema_without_migration(tmp_path, version):
    import hashlib
    from lv_trans.workbench.recovery import diagnose_database, RecoveryLimits
    from lv_trans.workbench.store import MIGRATIONS
    path = tmp_path / "frozen.sqlite"
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, checksum TEXT NOT NULL)")
        for number, statements, checksum in MIGRATIONS[:version]:
            for statement in statements:
                connection.execute(statement)
            connection.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (number, "owned", checksum))
        connection.commit()
    finally:
        connection.close()
    before = path.read_bytes()
    observed = diagnose_database(path, limits=RecoveryLimits(1024 * 1024, 1000, 5.0))
    assert observed["schema_versions"] == list(range(1, version + 1))
    assert observed["database_sha256"] == hashlib.sha256(before).hexdigest()
    assert path.read_bytes() == before
    assert not any(tmp_path.glob("frozen.sqlite-*"))


@pytest.mark.parametrize("damage", ["future", "huge_version", "checksum", "schema", "sqlite_prefix", "migration_view", "corrupt", "wal"])
def test_recovery_diagnostic_fails_closed_without_touching_unknown_database(tmp_path, damage):
    from lv_trans.workbench.recovery import diagnose_database, RecoveryLimits
    path = tmp_path / "frozen.sqlite"
    original = WorkbenchStore(path)
    original.close()
    if damage in ("future", "huge_version", "checksum", "schema", "sqlite_prefix", "migration_view"):
        connection = sqlite3.connect(str(path))
        try:
            if damage == "future":
                connection.execute("INSERT INTO schema_migrations VALUES(99,'owned','unknown')")
            elif damage == "huge_version":
                connection.execute("INSERT INTO schema_migrations VALUES(9223372036854775807,'owned','unknown')")
            elif damage == "checksum":
                connection.execute("UPDATE schema_migrations SET checksum='tampered' WHERE version=1")
            elif damage == "sqlite_prefix":
                connection.execute("CREATE TABLE sqliteXhidden(value TEXT)")
            elif damage == "migration_view":
                connection.execute("ALTER TABLE schema_migrations RENAME TO hidden_migrations")
                connection.execute("CREATE VIEW schema_migrations AS SELECT * FROM hidden_migrations")
            else:
                connection.execute("CREATE TABLE unauthorized_extension(value TEXT)")
            connection.commit()
        finally:
            connection.close()
    elif damage == "corrupt":
        path.write_bytes(b"not a sqlite database")
    else:
        (tmp_path / "frozen.sqlite-wal").write_bytes(b"unbound WAL")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    with pytest.raises((WorkbenchError, sqlite3.DatabaseError)):
        diagnose_database(path, limits=RecoveryLimits(1024 * 1024, 1000, 5.0))
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before


@pytest.mark.parametrize("damage", ["database", "manifest", "missing_database"])
def test_recovery_candidate_rejects_changed_or_missing_material(tmp_path, damage):
    from lv_trans.workbench.recovery import capture_store, assess_candidate
    store, fence, limits = _owned_recovery_store(tmp_path)
    try:
        snapshot = capture_store(store, fence, tmp_path / "snapshot", limits=limits)
        path = snapshot.folder / ("manifest.json" if damage == "manifest" else "database.sqlite")
        if damage == "missing_database":
            path.unlink()
        else:
            path.write_bytes(path.read_bytes() + b"tampered")
        with pytest.raises((WorkbenchError, FileNotFoundError)):
            assess_candidate(store, snapshot, tmp_path / "candidate.sqlite", limits=limits)
        assert not (tmp_path / "candidate.sqlite").exists() and fence.state_path.exists()
    finally:
        store.close()


def test_recovery_fence_reopen_and_forged_control_do_not_enter_callback_or_leak_executor(tmp_path, monkeypatch):
    from lv_trans.workbench import store as module
    from lv_trans.workbench.recovery import capture_store
    store, fence, limits = _owned_recovery_store(tmp_path)
    try:
        snapshot = capture_store(store, fence, tmp_path / "snapshot", limits=limits)
        with pytest.raises(WorkbenchError):
            store._execute_recovery(lambda conn: pytest.fail("forged permit"), fence, object())
        created = []
        original = module.StoreExecutor
        class ObservedExecutor(original):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)
        monkeypatch.setattr(module, "StoreExecutor", ObservedExecutor)
        with pytest.raises(WorkbenchError):
            WorkbenchStore(tmp_path / "workbench.db", maintenance=fence)
        assert len(created) == 1 and not created[0]._thread.is_alive()
        assert snapshot.permit is not None
    finally:
        store.close()


def test_recovery_snapshot_cannot_be_used_with_another_store(tmp_path):
    from lv_trans.workbench.recovery import capture_store, assess_candidate
    store, fence, limits = _owned_recovery_store(tmp_path)
    other = WorkbenchStore(tmp_path / "other.db", maintenance=fence)
    try:
        snapshot = capture_store(store, fence, tmp_path / "snapshot", limits=limits)
        with pytest.raises(ValueError, match="another store"):
            assess_candidate(other, snapshot, tmp_path / "candidate.sqlite", limits=limits)
        assert not (tmp_path / "candidate.sqlite").exists()
    finally:
        other.close()
        store.close()


def test_recovery_missing_fence_stays_pending_for_all_live_participants(tmp_path):
    from lv_trans.workbench.recovery import MaintenanceFence, capture_store
    store, fence, limits = _owned_recovery_store(tmp_path)
    second = MaintenanceFence(fence.state_path)
    other = WorkbenchStore(tmp_path / "other.db", maintenance=second)
    try:
        capture_store(store, fence, tmp_path / "snapshot", limits=limits)
        fence.state_path.unlink()
        for participant in (store, other):
            with pytest.raises(WorkbenchError):
                participant.execute(lambda connection: pytest.fail("missing fence reopened writer"))
            with pytest.raises(WorkbenchError):
                participant.transaction(lambda connection: pytest.fail("missing fence reopened transaction"))
        with pytest.raises(WorkbenchError):
            second.enter()
    finally:
        other.close()
        store.close()


def test_recovery_rejects_physical_freelist_before_creating_backup(tmp_path):
    from lv_trans.workbench.recovery import capture_store, RecoveryLimits
    store, fence, unused = _owned_recovery_store(tmp_path)
    try:
        def grow_and_drop(connection):
            connection.execute("CREATE TABLE recovery_ballast(payload BLOB)")
            connection.execute("INSERT INTO recovery_ballast VALUES(zeroblob(2097152))")
            connection.execute("DROP TABLE recovery_ballast")
        store.transaction(grow_and_drop)
        limits = RecoveryLimits(524288, 1000, 5.0)
        pages = store.execute(lambda connection: (
            connection.execute("PRAGMA page_count").fetchone()[0],
            connection.execute("PRAGMA page_size").fetchone()[0],
            connection.execute("PRAGMA freelist_count").fetchone()[0]))
        assert pages[0] * pages[1] > limits.max_bytes and pages[2] > 0
        with pytest.raises(WorkbenchError) as blocked:
            capture_store(store, fence, tmp_path / "snapshot", limits=limits)
        assert blocked.value.code is WorkbenchErrorCode.migration_recovery_pending
        assert not (tmp_path / "snapshot" / "database.sqlite").exists()
        assert fence.state_path.is_file()
    finally:
        store.close()


def _candidate_journal_material(target="python", completed=False):
    from lv_trans.application.task_plan import PlanStep, TaskPlan
    from lv_trans.workbench.recovery import RecoveryLimits
    plan = TaskPlan(
        "journal-plan", "journal-request", (("source", "a" * 64),), "b" * 64,
        (("guide", "c" * 64),), "d" * 64,
        (PlanStep("generate", "generate", target, ("source",),
                  permissions=("generate_" + target,),
                  completed_facts=(("generated", "e" * 64),) if completed else ()),))
    return plan, RecoveryLimits(8 * 1024 * 1024, 1000, 5.0)


def _candidate_journal_observations(plan):
    from lv_trans.contracts.budgets import OwnerResourceObservation
    return dict(
        sources=dict(plan.source_bindings),
        configuration_sha256=plan.configuration_sha256,
        skills=dict(plan.skill_bindings),
        resource_identity_sha256=plan.resource_identity_sha256,
        resource_observation=OwnerResourceObservation(False, False, True, True),
        permission_check=lambda step, permission: True,
        fact_check=lambda name, digest: True,
    )


@pytest.mark.parametrize("target", ["python", "c"])
def test_task_plan_journal_persists_revisions_and_rebuilds_only_new_projection(tmp_path, target):
    import json
    from lv_trans.workbench import task_plan_journal as journal
    first, limits = _candidate_journal_material(target)
    last, unused = _candidate_journal_material(target, completed=True)
    path = tmp_path / "plans.sqlite"
    tip1 = journal.create_journal(path, first, journal_id="owned-journal", limits=limits)
    tip2 = journal.append_plan(path, last, expected_tip=tip1, limits=limits)
    assert tip1.revision == 1 and tip2.revision == 2
    assert tip2.journal_id == "owned-journal"
    assert tip2.plan_id == last.plan_id and tip2.request_id == last.request_id
    assert tip1.digest != tip2.digest
    assert journal.read_plan(path, expected_tip=tip2, limits=limits) == last
    before = path.read_bytes()
    missing_projection = tmp_path / "projection.json"
    assert journal.create_projection(path, missing_projection, expected_tip=tip2, limits=limits) == tip2
    assert journal.read_projection(missing_projection, expected_tip=tip2, limits=limits) == last
    corrupt_projection = tmp_path / "old-corrupt.json"
    corrupt_projection.write_text("broken projection", encoding="utf-8")
    with pytest.raises((FileExistsError, journal.PlanJournalError)):
        journal.create_projection(path, corrupt_projection, expected_tip=tip2, limits=limits)
    assert corrupt_projection.read_text(encoding="utf-8") == "broken projection"
    second_projection = tmp_path / "rebuilt.json"
    journal.create_projection(path, second_projection, expected_tip=tip2, limits=limits)
    assert second_projection.read_bytes() == missing_projection.read_bytes()
    assert path.read_bytes() == before
    assert "execution_authorized" not in json.loads(second_projection.read_text(encoding="utf-8"))
    assessment = journal.assess_projection(
        second_projection, expected_tip=tip2, limits=limits,
        **_candidate_journal_observations(last))
    assert assessment.revalidation_passed and assessment.reasons == ()
    assert assessment.execution_authorized is False


@pytest.mark.parametrize("damage", [
    "source", "configuration", "skill", "resource_identity", "resource_pending",
    "permission", "fact",
])
def test_task_plan_journal_recovered_plan_rechecks_each_current_domain(tmp_path, damage):
    from lv_trans.contracts.budgets import OwnerResourceObservation
    from lv_trans.workbench import task_plan_journal as journal
    plan, limits = _candidate_journal_material(completed=True)
    path = tmp_path / "plans.sqlite"
    tip = journal.create_journal(path, plan, journal_id="owned-journal", limits=limits)
    projection = tmp_path / "projection.json"
    journal.create_projection(path, projection, expected_tip=tip, limits=limits)
    observed = _candidate_journal_observations(plan)
    if damage == "source":
        observed["sources"] = {"source": "f" * 64}
    elif damage == "configuration":
        observed["configuration_sha256"] = "f" * 64
    elif damage == "skill":
        observed["skills"] = {"guide": "f" * 64}
    elif damage == "resource_identity":
        observed["resource_identity_sha256"] = "f" * 64
    elif damage == "resource_pending":
        observed["resource_observation"] = OwnerResourceObservation(True, True, False, True)
    elif damage == "permission":
        observed["permission_check"] = lambda step, permission: False
    else:
        observed["fact_check"] = lambda name, digest: False
    result = journal.assess_projection(projection, expected_tip=tip, limits=limits, **observed)
    expected = dict(source="source_changed", configuration="config_changed", skill="skill_changed",
                    resource_identity="resource_pending", resource_pending="resource_pending",
                    permission="missing_approval", fact="facts_unverified")[damage]
    assert not result.revalidation_passed and expected in result.reasons
    assert result.execution_authorized is False


@pytest.mark.parametrize("field", ["journal_id", "plan_id", "request_id", "revision", "digest"])
def test_task_plan_journal_external_tip_identity_cannot_be_replaced(tmp_path, field):
    from dataclasses import replace
    from lv_trans.workbench import task_plan_journal as journal
    plan, limits = _candidate_journal_material()
    path = tmp_path / "plans.sqlite"
    tip = journal.create_journal(path, plan, journal_id="owned-journal", limits=limits)
    value = 2 if field == "revision" else "f" * 64 if field == "digest" else "other"
    wrong = replace(tip, **{field: value})
    before = path.read_bytes()
    with pytest.raises(journal.PlanJournalError):
        journal.read_plan(path, expected_tip=wrong, limits=limits)
    with pytest.raises(journal.PlanJournalError):
        journal.append_plan(path, plan, expected_tip=wrong, limits=limits)
    with pytest.raises(journal.PlanJournalError):
        journal.create_projection(path, tmp_path / "rejected.json", expected_tip=wrong, limits=limits)
    assert not (tmp_path / "rejected.json").exists() and path.read_bytes() == before


def test_task_plan_journal_stale_cas_and_same_plan_identity_are_required(tmp_path):
    from dataclasses import replace
    from lv_trans.workbench import task_plan_journal as journal
    first, limits = _candidate_journal_material()
    last, unused = _candidate_journal_material(completed=True)
    path = tmp_path / "plans.sqlite"
    tip1 = journal.create_journal(path, first, journal_id="owned-journal", limits=limits)
    tip2 = journal.append_plan(path, last, expected_tip=tip1, limits=limits)
    for bad_plan, expected in [(first, tip1), (replace(last, plan_id="other"), tip2),
                               (replace(last, request_id="other"), tip2)]:
        with pytest.raises(journal.PlanJournalError):
            journal.append_plan(path, bad_plan, expected_tip=expected, limits=limits)
        assert journal.read_plan(path, expected_tip=tip2, limits=limits) == last
    with pytest.raises(journal.PlanJournalError):
        journal.read_plan(path, expected_tip=tip1, limits=limits)


@pytest.mark.parametrize("exception", [RuntimeError, KeyboardInterrupt])
def test_task_plan_journal_insert_failure_rolls_back_and_releases_writer(tmp_path, monkeypatch, exception):
    from lv_trans.workbench import task_plan_journal as journal
    first, limits = _candidate_journal_material()
    last, unused = _candidate_journal_material(completed=True)
    path = tmp_path / "plans.sqlite"
    tip1 = journal.create_journal(path, first, journal_id="owned-journal", limits=limits)
    original = journal._insert_revision
    failure = exception("owned transaction interruption")

    def interrupted(connection, row):
        original(connection, row)
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(journal, "_insert_revision", interrupted)
        with pytest.raises(exception) as caught:
            journal.append_plan(path, last, expected_tip=tip1, limits=limits)
        assert caught.value is failure
    assert journal.read_plan(path, expected_tip=tip1, limits=limits) == first
    tip2 = journal.append_plan(path, last, expected_tip=tip1, limits=limits)
    assert tip2.revision == 2
    assert journal.read_plan(path, expected_tip=tip2, limits=limits) == last


@pytest.mark.parametrize("damage", [
    "missing_tail", "missing_prefix", "previous", "digest", "plan", "meta",
    "schema", "version", "corrupt", "missing", "wal",
])
def test_task_plan_journal_missing_or_corrupt_log_never_reconstructs_candidate(tmp_path, damage):
    from lv_trans.workbench import task_plan_journal as journal
    first, limits = _candidate_journal_material()
    last, unused = _candidate_journal_material(completed=True)
    path = tmp_path / "plans.sqlite"
    tip1 = journal.create_journal(path, first, journal_id="owned-journal", limits=limits)
    tip2 = journal.append_plan(path, last, expected_tip=tip1, limits=limits)
    if damage in ("corrupt", "missing", "wal"):
        if damage == "corrupt":
            path.write_bytes(b"not a journal")
        elif damage == "missing":
            path.unlink()
        else:
            (tmp_path / "plans.sqlite-wal").write_bytes(b"unbound WAL")
    else:
        connection = sqlite3.connect(str(path))
        try:
            sql = {
                "missing_tail": "DELETE FROM candidate_revisions WHERE revision=2",
                "missing_prefix": "DELETE FROM candidate_revisions WHERE revision=1",
                "previous": "UPDATE candidate_revisions SET previous_digest=? WHERE revision=2",
                "digest": "UPDATE candidate_revisions SET digest=? WHERE revision=2",
                "plan": "UPDATE candidate_revisions SET plan_json=? WHERE revision=2",
                "meta": "UPDATE candidate_meta SET request_id=?",
                "schema": "CREATE TABLE unrecognized(value TEXT)",
                "version": "PRAGMA user_version=99",
            }[damage]
            values = ("f" * 64,) if damage in ("previous", "digest") else ("{}",) if damage == "plan" else ("other",) if damage == "meta" else ()
            connection.execute(sql, values)
            connection.commit()
        finally:
            connection.close()
    before = {f.name: f.read_bytes() for f in tmp_path.iterdir() if f.is_file()}
    with pytest.raises(journal.PlanJournalError):
        journal.create_projection(path, tmp_path / "candidate.json", expected_tip=tip2, limits=limits)
    assert not (tmp_path / "candidate.json").exists()
    assert {f.name: f.read_bytes() for f in tmp_path.iterdir() if f.is_file()} == before


def test_task_plan_journal_concurrent_same_head_has_one_committed_revision(tmp_path):
    from lv_trans.workbench import task_plan_journal as journal
    plan, limits = _candidate_journal_material()
    updated, unused = _candidate_journal_material(completed=True)
    path = tmp_path / "plans.sqlite"
    tip = journal.create_journal(path, plan, journal_id="owned-journal", limits=limits)
    ready = threading.Barrier(3)
    successes, errors = [], []

    def write():
        ready.wait(timeout=5)
        try:
            successes.append(journal.append_plan(path, updated, expected_tip=tip, limits=limits))
        except journal.PlanJournalError as error:
            errors.append(error)

    workers = [threading.Thread(target=write) for unused in range(2)]
    try:
        for worker in workers:
            worker.start()
        ready.wait(timeout=5)
    finally:
        for worker in workers:
            worker.join(timeout=5)
    assert all(not worker.is_alive() for worker in workers)
    assert len(successes) == 1 and len(errors) == 1
    assert successes[0].revision == 2
    assert journal.read_plan(path, expected_tip=successes[0], limits=limits) == updated
    connection = sqlite3.connect(str(path))
    try:
        assert connection.execute("SELECT COUNT(*) FROM candidate_revisions").fetchone()[0] == 2
    finally:
        connection.close()


def test_task_plan_journal_limits_and_existing_destinations_preserve_material(tmp_path):
    from lv_trans.workbench.recovery import RecoveryLimits
    from lv_trans.workbench import task_plan_journal as journal
    plan, limits = _candidate_journal_material()
    path = tmp_path / "plans.sqlite"
    tip1 = journal.create_journal(path, plan, journal_id="owned-journal", limits=limits)
    tip2 = journal.append_plan(path, plan, expected_tip=tip1, limits=limits)
    before = path.read_bytes()
    with pytest.raises((FileExistsError, journal.PlanJournalError)):
        journal.create_journal(path, plan, journal_id="different", limits=limits)
    for restricted in [RecoveryLimits(path.stat().st_size - 1, 1000, 5.0),
                       RecoveryLimits(limits.max_bytes, 1, 5.0)]:
        with pytest.raises(journal.PlanJournalError):
            journal.read_plan(path, expected_tip=tip2, limits=restricted)
        with pytest.raises(journal.PlanJournalError):
            journal.append_plan(path, plan, expected_tip=tip2, limits=restricted)
    assert path.read_bytes() == before
    assert journal.read_plan(path, expected_tip=tip2, limits=limits) == plan


def test_task_plan_journal_actual_hardlink_refusal(tmp_path):
    import os
    from lv_trans.workbench import task_plan_journal as journal
    plan, limits = _candidate_journal_material()
    path = tmp_path / "plans.sqlite"
    tip2 = journal.create_journal(path, plan, journal_id="owned-journal", limits=limits)
    before = path.read_bytes()
    alias = tmp_path / "aliased.sqlite"
    try:
        os.link(str(path), str(alias))
    except PermissionError:
        pytest.skip("Real hardlink creation is denied; hardlink qualification remains blocked")
    assert path.stat().st_nlink == 2 and alias.stat().st_nlink == 2
    with pytest.raises(journal.PlanJournalError):
        journal.append_plan(alias, plan, expected_tip=tip2, limits=limits)
    assert path.read_bytes() == before and alias.read_bytes() == before


def test_task_plan_journal_synthetic_multiple_link_metadata_is_refused(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from lv_trans.workbench import task_plan_journal as journal
    plan, limits = _candidate_journal_material()
    path = tmp_path / "plans.sqlite"
    tip = journal.create_journal(path, plan, journal_id="owned-journal", limits=limits)
    before = path.read_bytes()
    original_lstat = Path.lstat

    def synthetic_lstat(current):
        info = original_lstat(current)
        if current == path:
            return SimpleNamespace(st_mode=info.st_mode, st_nlink=2,
                                   st_file_attributes=getattr(info, "st_file_attributes", 0),
                                   st_size=info.st_size)
        return info

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", synthetic_lstat)
        for operation in (
            lambda: journal.read_plan(path, expected_tip=tip, limits=limits),
            lambda: journal.append_plan(path, plan, expected_tip=tip, limits=limits),
        ):
            with pytest.raises(journal.PlanJournalError) as error:
                operation()
            assert error.value.reason == "invalid_candidate_file"
    assert path.read_bytes() == before
    assert journal.read_plan(path, expected_tip=tip, limits=limits) == plan


def test_task_plan_journal_projection_is_bound_and_never_reuses_old_assessment(tmp_path):
    import json
    from lv_trans.workbench import task_plan_journal as journal
    plan, limits = _candidate_journal_material(completed=True)
    path = tmp_path / "plans.sqlite"
    tip = journal.create_journal(path, plan, journal_id="owned-journal", limits=limits)
    projection = tmp_path / "projection.json"
    journal.create_projection(path, projection, expected_tip=tip, limits=limits)
    observations = _candidate_journal_observations(plan)
    calls = []
    observations["permission_check"] = lambda step, permission: calls.append((step, permission)) or True
    first = journal.assess_projection(projection, expected_tip=tip, limits=limits, **observations)
    assert first.revalidation_passed and len(calls) == 1 and not first.execution_authorized
    observations["permission_check"] = lambda step, permission: False
    second = journal.assess_projection(projection, expected_tip=tip, limits=limits, **observations)
    assert not second.revalidation_passed and "missing_approval" in second.reasons
    assert not second.execution_authorized
    from dataclasses import replace
    original = projection.read_bytes()
    with pytest.raises(journal.PlanJournalError):
        journal.read_projection(projection, expected_tip=replace(tip, digest="f" * 64), limits=limits)
    wire = json.loads(original)
    changed_plan = json.loads(wire["plan_json"])
    changed_plan["configuration_sha256"] = "f" * 64
    wire["plan_json"] = json.dumps(changed_plan, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    projection.write_text(json.dumps(wire), encoding="utf-8")
    with pytest.raises(journal.PlanJournalError) as changed:
        journal.read_projection(projection, expected_tip=tip, limits=limits)
    assert changed.value.reason == "record_digest_mismatch"
    wire = json.loads(original)
    wire["execution_authorized"] = True
    projection.write_text(json.dumps(wire), encoding="utf-8")
    with pytest.raises(journal.PlanJournalError):
        journal.assess_projection(projection, expected_tip=tip, limits=limits, **observations)


def test_task_plan_journal_does_not_invoke_shadowed_plan_methods(tmp_path):
    from lv_trans.workbench import task_plan_journal as journal
    plan, limits = _candidate_journal_material()
    calls = []
    object.__setattr__(plan, "to_json", lambda: calls.append("plan_json") or "{}")
    object.__setattr__(plan, "to_dict", lambda: calls.append("plan_dict") or {})
    object.__setattr__(plan.steps[0], "to_dict", lambda: calls.append("step") or {})
    path = tmp_path / "plans.sqlite"
    try:
        tip = journal.create_journal(path, plan, journal_id="owned-journal", limits=limits)
    except journal.PlanJournalError:
        assert not calls
    else:
        expected, unused = _candidate_journal_material()
        assert journal.read_plan(path, expected_tip=tip, limits=limits) == expected
        assert not calls


def test_task_plan_journal_projection_write_failure_keeps_log_and_refuses_partial_output(tmp_path, monkeypatch):
    from lv_trans.workbench import task_plan_journal as journal
    plan, limits = _candidate_journal_material()
    path = tmp_path / "plans.sqlite"
    tip = journal.create_journal(path, plan, journal_id="owned-journal", limits=limits)
    original = path.read_bytes()
    destination = tmp_path / "interrupted.json"
    failure = RuntimeError("owned projection write interruption")

    def interrupted(path, raw):
        with path.open("xb") as stream:
            stream.write(raw[:max(1, len(raw) // 2)])
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(journal, "_write_projection", interrupted)
        with pytest.raises(RuntimeError) as caught:
            journal.create_projection(path, destination, expected_tip=tip, limits=limits)
        assert caught.value is failure
    assert path.read_bytes() == original
    with pytest.raises(journal.PlanJournalError):
        journal.read_projection(destination, expected_tip=tip, limits=limits)
    fresh = tmp_path / "fresh.json"
    journal.create_projection(path, fresh, expected_tip=tip, limits=limits)
    assert journal.read_projection(fresh, expected_tip=tip, limits=limits) == plan


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_task_plan_journal_creation_refuses_orphaned_sidecar_without_touching_it(tmp_path, suffix):
    from lv_trans.workbench import task_plan_journal as journal
    plan, limits = _candidate_journal_material()
    path = tmp_path / "plans.sqlite"
    sidecar = tmp_path / ("plans.sqlite" + suffix)
    sidecar.write_bytes(b"preserved unrelated sidecar")
    with pytest.raises(journal.PlanJournalError):
        journal.create_journal(path, plan, journal_id="owned-journal", limits=limits)
    assert not path.exists()
    assert sidecar.read_bytes() == b"preserved unrelated sidecar"


def test_task_plan_journal_cooperative_deadline_rolls_back_insert_and_releases_writer(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from lv_trans.workbench import task_plan_journal as journal
    plan, limits = _candidate_journal_material()
    path = tmp_path / "plans.sqlite"
    tip = journal.create_journal(path, plan, journal_id="owned-journal", limits=limits)
    before = path.read_bytes()
    clock = [100.0]
    inserted = []
    original_insert = journal._insert_revision

    def insert_then_expire(connection, row):
        original_insert(connection, row)
        inserted.append(row[0])
        clock[0] += limits.timeout_seconds + 1.0

    with monkeypatch.context() as patch:
        patch.setattr(journal, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        patch.setattr(journal, "_insert_revision", insert_then_expire)
        with pytest.raises(journal.PlanJournalError) as error:
            journal.append_plan(path, plan, expected_tip=tip, limits=limits)
        assert error.value.reason == "time_budget_exhausted"
    assert inserted == [2] and path.read_bytes() == before
    assert journal.read_plan(path, expected_tip=tip, limits=limits) == plan
    next_tip = journal.append_plan(path, plan, expected_tip=tip, limits=limits)
    assert next_tip.revision == 2
    assert journal.read_plan(path, expected_tip=next_tip, limits=limits) == plan


def test_owner_executor_submission_cannot_land_behind_close(monkeypatch):
    from lv_trans.workbench.store import StoreExecutor
    executor = StoreExecutor()
    entered, release, close_started = threading.Event(), threading.Event(), threading.Event()
    original = executor._queue.put
    queued, results = [], []
    def put(item, *args, **kwargs):
        if item is not None and threading.current_thread().name == "owned-submit":
            queued.append(item[1])
            entered.set()
            assert release.wait(3)
        return original(item, *args, **kwargs)
    monkeypatch.setattr(executor._queue, "put", put)
    def submit():
        try:
            results.append(executor.submit(lambda: "ran"))
        except BaseException as error:
            results.append(error)
    def close():
        close_started.set()
        executor.close()
    sender = threading.Thread(target=submit, name="owned-submit")
    closer = threading.Thread(target=close)
    sender.start()
    assert entered.wait(3)
    closer.start()
    assert close_started.wait(3)
    # A close that wins admission must not overtake an admitted queue insertion.
    time.sleep(0.02)
    release.set()
    sender.join(1)
    stranded = sender.is_alive()
    if stranded:
        queued[0].cancel()  # Release the deliberately stranded old-code control.
    sender.join(3)
    closer.join(3)
    assert not sender.is_alive() and not closer.is_alive()
    assert not stranded and results == ["ran"]


def test_owner_initialization_error_closes_connection_and_executor(tmp_path, monkeypatch):
    store = WorkbenchStore.__new__(WorkbenchStore)
    seen, closed = [], []
    connect = sqlite3.connect
    class Connection:
        def __init__(self, connection):
            self.connection = connection
        def __getattr__(self, name):
            return getattr(self.connection, name)
        def close(self):
            self.connection.close()
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                self.connection.execute("SELECT 1")
            closed.append(True)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: Connection(connect(*a, **k)))
    original = WorkbenchStore._apply_pragmas
    def fail(connection):
        seen.append(connection)
        original(connection)
        raise OSError("pragma fixture")
    monkeypatch.setattr(WorkbenchStore, "_apply_pragmas", staticmethod(fail))
    try:
        with pytest.raises(OSError, match="pragma fixture"):
            WorkbenchStore.__init__(store, tmp_path / "owned-init.db")
        assert not store._executor._thread.is_alive()
        assert closed == [True] and store._connection is None
    finally:
        if store._executor._thread.is_alive():
            store._executor.submit(lambda: seen[0].close())
            store._executor.close()


def test_owner_failed_physical_close_keeps_owner_for_explicit_retry():
    from lv_trans.workbench.store import StoreExecutor
    store = WorkbenchStore.__new__(WorkbenchStore)
    store._executor = StoreExecutor()
    store._close_lock = threading.RLock()
    store._storage_closing = False
    class Connection:
        calls = 0
        def close(self):
            self.calls += 1
            if self.calls == 1:
                raise OSError("physical fixture")
    connection = Connection()
    store._connection = connection
    try:
        with pytest.raises(OSError, match="physical fixture"):
            store.close()
        assert store._connection is connection
        assert store._executor._thread.is_alive()
        store.close()
        assert store._connection is None and connection.calls == 2
        assert not store._executor._thread.is_alive()
    finally:
        store._executor.close()


def test_owner_queued_work_rechecks_scope_without_releasing_live_thread(monkeypatch):
    from lv_trans.application.context import ExecutionContext, AdmissionRejected
    from lv_trans.workbench.store import StoreExecutor
    context = ExecutionContext()
    executor = StoreExecutor(execution_context=context)
    entered, release, queued = threading.Event(), threading.Event(), threading.Event()
    original_put = executor._queue.put
    def put(item):
        original_put(item)
        if threading.current_thread().name == "queued-owner":
            queued.set()
    monkeypatch.setattr(executor._queue, "put", put)
    results, ran = [], []
    def first():
        entered.set()
        assert release.wait(3)
        return "accepted-before-cancel"
    def call(operation):
        try:
            results.append(executor.submit(operation))
        except BaseException as error:
            results.append(error)
    one = threading.Thread(target=call, args=(first,))
    two = threading.Thread(target=call, args=(lambda: ran.append(True),), name="queued-owner")
    try:
        one.start()
        assert entered.wait(3)
        two.start()
        assert queued.wait(3)
        context.cancel()
        assert context.ledger.observation()["resource"] == 1
        assert context.owner_resources.observation().pending == 1
        release.set()
        one.join(3)
        two.join(3)
        assert not one.is_alive() and not two.is_alive()
        assert not ran and any(isinstance(x, AdmissionRejected) for x in results)
        assert "accepted-before-cancel" in results
    finally:
        release.set()
        executor.close()
    assert context.ledger.observation()["resource"] == 0


def test_owner_starting_thread_is_not_reaped_before_start_returns(monkeypatch):
    from lv_trans.application.context import ExecutionContext, AdmissionRejected
    from lv_trans.workbench.store import StoreExecutor
    context = ExecutionContext()
    original = threading.Thread.start
    def start(thread):
        context.cancel()
        context.owner_resources.reap()
        assert context.ledger.observation()["resource"] == 1
        original(thread)
    monkeypatch.setattr(threading.Thread, "start", start)
    executor = StoreExecutor(execution_context=context)
    try:
        with pytest.raises(AdmissionRejected):
            executor.submit(lambda: pytest.fail("Canceled opening owner"))
        assert context.ledger.observation()["resource"] == 1
    finally:
        executor.close()
    assert context.ledger.observation()["resource"] == 0


def test_owner_start_raises_after_worker_exists_is_closed(monkeypatch):
    from lv_trans.application.context import ExecutionContext
    from lv_trans.workbench.store import StoreExecutor
    context = ExecutionContext()
    original = threading.Thread.start
    seen = []
    def start(thread):
        original(thread)
        seen.append(thread)
        raise OSError("started fixture")
    monkeypatch.setattr(threading.Thread, "start", start)
    with pytest.raises(OSError, match="started fixture") as error:
        StoreExecutor(execution_context=context)
    assert seen and not seen[0].is_alive()
    assert error.value.store_executor._closed.is_set()
    assert context.ledger.observation()["resource"] == 0


def test_owner_default_constructor_double_failure_exposes_retry_owner(tmp_path, monkeypatch):
    original = sqlite3.connect
    allowed = threading.Event()
    primary = OSError("primary fixture")
    class Connection:
        def __init__(self, connection):
            self.connection = connection
        def __getattr__(self, name):
            return getattr(self.connection, name)
        def close(self):
            if not allowed.is_set():
                raise OSError("cleanup fixture")
            self.connection.close()
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: Connection(original(*a, **k)))
    def fail(connection):
        raise primary
    monkeypatch.setattr(WorkbenchStore, "_apply_pragmas", staticmethod(fail))
    store = None
    try:
        with pytest.raises(OSError) as error:
            WorkbenchStore(tmp_path / "owned-double-failure.db")
        assert error.value is primary
        store = error.value.__cause__.store_owner
        assert store._connection is not None and store._executor._thread.is_alive()
    finally:
        allowed.set()
        if store is not None:
            store.close()
    assert store._connection is None and not store._executor._thread.is_alive()


@pytest.mark.parametrize("transaction", [False, True])
def test_owner_store_close_refuses_prechecked_but_not_enqueued_work(tmp_path, monkeypatch, transaction):
    store = WorkbenchStore(tmp_path / "owned-close-race.db")
    checked, release = threading.Event(), threading.Event()
    original = store._require_connection
    results, ran = [], []
    def require():
        connection = original()
        if threading.current_thread().name == "prechecked-owner" and not checked.is_set():
            checked.set()
            assert release.wait(3)
        return connection
    monkeypatch.setattr(store, "_require_connection", require)
    def run():
        try:
            method = store.transaction if transaction else store.execute
            results.append(method(lambda c: ran.append(True) or c.execute("SELECT 1").fetchone()))
        except BaseException as error:
            results.append(error)
    worker = threading.Thread(target=run, name="prechecked-owner")
    try:
        worker.start()
        assert checked.wait(3)
        store.close()
        release.set()
        worker.join(3)
        assert not worker.is_alive() and not ran
        assert len(results) == 1 and isinstance(results[0], WorkbenchError)
        assert results[0].code == WorkbenchErrorCode.store_closed
    finally:
        release.set()
        worker.join(3)
        store.close()


def test_owner_scoped_store_transaction_cancellation_rolls_back(tmp_path):
    from lv_trans.application.context import ExecutionContext, AdmissionRejected
    context = ExecutionContext()
    store = WorkbenchStore(tmp_path / "owned-transaction.db", execution_context=context)
    try:
        def write(connection):
            connection.execute("INSERT INTO settings_metadata(scope,metadata_json,updated_at) VALUES('owned','{}','fixture')")
            context.cancel()
        with pytest.raises(AdmissionRejected):
            store.transaction(write)
        assert context.ledger.observation()["resource"] == 1
    finally:
        store.close()
    reopened = WorkbenchStore(tmp_path / "owned-transaction.db")
    try:
        assert reopened.execute(lambda c: c.execute("SELECT count(*) FROM settings_metadata WHERE scope='owned'").fetchone()[0]) == 0
    finally:
        reopened.close()


def test_owner_base_migration_checks_scope_before_commit(tmp_path, monkeypatch):
    from lv_trans.application.context import ExecutionContext, AdmissionRejected
    from lv_trans.workbench import store as module
    path = tmp_path / "owned-base-migration.db"
    original_migrations = module.MIGRATIONS
    monkeypatch.setattr(module, "MIGRATIONS", original_migrations[:1])
    first = WorkbenchStore(path)
    first.close()
    context = ExecutionContext()
    version, statements, _ = original_migrations[1]
    statements = statements + ("SELECT cancel_owned_base()",)
    monkeypatch.setattr(module, "MIGRATIONS", original_migrations[:1] + (
        (version, statements, module._statements_checksum(statements)),))
    pragmas = WorkbenchStore._apply_pragmas
    def apply(connection):
        pragmas(connection)
        connection.create_function("cancel_owned_base", 0, lambda: context.cancel() or 0)
    monkeypatch.setattr(WorkbenchStore, "_apply_pragmas", staticmethod(apply))
    with pytest.raises(AdmissionRejected):
        WorkbenchStore(path, execution_context=context)
    assert context.ledger.observation()["resource"] == 0
    connection = sqlite3.connect(str(path))
    try:
        assert [r[0] for r in connection.execute("SELECT version FROM schema_migrations")] == [1]
        assert connection.execute("SELECT count(*) FROM sqlite_master WHERE name='run_acceptances'").fetchone()[0] == 0
    finally:
        connection.close()
