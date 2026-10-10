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
