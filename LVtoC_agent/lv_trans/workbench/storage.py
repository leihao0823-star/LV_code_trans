"""Owned file lifecycle, independent of conversation persistence and tool policy.

Paths stay stable when a workspace becomes an expiring cache or a retained
deliverable. Only catalogued objects are collected. Legacy/foreign files are
never enrolled by guessing names, and an OS lock fences concurrent processes.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from ..common.atomic import _atomic_write_text as atomic_write_text, _atomic_write_bytes
from ..common.output import bind_output_root, unbind_output_root
from .errors import WorkbenchError, WorkbenchErrorCode
from .locking import SingleInstanceLock


@dataclass(frozen=True)
class StoragePolicy:
    cache_max_bytes: int = 512 * 1024 * 1024
    cache_max_files: int = 2000
    cache_max_units: int = 256
    cache_ttl_seconds: int = 7 * 86400
    workspace_max_bytes: int = 512 * 1024 * 1024
    workspace_max_files: int = 8000
    active_max_bytes: int = 1024 * 1024 * 1024
    active_max_units: int = 64
    orphan_grace_seconds: int = 86400
    sweep_max_units: int = 64
    sweep_max_seconds: int = 2
    sweep_max_files: int = 256

    def __post_init__(self) -> None:
        for key, value in asdict(self).items():
            if type(value) is not int or value < 1 or value > 2 ** 50:
                raise ValueError("Invalid storage policy: " + key)
        if self.workspace_max_bytes > self.active_max_bytes:
            raise ValueError("Workspace budget exceeds active budget")


def _identity(path: Path) -> tuple:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
        raise OSError("Storage path contains a reparse point")
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def _ancestors(path: Path) -> None:
    for part in reversed((path,) + tuple(path.parents)):
        try:
            _identity(part)
        except FileNotFoundError:
            continue


def default_storage_root(data_dir: Path, *, isolated: bool = False) -> Path:
    return data_dir / "runtime"


def legacy_storage_root(data_dir: Path) -> Optional[Path]:
    if not os.environ.get("LOCALAPPDATA"):
        return None
    import hashlib
    profile = hashlib.sha256(os.path.normcase(str(data_dir.resolve())).encode("utf-8")).hexdigest()[:16]
    return Path(os.environ["LOCALAPPDATA"]) / "LVAgent" / "runtime" / profile


def relocate_storage_root(data_dir: Path, lock: SingleInstanceLock) -> tuple:
    """Move the existing catalog and objects together, under the workbench lock."""
    lock.require("迁移受管运行目录")
    current = default_storage_root(data_dir)
    legacy = legacy_storage_root(data_dir)
    if legacy is None or current == legacy:
        return current, None
    _ancestors(current)
    _ancestors(legacy)
    if legacy.is_dir():
        _ancestors(legacy / "catalog.sqlite")
        _ancestors(legacy / "objects")
        if not (legacy / "catalog.sqlite").is_file() or not (legacy / "objects").is_dir():
            return current, None
        if current.exists():
            raise OSError("新旧受管运行目录同时存在，无法安全合并")
        # A same-volume rename retains catalog inode bindings and is atomic.
        # On failure (e.g. redirected roaming storage), keep using the old
        # catalog rather than starting with an empty one.
        try:
            legacy.rename(current)
        except OSError:
            return legacy, None
        for directory in (legacy.parent, legacy.parent.parent):
            try:
                directory.rmdir()
            except OSError:
                break
    return current, legacy


class ManagedStorage:
    """Serial catalog + leases + bounded collection; no global temp scanning."""

    def __init__(self, root: Path, *, policy: Optional[StoragePolicy] = None,
                 clock: Callable[[], float] = time.time, maintenance_seconds: float = 30,
                 previous_root: Optional[Path] = None) -> None:
        self.root = Path(os.path.abspath(str(root)))
        _ancestors(self.root)
        self._previous_objects = (Path(os.path.abspath(str(previous_root))) / "objects"
                                  if previous_root is not None else None)
        self.root.mkdir(parents=True, exist_ok=True)
        self.objects = self.root / "objects"
        _ancestors(self.objects)
        self.objects.mkdir(exist_ok=True)
        self._root_identity = _identity(self.root)
        self._objects_identity = _identity(self.objects)
        self._lock = threading.RLock()
        # Foreground admission never waits for the whole collector/catalog lock.
        # Only an already-started individual filesystem operation can finish first.
        self._activity_lock = threading.Lock()
        self._delete_lock = threading.Lock()
        self._activities: Dict[str, Optional[Callable[[], bool]]] = {}
        self._activity_busy = threading.Event()
        self._wake = threading.Event()
        self._owner_lock = SingleInstanceLock(self.root / "owner.lock")
        if not self._owner_lock.acquire():
            raise WorkbenchError(WorkbenchErrorCode.instance_locked, "存储目录正在被其他实例使用")
        self._clock = clock
        self._session = uuid.uuid4().hex
        self._leases: Dict[str, int] = {}
        self._pending: Dict[str, tuple] = {}
        self._file_sizes: Dict[str, dict] = {}
        self._sweep_after = None
        self._closed = False
        self._stop = threading.Event()
        self._thread = None
        self._last_failure = False
        self._binding = None
        try:
            catalog = self.root / "catalog.sqlite"
            _ancestors(catalog)
            self._db = sqlite3.connect(str(catalog), check_same_thread=False, isolation_level=None)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA journal_mode=DELETE")
            self._db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError("Unsupported storage catalog version")
            self._db.execute("CREATE TABLE IF NOT EXISTS policy (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, value TEXT NOT NULL)")
            self._db.execute("CREATE TABLE IF NOT EXISTS units (id TEXT PRIMARY KEY, role TEXT NOT NULL, owner TEXT NOT NULL, session TEXT NOT NULL, created REAL NOT NULL, accessed REAL NOT NULL, bytes INTEGER NOT NULL, files INTEGER NOT NULL, identity TEXT NOT NULL)")
            self._db.execute("CREATE INDEX IF NOT EXISTS units_role_access ON units(role,accessed,id)")
            self._db.execute("CREATE TABLE IF NOT EXISTS material_seals (unit_id TEXT NOT NULL, member TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(unit_id,member))")
            self._db.execute("CREATE TRIGGER IF NOT EXISTS drop_unit_seals AFTER DELETE ON units BEGIN DELETE FROM material_seals WHERE unit_id=OLD.id; END")
            self._db.execute("PRAGMA user_version=1")
            row = self._db.execute("SELECT value FROM policy WHERE id=1").fetchone()
            if row is None:
                self.policy = policy or StoragePolicy()
                self._db.execute("INSERT INTO policy VALUES (1,1,?)", (json.dumps(asdict(self.policy)),))
            else:
                self.policy = StoragePolicy(**json.loads(row[0]))
            # Previous process cannot still own this catalog's OS lock. Its
            # interrupted writers get a grace period, rather than being active forever.
            self._db.execute("UPDATE units SET role='orphan' WHERE role IN ('active','creating') AND session<>?", (self._session,))
            self._binding = bind_output_root(self.objects, _OutputWriter(self))
            initial_sweep = self.collect()
            if maintenance_seconds > 0:
                if initial_sweep["pending"]:
                    self._wake.set()
                self._thread = threading.Thread(target=self._maintain,
                    args=(maintenance_seconds,), name="lvagent-storage", daemon=True)
                self._thread.start()
        except BaseException:
            if self._binding is not None:
                unbind_output_root(self._binding)
            if hasattr(self, "_db"):
                self._db.close()
            self._owner_lock.release()
            raise

    def _maintain(self, seconds: float) -> None:
        delay = seconds
        while not self._stop.is_set():
            self._wake.wait(delay)
            self._wake.clear()
            if self._stop.is_set():
                break
            delay = seconds
            try:
                result = self.collect()
                if result["pending"] and (result["freed_files"] or result["removed_units"]):
                    delay = min(seconds, 0.1)
            except Exception:
                self._last_failure = True  # No paths, messages or secrets in logs.

    def begin_activity(self) -> "StorageActivity":
        with self._activity_lock:
            if self._closed:
                raise WorkbenchError(WorkbenchErrorCode.store_closed, "存储服务已关闭")
            token = uuid.uuid4().hex
            self._activities[token] = None
            self._activity_busy.set()
        with self._delete_lock:
            pass  # Drain the one already-started operation before task admission.
        return StorageActivity(self, token)

    def _finish_activity(self, token: str, released: Callable[[], bool]) -> None:
        with self._activity_lock:
            if token not in self._activities or self._activities[token] is not None:
                return
            self._activities[token] = released
        self._wake.set()  # Resume promptly when the last real owner has released.

    def _refresh_activities(self) -> None:
        with self._activity_lock:
            pending = tuple(self._activities.items())
        for token, probe in pending:
            if probe is None:
                continue
            try:
                released = probe() is True
            except Exception:
                released = False
            if released:
                with self._activity_lock:
                    if self._activities.get(token) is probe:
                        del self._activities[token]
        with self._activity_lock:
            if not self._activities:
                self._activity_busy.clear()

    def _remove_idle(self, path: Path, *, directory: bool = False) -> bool:
        with self._delete_lock:
            if self._activity_busy.is_set():
                return False
            if directory:
                path.rmdir()
            else:
                path.unlink()
            return True

    def _guard(self) -> None:
        if self._closed:
            raise WorkbenchError(WorkbenchErrorCode.store_closed, "存储服务已关闭")
        _ancestors(self.objects)
        if _identity(self.root) != self._root_identity or _identity(self.objects) != self._objects_identity:
            raise OSError("Storage root changed")

    def _row(self, unit_id: str) -> Any:
        return self._db.execute("SELECT * FROM units WHERE id=?", (unit_id,)).fetchone()

    def _path(self, row: Any) -> Path:
        self._guard()
        if len(row["id"]) != 32 or any(c not in "0123456789abcdef" for c in row["id"]):
            raise OSError("Invalid owned object")
        path = self.objects / row["id"]
        try:
            identity = tuple(json.loads(row["identity"]))
        except (TypeError, ValueError):
            raise OSError("Owned object binding is invalid") from None
        if identity != _identity(path):
            raise OSError("Owned object changed")
        marker = path / ".lvagent-owned.json"
        if row["role"] != "deleting" or marker.exists():
            _identity(marker)
            try:
                with marker.open("rb") as stream:
                    data = stream.read(4097)
                valid = len(data) <= 4096 and json.loads(data.decode("utf-8")) == {"schema": 1, "id": row["id"]}
            except (UnicodeError, ValueError):
                valid = False
            if not valid:
                raise OSError("Owned object marker changed")
        return path

    def _inventory(self, row: Any) -> tuple:
        root = self._path(row)
        files, directories, total = [], [], 0
        todo = [root]
        # Bound even malformed/foreign trees. Oversized trees are protected and
        # surfaced, never followed indefinitely by a maintenance thread.
        while todo:
            base = todo.pop()
            self._path(row)
            for entry in base.iterdir():
                identity = _identity(entry)
                if stat.S_ISDIR(identity[2]):
                    directories.append((entry, identity))
                    todo.append(entry)
                elif stat.S_ISREG(identity[2]):
                    files.append((entry, identity))
                    total += entry.stat().st_size
                else:
                    raise OSError("Unsupported storage member")
                if len(files) + len(directories) > max(10000, self.policy.workspace_max_files * 4):
                    raise OSError("Storage inventory limit exceeded")
        return root, files, directories, total

    def _measure(self, row: Any) -> tuple:
        _, files, _, size = self._inventory(row)
        self._db.execute("UPDATE units SET bytes=?,files=? WHERE id=?", (size, len(files), row["id"]))
        if row["role"] == "active":
            self._file_sizes[row["id"]] = {str(path): path.stat().st_size for path, _ in files}
        return size, len(files)

    def _cache_usage(self) -> tuple:
        return tuple(self._db.execute("""
            SELECT COALESCE(SUM(bytes),0),COALESCE(SUM(files),0),COUNT(*)
            FROM units WHERE role='cache'
        """).fetchone())

    def _transient_usage(self) -> tuple:
        # Retired units are unavailable for reuse but still occupy disk until swept.
        return tuple(self._db.execute("""
            SELECT COALESCE(SUM(bytes),0),COUNT(*) FROM units
            WHERE role IN ('active','orphan','creating','deleting')
        """).fetchone())

    def begin(self, owner: str) -> "StorageWorkspace":
        with self._lock:
            self._guard()
            self.collect()
            cached_bytes, cached_files, cached_units = self._cache_usage()
            if (cached_bytes > self.policy.cache_max_bytes or cached_files > self.policy.cache_max_files
                    or cached_units > self.policy.cache_max_units):
                self._quota()
            unit_id = uuid.uuid4().hex
            marker = json.dumps({"schema": 1, "id": unit_id})
            transient_bytes, transient_units = self._transient_usage()
            if (transient_bytes + len(marker) > self.policy.active_max_bytes
                    or transient_units >= self.policy.active_max_units):
                self._quota()
            path = self.objects / unit_id
            self._db.execute("INSERT INTO units VALUES (?,?,?,?,?,?,?,?,?)",
                (unit_id, "creating", owner, self._session, self._clock(), self._clock(), 0, 0, "[]"))
            try:
                path.mkdir()
                self._db.execute("UPDATE units SET identity=? WHERE id=?", (json.dumps(_identity(path)), unit_id))
                atomic_write_text(path / ".lvagent-owned.json", marker)
                self._db.execute("UPDATE units SET role='active' WHERE id=?", (unit_id,))
                self._leases[unit_id] = 1
                self._measure(self._row(unit_id))
            except BaseException:
                # A committed creating row bounds interrupted allocations; unknown
                # or marker-less roots remain protected, never silently adopted.
                self._leases.pop(unit_id, None)
                self._file_sizes.pop(unit_id, None)
                self._db.execute("UPDATE units SET role='orphan' WHERE id=?", (unit_id,))
                raise
            return StorageWorkspace(self, unit_id, path)

    @staticmethod
    def _quota() -> None:
        raise WorkbenchError(WorkbenchErrorCode.storage_quota, "中间文件达到存储限额；请清理缓存或调整存储设置后重试")

    def checkpoint(self, unit_id: str, *, extra_bytes: int = 0, extra_files: int = 0) -> None:
        with self._lock:
            row = self._row(unit_id)
            if row is None or row["role"] != "active" or not self._leases.get(unit_id, 0):
                raise OSError("Workspace has no active writer")
            self._measure(row)
            self._admit(self._row(unit_id), extra_bytes, extra_files)

    @contextmanager
    def temporary_outputs(self, unit_id: str):
        """Charge external outputs, then release them atomically with quota scans."""
        cleanup = ExitStack()
        try:
            yield cleanup
        finally:
            with self._lock:
                try:
                    self.checkpoint(unit_id)
                finally:
                    try:
                        cleanup.close()
                    finally:
                        self.checkpoint(unit_id)

    def _admit(self, row: Any, extra_bytes: int, extra_files: int) -> None:
        if row["role"] != "active" or not self._leases.get(row["id"], 0):
            raise OSError("Workspace has no active writer")
        transient_bytes, _ = self._transient_usage()
        for metric, requested, limit, label in (
            ("workspace_max_files", row["files"] + extra_files, self.policy.workspace_max_files, "本轮工作区文件数"),
            ("workspace_max_bytes", row["bytes"] + extra_bytes, self.policy.workspace_max_bytes, "本轮工作区字节数"),
            ("active_max_bytes", transient_bytes + extra_bytes, self.policy.active_max_bytes, "活动存储总字节数"),
        ):
            if requested > limit:
                raise WorkbenchError(WorkbenchErrorCode.storage_quota,
                    "中间文件达到存储限额：{}需要 {}，上限 {}。".format(label, requested, limit),
                    {"metric": metric, "requested": requested, "limit": limit})

    def write_text(self, unit_id: str, path: Path, text: str, *, encoding: str = "utf-8", commit_guard=None) -> int:
        if encoding.lower().replace("-", "") != "utf8":
            raise ValueError("Managed text must use UTF-8")
        self._write(unit_id, path, text, binary=False, commit_guard=commit_guard)
        return len(text)

    def write_bytes(self, unit_id: str, path: Path, data) -> int:
        data = memoryview(data).tobytes()
        self._write(unit_id, path, data, binary=True)
        return len(data)

    def _write(self, unit_id: str, path: Path, data, *, binary: bool, commit_guard=None) -> None:
        with self._lock:
            row = self._row(unit_id)
            root = self._path(row)
            path = Path(os.path.abspath(str(path)))
            path.relative_to(root)
            _ancestors(path)
            known = self._file_sizes.get(unit_id)
            if known is None:
                self.checkpoint(unit_id)
                known = self._file_sizes[unit_id]
            # O(1) admission for managed writes; full scans belong at producer
            # boundaries. A new external producer's destination is reconciled
            # before replacing it, without rescanning an entire batch per file.
            exists = path.exists()
            if ((exists and (str(path) not in known or path.stat().st_size != known[str(path)]))
                    or (not exists and str(path) in known)):
                self.checkpoint(unit_id)
                known = self._file_sizes[unit_id]
            row = self._row(unit_id)
            old_size = known.get(str(path), 0)
            existed = str(path) in known
            length = len(data) if binary else len(data.encode("utf-8"))
            # Account for old+temporary new bytes at the atomic replace peak.
            self._admit(row, length, 1)
            try:
                if binary:
                    _atomic_write_bytes(path, data, commit_guard=commit_guard)
                else:
                    atomic_write_text(path, data, commit_guard=commit_guard)
            except BaseException:
                try:
                    self._measure(row)  # Include a cleanup-failed atomic temporary.
                except OSError:
                    pass
                raise
            known[str(path)] = length
            self._db.execute("UPDATE units SET bytes=bytes+?,files=files+? WHERE id=?",
                (length - old_size, int(not existed), unit_id))

    def finish(self, unit_id: str, *, retained: bool = False, discard: bool = False,
               released: Callable[[], bool] = lambda: True, on_released=None) -> None:
        with self._lock:
            row = self._row(unit_id)
            if row is None or row["role"] != "active" or row["session"] != self._session or unit_id in self._pending:
                return
            self._pending[unit_id] = (released, retained, discard, on_released)
            self._settle(only=unit_id)  # Account for this producer; do not collect others.
            self.collect()

    def _settle(self, *, only: Optional[str] = None) -> None:
        for unit_id, (probe, retained, discard, on_released) in list(self._pending.items()):
            if only is not None and unit_id != only:
                continue
            if only is None and self._activity_busy.is_set():
                break
            try:
                if probe() is not True:
                    continue
            except Exception:
                continue
            row = self._row(unit_id)
            accessed = self._clock()
            try:
                size, files = self._measure(row)
                role = "retained" if retained else "cache"
                if not retained and (discard or files <= 1 or size > self.policy.workspace_max_bytes or files > self.policy.workspace_max_files):
                    role = "deleting"
            except OSError:
                # The writer is known released, even if its files were changed.
                # Protect the changed object and report collection failure, but
                # do not invent a live physical owner or hold old readers forever.
                role = "retained" if retained else "orphan"
                accessed -= self.policy.orphan_grace_seconds
            self._db.execute("UPDATE units SET role=?,accessed=? WHERE id=?", (role, accessed, unit_id))
            if on_released is not None:
                on_released()
            self._leases[unit_id] -= 1
            if not self._leases[unit_id]:
                del self._leases[unit_id]
            del self._pending[unit_id]
            self._file_sizes.pop(unit_id, None)

    def resolve_history_path(self, path: Path) -> Path:
        if self._previous_objects is not None and path.is_absolute() and ".." not in path.parts:
            try:
                relative = path.relative_to(self._previous_objects)
            except ValueError:
                return path
            return self.objects / relative
        return path

    def unit_for_path(self, path: Path) -> Optional[str]:
        try:
            relative = Path(os.path.abspath(str(path))).relative_to(self.objects)
        except ValueError:
            return None
        return relative.parts[0] if relative.parts else None

    def artifact_binding(self, path: Path, request_id: str) -> Optional[str]:
        unit_id = self.unit_for_path(path)
        if unit_id is None:
            return None
        with self._lock:
            row = self._row(unit_id)
            if row is None or row["owner"] != request_id or row["role"] == "deleting":
                raise WorkbenchError(WorkbenchErrorCode.forbidden, "产物不属于当前存储请求")
            self._path(row)
            return unit_id

    def state(self, unit_id: str) -> str:
        with self._lock:
            self._guard()
            row = self._row(unit_id)
            if row is None or row["role"] == "deleting" or not (self.objects / unit_id).exists():
                return "expired"
            return row["role"]

    def seal_material(self, unit_id: str, path: Path, content: bytes) -> None:
        """Bind the exact producer bytes in the catalog while it still owns the writer."""
        import hashlib
        with self._lock:
            row = self._row(unit_id)
            if row is None or row["role"] != "active" or row["session"] != self._session or not self._leases.get(unit_id):
                raise OSError("Cache material requires an active producer")
            relative = Path(path).relative_to(self._path(row))
            _ancestors(path)
            if path.read_bytes() != content:
                raise OSError("Cache material changed before sealing")
            self._db.execute("INSERT OR REPLACE INTO material_seals VALUES (?,?,?)",
                             (unit_id, relative.as_posix(), hashlib.sha256(content).hexdigest()))

    def read_sealed_material(self, path: Path, *, limit: int) -> bytes:
        import hashlib
        path = Path(path)
        unit_id = self.unit_for_path(path)
        with self._lock:
            row = self._row(unit_id)
            if row is None or row["role"] == "deleting" or not self._leases.get(unit_id):
                raise OSError("Cache material requires a live reader")
            relative = path.relative_to(self._path(row))
            expected = self._db.execute("SELECT digest FROM material_seals WHERE unit_id=? AND member=?",
                                        (unit_id, relative.as_posix())).fetchone()
        _ancestors(path)
        if expected is None:
            raise ValueError("Unsealed cache material")
        with path.open("rb") as reader:
            content = reader.read(limit + 1)
        if len(content) > limit or hashlib.sha256(content).hexdigest() != expected[0]:
            raise ValueError("Cache material bytes changed or exceeded the limit")
        return content

    @contextmanager
    def borrow_latest(self, relative: str, *, sealed: bool = False):
        """Borrow a producer's known relative material, never enroll a path.

        Search is bounded and only catalogued cache/retained units qualify.
        Callers still validate source freshness and parse the material contract.
        """
        member = Path(relative)
        if member.anchor or not member.parts or ".." in member.parts:
            raise ValueError("Cache material must be a relative member")
        selected, held = None, None
        with self._lock:
            self._guard()
            rows = self._db.execute("SELECT * FROM units WHERE role IN ('cache','retained') ORDER BY created DESC LIMIT ?",
                (self.policy.cache_max_units,)).fetchall()
            for row in rows:
                if sealed and self._db.execute("SELECT 1 FROM material_seals WHERE unit_id=? AND member=?",
                                               (row["id"], member.as_posix())).fetchone() is None:
                    continue
                lease = self.lease(row["id"])
                entered = False
                try:
                    candidate = self._path(row) / member
                    _ancestors(candidate)
                    if not stat.S_ISDIR(_identity(candidate)[2]) and not stat.S_ISREG(_identity(candidate)[2]):
                        continue
                    lease.__enter__()
                    entered = True
                except (OSError, WorkbenchError):
                    if entered:
                        lease.__exit__(None, None, None)
                    continue
                selected, held = candidate, lease
                break
        try:
            yield selected
        finally:
            if held is not None:
                held.__exit__(None, None, None)

    @contextmanager
    def lease(self, unit_id: str):
        with self._lock:
            row = self._row(unit_id)
            if row is None or row["role"] == "deleting":
                raise WorkbenchError(WorkbenchErrorCode.artifact_expired, "解析缓存已过期或被清理，请重新解析；需要长期保留时请选择保留结果")
            try:
                self._path(row)
            except FileNotFoundError:
                raise WorkbenchError(WorkbenchErrorCode.artifact_expired, "解析缓存已不可用，请重新解析") from None
            except OSError:
                raise WorkbenchError(WorkbenchErrorCode.artifact_changed, "产物所属存储目录或标记已变化，请检查文件后重新生成") from None
            self._leases[unit_id] = self._leases.get(unit_id, 0) + 1
            self._db.execute("UPDATE units SET accessed=? WHERE id=?", (self._clock(), unit_id))
        try:
            yield
        finally:
            with self._lock:
                self._leases[unit_id] -= 1
                if not self._leases[unit_id]:
                    del self._leases[unit_id]

    def retain(self, unit_id: str) -> None:
        with self.lease(unit_id), self._lock:
            if self._row(unit_id)["role"] not in ("cache", "retained", "orphan"):
                raise WorkbenchError(WorkbenchErrorCode.active_run_exists, "请等待任务结束后保留结果")
            self._db.execute("UPDATE units SET role='retained' WHERE id=? AND role IN ('cache','orphan')", (unit_id,))

    def release(self, unit_id: str) -> None:
        with self.lease(unit_id), self._lock:
            if self._row(unit_id)["role"] not in ("cache", "retained"):
                raise WorkbenchError(WorkbenchErrorCode.active_run_exists, "请等待任务结束后调整结果保留")
            self._db.execute("UPDATE units SET role='cache',accessed=? WHERE id=?", (self._clock(), unit_id))

    def _delete(self, row: Any, budget: dict, deadline: float) -> tuple:
        root = self._path(row)
        self._db.execute("UPDATE units SET role='deleting' WHERE id=?", (row["id"],))
        row = self._row(row["id"])
        size, files = 0, 0
        def remove(directory: Path) -> bool:
            nonlocal size, files
            _ancestors(directory)
            _identity(directory)
            with os.scandir(str(directory)) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    if path == root / ".lvagent-owned.json":
                        continue
                    if self._activity_busy.is_set() or time.monotonic() >= deadline:
                        return False
                    self._path(row)
                    _ancestors(path)
                    identity = _identity(path)
                    if stat.S_ISDIR(identity[2]):
                        if not remove(path):
                            return False
                        if _identity(path) != identity:
                            raise OSError("Storage directory changed during collection")
                        if not self._remove_idle(path, directory=True):
                            return False
                    elif stat.S_ISREG(identity[2]):
                        if budget["remaining"] <= 0:
                            return False
                        budget["remaining"] -= 1
                        length = path.stat().st_size
                        if _identity(path) != identity:
                            raise OSError("Storage member changed during collection")
                        if not self._remove_idle(path):
                            return False
                        size += length
                        files += 1
                    else:
                        raise OSError("Unsupported storage member")
            return True
        try:
            complete = remove(root)
            if complete:
                marker = root / ".lvagent-owned.json"
                self._path(row)
                if marker.exists():
                    if budget["remaining"] <= 0:
                        return size, files, False, False
                    budget["remaining"] -= 1
                    length = marker.stat().st_size
                    if not self._remove_idle(marker):
                        return size, files, False, False
                    size += length
                    files += 1
                self._guard()
                if tuple(json.loads(row["identity"])) != _identity(root):
                    raise OSError("Owned root changed during collection")
                if not self._remove_idle(root, directory=True):
                    return size, files, False, False
                self._db.execute("DELETE FROM units WHERE id=?", (row["id"],))
                self._leases.pop(row["id"], None)
            return size, files, complete, False
        except OSError:
            return size, files, False, True
        finally:
            self._db.execute("UPDATE units SET bytes=MAX(0,bytes-?),files=MAX(0,files-?) WHERE id=?", (size, files, row["id"]))

    def collect(self, *, clear: bool = False) -> dict:
        self._refresh_activities()
        result = dict(freed_bytes=0, freed_files=0, removed_units=0, skipped_units=0, failed_units=0, pending=False)
        if self._activity_busy.is_set() and not clear:
            result["pending"] = True
            return result  # No catalog scan, inventory, delete or vacuum while busy.
        with self._lock:
            self._guard()
            if clear:
                # Persist the whole bounded cleanup intention; unfinished batches
                # resume after restart without accepting new readers of retired data.
                self._db.execute("UPDATE units SET role='deleting' WHERE role='cache'")
            if self._activity_busy.is_set():
                result["pending"] = True
                return result
            self._settle()
            started = time.monotonic()
            budget = {"remaining": self.policy.sweep_max_files}
            rows = self._db.execute("SELECT * FROM units WHERE role<>'retained' ORDER BY accessed,id").fetchall()
            if self._sweep_after is not None:
                offset = next((index for index, row in enumerate(rows)
                               if (row["accessed"], row["id"]) > self._sweep_after), len(rows))
                rows = rows[offset:] + rows[:offset]
            size, files, count = self._cache_usage()
            visited = 0
            for row in rows:
                if self._activity_busy.is_set() or time.monotonic() - started >= self.policy.sweep_max_seconds:
                    result["pending"] = True
                    break
                age = max(0, self._clock() - row["accessed"])
                due = row["role"] == "deleting" or (row["role"] == "orphan" and age >= self.policy.orphan_grace_seconds)
                due = due or (row["role"] == "cache" and (clear or age >= self.policy.cache_ttl_seconds
                    or size > self.policy.cache_max_bytes or files > self.policy.cache_max_files or count > self.policy.cache_max_units))
                if not due:
                    self._sweep_after = (row["accessed"], row["id"])
                    continue
                if self._leases.get(row["id"], 0):
                    result["skipped_units"] += 1
                    self._sweep_after = (row["accessed"], row["id"])
                    continue
                if visited >= self.policy.sweep_max_units:
                    result["pending"] = True
                    break
                visited += 1
                self._sweep_after = (row["accessed"], row["id"])
                try:
                    freed, removed, complete, failed = self._delete(row, budget, started + self.policy.sweep_max_seconds)
                    result["freed_bytes"] += freed
                    result["freed_files"] += removed
                    result["removed_units"] += int(complete)
                    result["failed_units"] += int(failed)
                    result["pending"] = result["pending"] or not complete
                except FileNotFoundError:
                    if not (self.objects / row["id"]).exists():
                        self._db.execute("DELETE FROM units WHERE id=?", (row["id"],))
                    else:
                        result["failed_units"] += 1
                        continue
                except OSError:
                    result["failed_units"] += 1
                    continue
                if row["role"] == "cache":
                    size -= row["bytes"]
                    files -= row["files"]
                    count -= 1
            else:
                self._sweep_after = None
            with self._delete_lock:
                if not self._activity_busy.is_set():
                    self._db.execute("PRAGMA incremental_vacuum(32)")
            self._last_failure = bool(result["failed_units"])
            return result

    def snapshot(self) -> dict:
        with self._lock:
            self._guard()
            rows = self._db.execute("SELECT role,COUNT(*),COALESCE(SUM(bytes),0),COALESCE(SUM(files),0) FROM units GROUP BY role").fetchall()
            groups = {role: dict(units=0, bytes=0, files=0) for role in ("active", "cache", "retained", "orphan", "deleting")}
            for row in rows:
                key = "orphan" if row[0] == "creating" else row[0]
                groups[key] = dict(units=row[1], bytes=row[2], files=row[3])
            return dict(revision=self._db.execute("SELECT revision FROM policy WHERE id=1").fetchone()[0],
                policy=asdict(self.policy), groups=groups, cleanup_failed=self._last_failure)

    def update_policy(self, values: dict, expected_revision: int) -> dict:
        with self._lock:
            self._guard()
            revision = self.snapshot()["revision"]
            if expected_revision != revision:
                raise WorkbenchError(WorkbenchErrorCode.stale_revision, "存储配置已改变，请刷新后重试")
            try:
                candidate = replace(self.policy, **values)
            except (TypeError, ValueError):
                raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "存储配额配置无效") from None
            self._db.execute("UPDATE policy SET revision=revision+1,value=? WHERE id=1", (json.dumps(asdict(candidate)),))
            self.policy = candidate
            self.collect()
            return self.snapshot()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self.collect()
            with self._activity_lock:
                if self._activities or any(self._leases.values()):
                    raise WorkbenchError(WorkbenchErrorCode.database_busy, "存储仍有实际消费者，暂不能释放目录所有权")
                self._stop.set()
                self._wake.set()
                self._closed = True
                unbind_output_root(self._binding)
                self._db.close()
                self._owner_lock.release()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)


@dataclass(frozen=True)
class StorageActivity:
    storage: ManagedStorage
    token: str

    def finish(self, *, released: Callable[[], bool] = lambda: True) -> None:
        self.storage._finish_activity(self.token, released)


@dataclass
class StorageWorkspace:
    storage: ManagedStorage
    unit_id: str
    path: Path

    def write_text(self, path: Path, text: str, *, encoding: str = "utf-8") -> int:
        return self.storage.write_text(self.unit_id, path, text, encoding=encoding)

    def checkpoint(self) -> None:
        self.storage.checkpoint(self.unit_id)


class _OutputWriter:
    def __init__(self, storage: ManagedStorage) -> None:
        self.storage = storage

    def write_text(self, path: Path, text: str, **kwargs) -> int:
        return self.storage.write_text(self.storage.unit_for_path(path), path, text, **kwargs)

    def write_bytes(self, path: Path, data) -> int:
        return self.storage.write_bytes(self.storage.unit_for_path(path), path, data)
