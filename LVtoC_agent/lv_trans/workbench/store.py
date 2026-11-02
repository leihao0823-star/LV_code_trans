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

from ..application.context import AdmissionRejected, ExecutionContext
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

    def __init__(self, name: str = "workbench-store", *, execution_context=None, resource_owner=None) -> None:
        if execution_context is not None and not isinstance(execution_context, ExecutionContext):
            raise TypeError("Expected an ExecutionContext")
        self._queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._closed = threading.Event()
        self._admission = threading.Lock()
        self._context = execution_context
        self._epoch = execution_context.scope.epoch() if execution_context is not None else None
        self._canceled = threading.Event()
        self._start_complete = threading.Event()
        self._resource = None
        start_attempted = False
        if execution_context is not None:
            self._resource = execution_context.owner_resources.acquire(
                self if resource_owner is None else resource_owner,
                lambda: self._start_complete.is_set() and not self._thread.is_alive(),
                execution_context.scope, cancel_callback=self._canceled.set)
        try:
            self._check_scope()
            start_attempted = True
            self._thread.start()
        except BaseException as error:
            # An interrupted start may already own a native thread whose ident
            # is not visible yet. Only a known result permits resource release.
            if not start_attempted or self._thread.ident is not None:
                self._start_complete.set()
            error.store_executor = self
            try:
                self.close()
            except BaseException as cleanup_error:
                raise error from cleanup_error
            raise
        self._start_complete.set()

    def _check_scope(self):
        if self._context is not None and (self._canceled.is_set() or
                not self._context.scope.accepts(self._epoch)):
            raise AdmissionRejected("Store owner scope ended")

    def _reap_resource(self):
        if self._resource is not None:
            self._resource.request_close()
            self._context.owner_resources.reap()

    def _run(self) -> None:
        self._start_complete.set()
        while True:
            item = self._queue.get()
            if item is None:
                return
            operation, future, cleanup = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                if not cleanup:
                    self._check_scope()
                result = operation()
            except BaseException as error:  # propagated to the submitter
                future.set_exception(error)
            else:
                future.set_result(result)

    def submit(self, operation: Callable[[], Any], *, cleanup=False) -> Any:
        return self._enqueue(operation, cleanup=cleanup).result()

    def _enqueue(self, operation, *, cleanup=False):
        with self._admission:
            if self._closed.is_set():
                raise WorkbenchError(
                    WorkbenchErrorCode.store_closed, "workbench store is closed"
                )
            if not cleanup:
                self._check_scope()
            future: "concurrent.futures.Future[Any]" = concurrent.futures.Future()
            self._queue.put((operation, future, cleanup))
        return future

    def close(self) -> None:
        with self._admission:
            if not self._closed.is_set():
                self._closed.set()
                self._queue.put(None)
        if self._thread.ident is not None:
            self._thread.join(timeout=10)
        self._reap_resource()


class WorkbenchStore:
    """Owns the executor thread and the single sqlite3 connection on it."""

    def __init__(self, db_path: Path, *, maintenance=None, execution_context=None) -> None:
        self._db_path = Path(db_path)
        self._maintenance = maintenance
        self._close_lock = threading.RLock()
        self._storage_closing = False
        self._connection: Optional[sqlite3.Connection] = None
        try:
            self._executor = StoreExecutor(execution_context=execution_context, resource_owner=self)
        except BaseException as error:
            if hasattr(error, "store_executor"):
                self._executor = error.store_executor
                error.store_owner = self
            raise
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
            self._connection = connection
            self._apply_pragmas(connection)
            return connection

        try:
            self._executor.submit(lambda: self._guard_operation(_connect))
        except sqlite3.Error as error:
            try:
                self.close()
            except BaseException as cleanup_error:
                cleanup_error.store_owner = self
                raise error from cleanup_error
            raise WorkbenchError(
                WorkbenchErrorCode.internal,
                "无法打开工作台数据库: {}".format(error),
            ) from error
        except BaseException as error:
            try:
                self.close()
            except BaseException as cleanup_error:
                cleanup_error.store_owner = self
                raise error from cleanup_error
            raise
        try:
            self._apply_migrations()
        except BaseException as error:
            try:
                self.close()
            except BaseException as cleanup_error:
                cleanup_error.store_owner = self
                raise error from cleanup_error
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
        self._apply_schema(DB_SCHEMA_VERSION, MIGRATIONS)

    def _apply_schema(self, supported_version, migrations) -> None:
        """Apply one explicitly selected schema; the default remains v1/v2."""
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
            known = {version: checksum for version, _, checksum in migrations}
            for version, checksum in applied.items():
                if version not in known:
                    if version > supported_version:
                        raise WorkbenchError(
                            WorkbenchErrorCode.db_schema_future,
                            "数据库 schema 版本 {} 高于当前支持的 {}".format(
                                version, supported_version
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
            for version, statements, checksum in migrations:
                if version in applied:
                    continue
                connection.execute("BEGIN IMMEDIATE")
                try:
                    self._migration_admission(connection, version)
                    for statement in statements:
                        self._migration_checkpoint()
                        connection.execute(statement)
                    connection.execute(
                        "INSERT INTO schema_migrations (version, applied_at,"
                        " checksum) VALUES (?, ?, ?)",
                        (version, utc_now_iso(), checksum),
                    )
                    self._migration_checkpoint()
                except BaseException:
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                    raise
                connection.execute("COMMIT")

        self.execute(_migrate)

    def _migration_checkpoint(self):
        self._executor._check_scope()

    def _migration_admission(self, connection, version):
        self._migration_checkpoint()

    def close(self) -> None:
        with self._close_lock:
            self._storage_closing = True
            self._executor._reap_resource()
            if self._connection is not None:
                # Retain both owner and connection if physical close fails.
                self._executor.submit(self._connection.close, cleanup=True)
                self._connection = None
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

        return self._submit_operation(lambda: self._guard_operation(_run))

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
                self._executor._check_scope()
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            connection.execute("COMMIT")
            return result

        return self._submit_operation(lambda: self._guard_operation(_run))

    def _submit_operation(self, operation):
        with self._close_lock:
            self._require_connection()
            future = self._executor._enqueue(operation)
        return future.result()

    def _guard_operation(self, operation):
        if self._maintenance is None:
            return operation()
        return self._maintenance.run(operation)

    def _execute_recovery(self, operation, maintenance, permit):
        """Only the explicitly bound recovery control capability bypasses its fence."""
        if maintenance is not self._maintenance or maintenance is None:
            raise ValueError("Recovery control belongs to another store")
        connection = self._require_connection()
        return self._submit_operation(
            lambda: maintenance.control(permit, lambda: operation(connection)))

    def _require_connection(self) -> sqlite3.Connection:
        if self._connection is None or self._storage_closing:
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
