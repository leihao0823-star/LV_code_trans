"""Opt-in original-store recovery candidates; no promotion, resume or public delivery."""
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid
import weakref

from .errors import WorkbenchError, WorkbenchErrorCode
from .store import MIGRATIONS

_LOCKS = weakref.WeakValueDictionary()
_LOCKS_GUARD = threading.Lock()
_BLOCKERS = ("opt_in_participants_only", "independent_authority_log_missing",
             "resource_quarantine_unbound", "outbox_unbound", "artifact_bundles_unbound",
             "resume_policy_unselected")


def _pending():
    return WorkbenchError(WorkbenchErrorCode.migration_recovery_pending, "recovery requires explicit review")


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


@dataclass(frozen=True)
class RecoveryLimits:
    max_bytes: int
    max_rows: int
    timeout_seconds: float

    def __post_init__(self):
        if (type(self.max_bytes) is not int or self.max_bytes < 1
                or type(self.max_rows) is not int or self.max_rows < 1
                or type(self.timeout_seconds) not in (int, float)
                or not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0):
            raise ValueError("Recovery requires explicit finite limits")


class _SharedFenceLock:
    def __init__(self):
        self.lock = threading.RLock()
        self.pending = False


class MaintenanceFence:
    """Serializes opt-in in-process participants; the persistent fence has no auto-clear."""

    def __init__(self, state_path):
        self.state_path = Path(state_path).absolute()
        if self.state_path.parent.resolve() != self.state_path.parent:
            raise ValueError("Maintenance parent must be canonical")
        key = str(self.state_path).casefold()
        with _LOCKS_GUARD:
            shared = _LOCKS.get(key)
            if shared is None:
                shared = _SharedFenceLock()
                _LOCKS[key] = shared
            self._shared_lock = shared
            self._lock = shared.lock
        self._permit = None
        self._state_sha256 = None

    def _present(self):
        try:
            self.state_path.lstat()
            return True
        except FileNotFoundError:
            return False

    def run(self, operation):
        with self._lock:
            if self._shared_lock.pending or self._present():
                self._shared_lock.pending = True
                raise _pending()
            return operation()

    def enter(self):
        with self._lock:
            if self._shared_lock.pending or self._present():
                self._shared_lock.pending = True
                raise _pending()
            self._shared_lock.pending = True
            raw = _encoded(dict(version=1, state="recovery_pending", nonce=uuid.uuid4().hex))
            with self.state_path.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            self._state_sha256 = _sha(raw)
            self._permit = object()
            return self._permit

    def control(self, permit, operation):
        with self._lock:
            if permit is not self._permit or permit is None:
                raise _pending()
            _file(self.state_path, 1024)
            if _sha(_read_bounded(self.state_path, 1024)) != self._state_sha256:
                raise _pending()
            return operation()


@dataclass(frozen=True)
class RecoverySnapshot:
    folder: Path
    manifest_sha256: str
    permit: object = field(repr=False, compare=False)
    maintenance: object = field(repr=False, compare=False)
    store: object = field(repr=False, compare=False)


@dataclass(frozen=True)
class RecoveryCandidate:
    status: str
    candidate_file: str = ""
    blockers: tuple = _BLOCKERS
    resume_allowed: bool = field(default=False, init=False)
    export_allowed: bool = field(default=False, init=False)


def _file(path, max_bytes):
    path = Path(path)
    stat = path.lstat()
    if (not path.is_file() or path.is_symlink() or path.resolve() != path.absolute()
            or getattr(stat, "st_file_attributes", 0) & 0x400 or stat.st_nlink != 1
            or stat.st_size > max_bytes):
        raise _pending()
    return stat


def _read_bounded(path, max_bytes):
    before = _file(path, max_bytes)
    with Path(path).open("rb") as stream:
        raw = stream.read(max_bytes + 1)
        after = os.fstat(stream.fileno())
    final = _file(path, max_bytes)
    identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)
    if (len(raw) > max_bytes or identity(before) != identity(after)
            or identity(after) != identity(final) or len(raw) != final.st_size):
        raise _pending()
    return raw


def _canonical_sql(text):
    # Preserve token boundaries and quoted contents while ignoring formatting.
    tokens, index = [], 0
    while index < len(text):
        char = text[index]
        if char.isspace():
            index += 1
            continue
        start = index
        if char in ("'", '"', "\x60", "["):
            closing = "]" if char == "[" else char
            index += 1
            while index < len(text):
                if text[index] == closing:
                    index += 1
                    if index < len(text) and text[index] == closing:
                        index += 1
                        continue
                    break
                index += 1
            tokens.append(text[start:index])
        elif char.isalnum() or char == "_":
            index += 1
            while index < len(text) and (text[index].isalnum() or text[index] == "_"):
                index += 1
            tokens.append(text[start:index].lower())
        else:
            tokens.append(char)
            index += 1
    return json.dumps(tokens, ensure_ascii=False)


def _descriptor(connection):
    return [(kind, name, table, _canonical_sql(sql or ""))
            for kind, name, table, sql in connection.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master "
                "WHERE name NOT GLOB 'sqlite_*' ORDER BY type,name")]


def _schema(connection):
    migration_table = connection.execute(
        "SELECT type,sql FROM sqlite_master WHERE name='schema_migrations'").fetchone()
    expected_table = "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, checksum TEXT NOT NULL)"
    if (migration_table is None or migration_table[0] != "table"
            or _canonical_sql(migration_table[1] or "") != _canonical_sql(expected_table)):
        raise _pending()
    applied = list(connection.execute(
        "SELECT version,checksum FROM schema_migrations ORDER BY version LIMIT ?",
        (len(MIGRATIONS) + 1,)))
    known = {version: checksum for version, _, checksum in MIGRATIONS}
    versions = tuple(row[0] for row in applied)
    expected_versions = tuple(version for version, unused, unused_checksum in MIGRATIONS)
    if (not versions or any(type(version) is not int for version in versions)
            or versions != expected_versions[:len(versions)]
            or len(versions) > len(expected_versions)):
        raise _pending()
    for version, checksum in applied:
        if version not in known or checksum != known[version]:
            raise _pending()
    reference = sqlite3.connect(":memory:")
    try:
        reference.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, checksum TEXT NOT NULL)")
        for version, statements, unused in MIGRATIONS:
            if version in versions:
                for statement in statements:
                    reference.execute(statement)
        descriptor = _descriptor(connection)
        if descriptor != _descriptor(reference):
            raise _pending()
    finally:
        reference.close()
    return versions, _sha(_encoded(descriptor))


def _tick(deadline):
    if time.monotonic() > deadline:
        raise TimeoutError("Recovery time budget exhausted")


def _inspect(connection, limits, deadline):
    connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
    try:
        versions, schema_sha256 = _schema(connection)
        if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise _pending()
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise _pending()
        tables = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*' ORDER BY name")]
        digest = hashlib.sha256()
        total_rows = total_bytes = 0
        for table in tables:
            _tick(deadline)
            rows = []
            quoted = table.replace('"', '""')
            for row in connection.execute('SELECT * FROM "{}"'.format(quoted)):
                _tick(deadline)
                total_rows += 1
                encoded = _encoded([["blob", value.hex()] if type(value) is bytes else
                                    [type(value).__name__, value] for value in row])
                total_bytes += len(encoded)
                if total_rows > limits.max_rows or total_bytes > limits.max_bytes:
                    raise _pending()
                rows.append(encoded)
            digest.update(_encoded(table))
            ordered = sorted(rows)
            _tick(deadline)
            for encoded in ordered:
                _tick(deadline)
                digest.update(len(encoded).to_bytes(8, "big"))
                digest.update(encoded)
        tips = []
        for request_id, sequence in connection.execute("SELECT request_id,last_sequence FROM runs ORDER BY request_id"):
            first, last, count = connection.execute(
                "SELECT MIN(sequence),MAX(sequence),COUNT(*) FROM run_events WHERE request_id=?",
                (request_id,)).fetchone()
            if (count and (first != 1 or last != count)) or sequence != (last or 0):
                raise _pending()
            tips.append([request_id, sequence])
        _tick(deadline)
        return dict(schema_versions=list(versions), schema_sha256=schema_sha256,
                    logical_sha256=digest.hexdigest(), rows=total_rows, event_tips=tips)
    finally:
        connection.set_progress_handler(None, 0)


def diagnose_database(path, *, limits):
    """Read a standalone frozen file only; never instantiate or migrate a store."""
    if type(limits) is not RecoveryLimits:
        raise TypeError("Expected RecoveryLimits")
    path = Path(path).absolute()
    _file(path, limits.max_bytes)
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise _pending()
    before = _read_bounded(path, limits.max_bytes)
    connection = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        result = _inspect(connection, limits, time.monotonic() + limits.timeout_seconds)
    finally:
        connection.close()
    _file(path, limits.max_bytes)
    if _read_bounded(path, limits.max_bytes) != before:
        raise _pending()
    result["database_sha256"] = _sha(before)
    return result


def _backup(connection, path, limits, deadline):
    if path.exists():
        raise FileExistsError(str(path))
    page_size = connection.execute("PRAGMA page_size").fetchone()[0]
    page_count = connection.execute("PRAGMA page_count").fetchone()[0]
    if (type(page_size) is not int or type(page_count) is not int
            or page_size < 1 or page_count < 0 or page_size * page_count > limits.max_bytes):
        raise _pending()
    _tick(deadline)
    destination = sqlite3.connect(str(path), isolation_level=None)
    try:
        def progress(status, remaining, total):
            if total * page_size > limits.max_bytes:
                raise _pending()
            _tick(deadline)
        connection.backup(destination, pages=64, progress=progress, sleep=0.01)
    finally:
        destination.close()
    _file(path, limits.max_bytes)


def capture_store(store, maintenance, folder, *, limits, task_plan=None):
    """Freeze participating store callbacks, then capture an original-schema DB candidate."""
    if type(maintenance) is not MaintenanceFence or type(limits) is not RecoveryLimits:
        raise TypeError("Expected explicit recovery control and limits")
    if maintenance is not store._maintenance:
        raise ValueError("Store did not opt into this maintenance control")
    if task_plan is not None:
        from lv_trans.application.task_plan import TaskPlan
        if type(task_plan) is not TaskPlan:
            raise TypeError("Expected a TaskPlan")
    folder = Path(folder).absolute()
    if folder.parent.resolve() != folder.parent or folder.exists():
        raise ValueError("Expected a new canonical candidate directory")
    permit = maintenance.enter()
    folder.mkdir()
    database = folder / "database.sqlite"
    deadline = time.monotonic() + limits.timeout_seconds
    def capture(connection):
        if connection.in_transaction:
            raise _pending()
        connection.execute("BEGIN")
        try:
            observed = _inspect(connection, limits, deadline)
            if task_plan is not None and connection.execute(
                    "SELECT 1 FROM runs WHERE request_id=?", (task_plan.request_id,)).fetchone() is None:
                raise _pending()
            _backup(connection, database, limits, deadline)
        finally:
            connection.execute("ROLLBACK")
        return observed
    observed = store._execute_recovery(capture, maintenance, permit)
    saved = diagnose_database(database, limits=limits)
    if observed != {key: value for key, value in saved.items() if key != "database_sha256"}:
        raise _pending()
    files = {"database.sqlite": saved["database_sha256"]}
    if task_plan is not None:
        raw = task_plan.to_json().encode("utf-8")
        if len(raw) > limits.max_bytes:
            raise _pending()
        with (folder / "task-plan.json").open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        files["task-plan.json"] = _sha(raw)
    manifest = dict(version=1, observation=observed, files=files,
                    resume_allowed=False, export_allowed=False, blockers=list(_BLOCKERS))
    raw = _encoded(manifest)
    with (folder / "manifest.json").open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    return RecoverySnapshot(folder, _sha(raw), permit, maintenance, store)


def assess_candidate(store, snapshot, destination, *, limits):
    """Copy only an unchanged trusted snapshot to a new candidate; never replace the store."""
    if type(snapshot) is not RecoverySnapshot or type(limits) is not RecoveryLimits:
        raise TypeError("Expected bound recovery snapshot and limits")
    if snapshot.store is not store:
        raise ValueError("Snapshot belongs to another store")
    manifest_path = snapshot.folder / "manifest.json"
    _file(manifest_path, limits.max_bytes)
    raw = _read_bounded(manifest_path, limits.max_bytes)
    if _sha(raw) != snapshot.manifest_sha256:
        raise _pending()
    manifest = json.loads(raw)
    if manifest["version"] != 1 or set(manifest["files"]) not in (
            {"database.sqlite"}, {"database.sqlite", "task-plan.json"}):
        raise _pending()
    for name, digest in manifest["files"].items():
        path = snapshot.folder / name
        _file(path, limits.max_bytes)
        if _sha(_read_bounded(path, limits.max_bytes)) != digest:
            raise _pending()
    if "task-plan.json" in manifest["files"]:
        from lv_trans.application.task_plan import TaskPlan
        TaskPlan.from_json(_read_bounded(snapshot.folder / "task-plan.json", limits.max_bytes).decode("utf-8"))
    original = diagnose_database(snapshot.folder / "database.sqlite", limits=limits)
    if {k: v for k, v in original.items() if k != "database_sha256"} != manifest["observation"]:
        raise _pending()
    destination = Path(destination).absolute()
    if destination.parent.resolve() != destination.parent or destination.exists():
        raise ValueError("Expected a new canonical candidate file")
    deadline = time.monotonic() + limits.timeout_seconds
    def assess(connection):
        if connection.in_transaction:
            raise _pending()
        connection.execute("BEGIN")
        try:
            if _inspect(connection, limits, deadline) != manifest["observation"]:
                return RecoveryCandidate("recovery_pending", blockers=("new_facts_or_state",) + _BLOCKERS)
            source = sqlite3.connect((snapshot.folder / "database.sqlite").as_uri() + "?mode=ro&immutable=1", uri=True)
            try:
                _backup(source, destination, limits, deadline)
            finally:
                source.close()
        finally:
            connection.execute("ROLLBACK")
        copied = diagnose_database(destination, limits=limits)
        if {k: v for k, v in copied.items() if k != "database_sha256"} != manifest["observation"]:
            raise _pending()
        return RecoveryCandidate("candidate_ready", str(destination))
    return store._execute_recovery(assess, snapshot.maintenance, snapshot.permit)
