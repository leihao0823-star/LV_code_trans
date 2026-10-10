"""SQLite workbench store: one dedicated executor thread owns the connection.

Every SQL statement runs on the executor thread, so the connection keeps the
sqlite3 default ``check_same_thread=True`` discipline (design §3.1).  Write
paths use explicit ``BEGIN IMMEDIATE`` transactions; repositories layer on top
of :class:`WorkbenchStore.execute` / :meth:`WorkbenchStore.transaction`.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import queue
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Tuple

from .errors import WorkbenchError, WorkbenchErrorCode
from .models import DB_SCHEMA_VERSION, utc_now_iso

BUSY_TIMEOUT_MS = 5_000

# Schema v1 DDL.  Each migration is applied inside its own transaction together
# with its schema_migrations row; the checksum guards against edited history.
_MIGRATION_V1_STATEMENTS: Tuple[str, ...] = (
    """
    CREATE TABLE conversations (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
        deleted_at TEXT
    )
    """,
    """
    CREATE TABLE conversation_state (
        conversation_id TEXT PRIMARY KEY
            REFERENCES conversations(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL DEFAULT 1,
        draft_json TEXT NOT NULL,
        attachment_refs_json TEXT NOT NULL,
        vi_permission_mode TEXT NOT NULL,
        approved_vi_paths_json TEXT NOT NULL,
        approved_vi_folders_json TEXT NOT NULL,
        legacy_extras_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE messages (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL
            REFERENCES conversations(id) ON DELETE CASCADE,
        request_id TEXT,
        ordinal INTEGER NOT NULL,
        role TEXT NOT NULL,
        kind TEXT NOT NULL,
        payload_version INTEGER NOT NULL,
        payload_json TEXT NOT NULL,
        UNIQUE (conversation_id, ordinal)
    )
    """,
    """
    CREATE TABLE runs (
        request_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations(id),
        status TEXT NOT NULL,
        phase TEXT NOT NULL,
        idempotency_key TEXT,
        request_digest TEXT NOT NULL DEFAULT '',
        config_summary_json TEXT NOT NULL,
        last_sequence INTEGER NOT NULL DEFAULT 0,
        projection_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        terminal_at TEXT,
        UNIQUE (conversation_id, idempotency_key)
    )
    """,
    """
    CREATE TABLE run_events (
        request_id TEXT NOT NULL
            REFERENCES runs(request_id) ON DELETE CASCADE,
        sequence INTEGER NOT NULL,
        schema_version INTEGER NOT NULL,
        type TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        PRIMARY KEY (request_id, sequence)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE approvals (
        id TEXT PRIMARY KEY,
        request_id TEXT NOT NULL REFERENCES runs(request_id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        summary_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        resolved_at TEXT
    )
    """,
    """
    CREATE TABLE artifacts (
        id TEXT PRIMARY KEY,
        request_id TEXT NOT NULL REFERENCES runs(request_id) ON DELETE CASCADE,
        target TEXT NOT NULL,
        kind TEXT NOT NULL,
        backend_path TEXT NOT NULL,
        manifest_json TEXT NOT NULL,
        evidence_json TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE settings_metadata (
        scope TEXT PRIMARY KEY,
        revision INTEGER NOT NULL DEFAULT 1,
        metadata_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE import_records (
        source_sha256 TEXT PRIMARY KEY,
        source_schema_version INTEGER NOT NULL,
        source_path TEXT NOT NULL,
        import_version INTEGER NOT NULL,
        imported_at TEXT NOT NULL,
        backup_path TEXT NOT NULL,
        result_json TEXT NOT NULL,
        diagnostics_json TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_conversations_updated ON conversations(updated_at DESC)",
    "CREATE INDEX idx_messages_conversation ON messages(conversation_id, ordinal)",
    "CREATE INDEX idx_runs_conversation ON runs(conversation_id)",
)


def _statements_checksum(statements: Sequence[str]) -> str:
    joined = "\n".join(statement.strip() for statement in statements)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


# Keep v1 byte-for-byte: old databases verify its original checksum.
_MIGRATION_V2_STATEMENTS: Tuple[str, ...] = (
    "ALTER TABLE conversation_state ADD COLUMN agent_mode TEXT NOT NULL"
    " DEFAULT 'auto' CHECK (agent_mode IN ('auto', 'plan', 'edit', 'manual'))",
    "CREATE TABLE run_acceptances (request_id TEXT PRIMARY KEY REFERENCES runs(request_id),"
    " user_message_id TEXT NOT NULL UNIQUE REFERENCES messages(id))",
)

# (version, statements, checksum); append-only, never edit an applied entry.
MIGRATIONS: Tuple[Tuple[int, Tuple[str, ...], str], ...] = (
    (1, _MIGRATION_V1_STATEMENTS, _statements_checksum(_MIGRATION_V1_STATEMENTS)),
    (2, _MIGRATION_V2_STATEMENTS, _statements_checksum(_MIGRATION_V2_STATEMENTS)),
)


class StoreExecutor:
    """Single background thread serially running every SQL closure."""

    def __init__(self, name: str = "workbench-store") -> None:
        self._queue: "queue.Queue[Optional[Tuple[Callable[[], Any], concurrent.futures.Future[Any]]]]" = (
            queue.Queue()
        )
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._closed = threading.Event()
        self._thread.start()

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            operation, future = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                result = operation()
            except BaseException as error:  # propagated to the submitter
                future.set_exception(error)
            else:
                future.set_result(result)

    def submit(self, operation: Callable[[], Any]) -> Any:
        if self._closed.is_set():
            raise WorkbenchError(
                WorkbenchErrorCode.store_closed, "workbench store is closed"
            )
        future: "concurrent.futures.Future[Any]" = concurrent.futures.Future()
        self._queue.put((operation, future))
        return future.result()

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        self._queue.put(None)
        self._thread.join(timeout=10)


class WorkbenchStore:
    """Owns the executor thread and the single sqlite3 connection on it."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)
        self._executor = StoreExecutor()
        self._connection: Optional[sqlite3.Connection] = None
        self._open()

    # -- lifecycle ---------------------------------------------------------

    def _open(self) -> None:
        def _connect() -> sqlite3.Connection:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(
                str(self._db_path),
                isolation_level=None,  # explicit BEGIN IMMEDIATE transactions
                check_same_thread=True,
            )
            self._apply_pragmas(connection)
            return connection

        try:
            self._connection = self._executor.submit(_connect)
        except sqlite3.Error as error:
            self._executor.close()
            raise WorkbenchError(
                WorkbenchErrorCode.internal,
                "无法打开工作台数据库: {}".format(error),
            ) from error
        try:
            self._apply_migrations()
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _apply_pragmas(connection: sqlite3.Connection) -> None:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout={}".format(BUSY_TIMEOUT_MS))
        foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()[0]
        if not foreign_keys:
            raise sqlite3.DatabaseError("PRAGMA foreign_keys did not stick")

    def _apply_migrations(self) -> None:
        def _migrate(connection: sqlite3.Connection) -> None:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        applied_at TEXT NOT NULL,
                        checksum TEXT NOT NULL
                    )
                    """
                )
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")

            applied = {
                int(row[0]): str(row[1])
                for row in connection.execute(
                    "SELECT version, checksum FROM schema_migrations"
                )
            }
            known = {version: checksum for version, _, checksum in MIGRATIONS}
            for version, checksum in applied.items():
                if version not in known:
                    if version > DB_SCHEMA_VERSION:
                        raise WorkbenchError(
                            WorkbenchErrorCode.db_schema_future,
                            "数据库 schema 版本 {} 高于当前支持的 {}".format(
                                version, DB_SCHEMA_VERSION
                            ),
                            details={"db_version": version},
                        )
                    raise WorkbenchError(
                        WorkbenchErrorCode.schema_checksum_mismatch,
                        "未知的数据库 schema 版本 {}".format(version),
                    )
                if checksum != known[version]:
                    raise WorkbenchError(
                        WorkbenchErrorCode.schema_checksum_mismatch,
                        "schema 版本 {} 的 checksum 与代码不一致".format(version),
                        details={"version": version},
                    )
            for version, statements, checksum in MIGRATIONS:
                if version in applied:
                    continue
                connection.execute("BEGIN IMMEDIATE")
                try:
                    for statement in statements:
                        connection.execute(statement)
                    connection.execute(
                        "INSERT INTO schema_migrations (version, applied_at,"
                        " checksum) VALUES (?, ?, ?)",
                        (version, utc_now_iso(), checksum),
                    )
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
                connection.execute("COMMIT")

        self.execute(_migrate)

    def close(self) -> None:
        if self._connection is None:
            return
        connection = self._connection
        self._connection = None
        try:
            self._executor.submit(connection.close)
        except WorkbenchError:
            pass  # executor already closed
        finally:
            self._executor.close()

    # -- execution ---------------------------------------------------------

    def execute(self, operation: Callable[[sqlite3.Connection], Any]) -> Any:
        """Run a read/autocommit closure on the executor thread."""

        connection = self._require_connection()

        def _run() -> Any:
            try:
                return operation(connection)
            except sqlite3.OperationalError as error:
                if "locked" in str(error).lower() or "busy" in str(error).lower():
                    raise WorkbenchError(
                        WorkbenchErrorCode.database_busy,
                        "工作台数据库繁忙",
                        details={"sqlite_error": str(error)},
                    ) from error
                raise

        return self._executor.submit(_run)

    def transaction(self, operation: Callable[[sqlite3.Connection], Any]) -> Any:
        """Run a closure inside one explicit BEGIN IMMEDIATE transaction."""

        connection = self._require_connection()

        def _run() -> Any:
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if "locked" in str(error).lower() or "busy" in str(error).lower():
                    raise WorkbenchError(
                        WorkbenchErrorCode.database_busy,
                        "工作台数据库繁忙",
                        details={"sqlite_error": str(error)},
                    ) from error
                raise
            try:
                result = operation(connection)
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            connection.execute("COMMIT")
            return result

        return self._executor.submit(_run)

    def _require_connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise WorkbenchError(
                WorkbenchErrorCode.store_closed, "workbench store is closed"
            )
        return self._connection

    # -- introspection used by tests and migration ------------------------

    def schema_versions(self) -> List[int]:
        return list(
            self.execute(
                lambda connection: [
                    int(row[0])
                    for row in connection.execute(
                        "SELECT version FROM schema_migrations ORDER BY version"
                    )
                ]
            )
        )
