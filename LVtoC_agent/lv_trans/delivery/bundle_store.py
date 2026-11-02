"""Content-addressed declared bundle bytes, never evidence or publication authority."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import threading
from dataclasses import dataclass
from typing import Optional, Tuple

from .contracts import (
    BundleFile, CandidateBundle, ContractError, DeliveryScope, FileRole,
    FrozenBundle, MaterialIdentity, Target,
)
from ..registry.hashing import stable_json_hash


_FORMAT = "declared-bundle-bytes-v1"
_REFERENCE = "bundle-bytes-v1:"
_APPLICATION_ID = 0x4C565442
_SCHEMA = (
    "CREATE TABLE bundles (identity TEXT PRIMARY KEY, manifest BLOB NOT NULL)",
    "CREATE TABLE members (bundle_id TEXT NOT NULL REFERENCES bundles(identity), "
    "path TEXT NOT NULL, payload BLOB NOT NULL, PRIMARY KEY (bundle_id, path))",
    "CREATE TRIGGER bundles_no_update BEFORE UPDATE ON bundles BEGIN "
    "SELECT RAISE(ABORT, 'append_only'); END",
    "CREATE TRIGGER bundles_no_delete BEFORE DELETE ON bundles BEGIN "
    "SELECT RAISE(ABORT, 'append_only'); END",
    "CREATE TRIGGER members_no_update BEFORE UPDATE ON members BEGIN "
    "SELECT RAISE(ABORT, 'append_only'); END",
    "CREATE TRIGGER members_no_delete BEFORE DELETE ON members BEGIN "
    "SELECT RAISE(ABORT, 'append_only'); END",
)


class BundleStorageError(ValueError):
    """A stable storage reason; neither success nor qualification is implied."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _fail(code):
    raise BundleStorageError(code)


def _text(value):
    return (type(value) is str and bool(value) and value == value.strip()
            and len(value) <= 512 and not any(ord(c) < 32 for c in value))


def _hash(value):
    return (type(value) is str and len(value) == 64
            and all(c in "0123456789abcdef" for c in value))


def _tuple_text(value, *, nonempty=True):
    return (type(value) is tuple and (bool(value) or not nonempty)
            and all(_text(v) for v in value)
            and len({v.casefold() for v in value}) == len(value))


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


@dataclass(frozen=True)
class BundleStorageLimits:
    max_files: int
    max_file_bytes: int
    max_total_bytes: int
    max_manifest_bytes: int

    def __post_init__(self):
        if any(type(v) is not int or v <= 0 for v in (
                self.max_files, self.max_file_bytes,
                self.max_total_bytes, self.max_manifest_bytes)):
            _fail("invalid_limits")


@dataclass(frozen=True)
class DependencyNode:
    node_id: str
    target: Target
    files: Tuple[str, ...]
    requires: Tuple[str, ...] = ()

    def __post_init__(self):
        if (not _text(self.node_id) or type(self.target) is not Target
                or not _tuple_text(self.files)
                or not _tuple_text(self.requires, nonempty=False)):
            _fail("invalid_dependency_node")

    def to_dict(self):
        return {"node_id": self.node_id, "target": self.target.value,
                "files": sorted(self.files), "requires": sorted(self.requires)}


@dataclass(frozen=True)
class DependencyManifest:
    """Closed caller declaration; source_dependency_hash keeps its prior meaning."""

    target: Target
    source_dependency_hash: str
    roots: Tuple[str, ...]
    nodes: Tuple[DependencyNode, ...]

    def __post_init__(self):
        if (type(self.target) is not Target or not _hash(self.source_dependency_hash)
                or not _tuple_text(self.roots) or type(self.nodes) is not tuple
                or not self.nodes or any(type(n) is not DependencyNode for n in self.nodes)):
            _fail("invalid_dependency_manifest")
        names = [n.node_id for n in self.nodes]
        if len({n.casefold() for n in names}) != len(names):
            _fail("duplicate_dependency_node")
        known = set(names)
        if (not set(self.roots) <= known
                or any(n.target is not self.target or not set(n.requires) <= known
                       for n in self.nodes)):
            _fail("dependency_reference_mismatch")
        graph = {n.node_id: n.requires for n in self.nodes}
        seen, pending = set(), list(self.roots)
        while pending:
            name = pending.pop()
            if name not in seen:
                seen.add(name)
                pending.extend(graph[name])
        if seen != known:
            _fail("unreachable_dependency_node")

    def to_dict(self):
        return {"schema": "declared-file-dependencies-v1", "target": self.target.value,
                "source_dependency_hash": self.source_dependency_hash,
                "roots": sorted(self.roots),
                "nodes": [n.to_dict() for n in sorted(self.nodes, key=lambda n: n.node_id)]}

    @classmethod
    def from_dict(cls, value):
        if (type(value) is not dict or set(value) != {
                "schema", "target", "source_dependency_hash", "roots", "nodes"}
                or value["schema"] != "declared-file-dependencies-v1"
                or type(value["roots"]) is not list or type(value["nodes"]) is not list):
            _fail("invalid_dependency_manifest")
        nodes = []
        for n in value["nodes"]:
            if (type(n) is not dict or set(n) != {"node_id", "target", "files", "requires"}
                    or type(n["files"]) is not list or type(n["requires"]) is not list):
                _fail("invalid_dependency_node")
            nodes.append(DependencyNode(n["node_id"], Target(n["target"]),
                                        tuple(n["files"]), tuple(n["requires"])))
        return cls(Target(value["target"]), value["source_dependency_hash"],
                   tuple(value["roots"]), tuple(nodes))

    def bind(self, candidate):
        if (type(candidate) is not CandidateBundle or candidate.target is not self.target
                or candidate.material.dependency_hash != self.source_dependency_hash):
            _fail("dependency_material_mismatch")
        if len(self.nodes) > len(candidate.files):
            _fail("dependency_file_coverage")
        declared = [path for node in self.nodes for path in node.files]
        if (len({v.casefold() for v in declared}) != len(declared)
                or set(declared) != {f.relative_path for f in candidate.files}):
            _fail("dependency_file_coverage")
        # Bind actual declared roles/sizes/digests as well as the source claim.
        # This does not reinterpret the existing material.dependency_hash algorithm.
        return stable_json_hash({"declaration": self.to_dict(),
                                 "files": [f.to_dict() for f in sorted(
                                     candidate.files, key=lambda f: f.relative_path)]})


@dataclass(frozen=True)
class BundleSnapshot:
    frozen: FrozenBundle
    dependencies: DependencyManifest
    dependency_digest: str
    members: Tuple[Tuple[str, bytes], ...]

    def read_file(self, relative_path):
        for name, payload in self.members:
            if name == relative_path:
                return payload
        raise KeyError(relative_path)


@dataclass(frozen=True)
class BundleCapturePlan:
    """Explicit source/material declaration for the final Single producer hook."""

    producer_path: str
    target: Target
    scope: DeliveryScope
    component_id: str
    material: MaterialIdentity
    dependencies: DependencyManifest
    source_path: str
    header_path: Optional[str] = None
    auxiliary: Tuple[Tuple[BundleFile, bytes], ...] = ()

    def __post_init__(self):
        if (not _text(self.producer_path) or type(self.target) is not Target
                or type(self.scope) is not DeliveryScope or not _text(self.component_id)
                or type(self.material) is not MaterialIdentity
                or type(self.dependencies) is not DependencyManifest
                or self.dependencies.target is not self.target
                or self.dependencies.source_dependency_hash != self.material.dependency_hash
                or type(self.auxiliary) is not tuple):
            _fail("invalid_capture_plan")
        if (self.target is Target.C) != (self.header_path is not None):
            _fail("capture_target_mismatch")
        for item in self.auxiliary:
            if (type(item) is not tuple or len(item) != 2
                    or type(item[0]) is not BundleFile or type(item[1]) is not bytes
                    or item[0].role not in (FileRole.HELPER, FileRole.DEPENDENCY)):
                _fail("invalid_capture_auxiliary")

    def capture(self, source, header=None):
        if type(source) is not str or (self.target is Target.C and type(header) is not str):
            _fail("generated_bytes_unavailable")
        values = [(FileRole.SOURCE, self.source_path, source.encode("utf-8"))]
        if self.target is Target.C:
            values.append((FileRole.HEADER, self.header_path, header.encode("utf-8")))
        files, payloads = [], {}
        for role, name, payload in values:
            files.append(BundleFile(role, name, hashlib.sha256(payload).hexdigest(), len(payload)))
            payloads[name] = payload
        for entry, payload in self.auxiliary:
            files.append(entry)
            payloads[entry.relative_path] = payload
        candidate = CandidateBundle(self.target, self.scope, self.component_id,
                                    self.material, tuple(files))
        self.dependencies.bind(candidate)
        return candidate, payloads


class BundleStore:
    """Append-only SQLite API with verified immutable returned byte snapshots.

    The DB file is not an OS immutable object. Raw external rewrites are not
    protected by SQLite cooperation; corrupt/mismatched observed data is refused.
    """

    def __init__(self, path, connection, anchor, writable):
        self.path = path
        self._db = connection
        self._anchor = anchor
        self._identity = self._file_identity(os.fstat(anchor.fileno()))
        self._writable = writable
        self._lock = threading.RLock()
        self._closed = False
        self._broken = False
        self._close_attempted = False
        self.close_error = None
        self.cleanup_error = None

    @staticmethod
    def _file_identity(value):
        if (not stat.S_ISREG(value.st_mode) or value.st_nlink != 1
                or getattr(value, "st_file_attributes", 0) & 0x400):
            _fail("store_file_type")
        return value.st_dev, value.st_ino

    @staticmethod
    def _path(path):
        path = Path(path).absolute()
        for parent in (path.parent,) + tuple(path.parent.parents):
            value = parent.lstat()
            if (not stat.S_ISDIR(value.st_mode)
                    or getattr(value, "st_file_attributes", 0) & 0x400):
                _fail("store_parent_type")
        return path

    @classmethod
    def create(cls, path):
        path = cls._path(path)
        cls._sidecars(path)
        anchor = path.open("xb+")
        db = None
        try:
            cls._file_identity(os.fstat(anchor.fileno()))
            cls._sidecars(path)
            db = sqlite3.connect(str(path), timeout=0, isolation_level=None,
                                 check_same_thread=False)
            store = cls(path, db, anchor, True)
            store._check_file()
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            db.execute("PRAGMA application_id={}".format(_APPLICATION_ID))
            db.execute("PRAGMA user_version=1")
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute("COMMIT")
            store._check_file()
            return store
        except BaseException as error:
            cls._failed_open_cleanup(error, db, anchor)
            raise

    @staticmethod
    def _failed_open_cleanup(error, db, anchor):
        failures = []
        for owned in (db, anchor):
            if owned is not None:
                try:
                    owned.close()
                except BaseException as cleanup:
                    failures.append(cleanup)
        if failures:
            # Preserve the original exception object and independently expose
            # cleanup failures, including when a custom exception overrides setattr.
            BaseException.__dict__["__dict__"].__get__(error)["bundle_cleanup_errors"] = tuple(failures)

    @staticmethod
    def _sidecars(path, *, allow_journal=False):
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                value = Path(str(path) + suffix).lstat()
            except FileNotFoundError:
                continue
            if suffix == "-journal" and allow_journal:
                BundleStore._file_identity(value)
            else:
                _fail("store_sidecar")

    @classmethod
    def open_readonly(cls, path):
        path = cls._path(path)
        anchor = path.open("rb")
        db = None
        try:
            cls._file_identity(os.fstat(anchor.fileno()))
            cls._sidecars(path)
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0,
                                 isolation_level=None, check_same_thread=False)
            db.execute("PRAGMA query_only=ON")
            store = cls(path, db, anchor, False)
            store._check_file()
            store._check_schema()
            return store
        except BaseException as error:
            cls._failed_open_cleanup(error, db, anchor)
            raise

    def _check_file(self, *, allow_journal=False):
        if (self._closed or self._broken or self._close_attempted
                or self._file_identity(self.path.lstat()) != self._identity
                or self._file_identity(os.fstat(self._anchor.fileno())) != self._identity):
            _fail("store_unavailable_or_changed")
        self._sidecars(self.path, allow_journal=allow_journal)

    def _check_schema(self):
        if (self._db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION_ID
                or self._db.execute("PRAGMA user_version").fetchone()[0] != 1
                or self._db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete"):
            _fail("store_schema")
        actual = tuple(sorted(row[0] for row in self._db.execute(
            "SELECT sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'")))
        if actual != tuple(sorted(_SCHEMA)):
            _fail("store_schema")

    def _rollback(self):
        try:
            self._db.execute("ROLLBACK")
        except BaseException as error:
            self._broken = True
            self.cleanup_error = error

    @staticmethod
    def _limits(limits):
        if type(limits) is not BundleStorageLimits:
            _fail("invalid_limits")

    @staticmethod
    def _manifest(candidate, dependencies):
        if type(candidate) is not CandidateBundle or type(dependencies) is not DependencyManifest:
            _fail("invalid_bundle_input")
        return _json({"schema": _FORMAT, "candidate": candidate.to_dict(),
                      "dependencies": dependencies.to_dict(),
                      "dependency_digest": dependencies.bind(candidate)})

    @staticmethod
    def _input(candidate, payloads, limits):
        if (type(payloads) is not dict or len(candidate.files) > limits.max_files
                or set(payloads) != {f.relative_path for f in candidate.files}):
            _fail("payload_coverage_or_limit")
        total = 0
        for f in candidate.files:
            payload = payloads[f.relative_path]
            if type(payload) is not bytes or len(payload) != f.size:
                _fail("payload_size_or_type")
            total += len(payload)
            if f.size > limits.max_file_bytes or total > limits.max_total_bytes:
                _fail("payload_limit")
            if hashlib.sha256(payload).hexdigest() != f.sha256:
                _fail("payload_hash")

    def freeze(self, candidate, payloads, dependencies, limits, *, checkpoint=None):
        self._limits(limits)
        if type(candidate) is not CandidateBundle:
            _fail("invalid_bundle_input")
        self._input(candidate, payloads, limits)
        manifest = self._manifest(candidate, dependencies)
        if len(manifest) > limits.max_manifest_bytes:
            _fail("manifest_limit")
        identity = hashlib.sha256(manifest).hexdigest()
        frozen = FrozenBundle(candidate, _REFERENCE + identity)
        with self._lock:
            self._check_file()
            if not self._writable:
                _fail("store_readonly")
            if checkpoint is not None:
                checkpoint()
            begun = False
            try:
                self._db.execute("BEGIN IMMEDIATE")
                begun = True
                self._check_schema()
                old = self._db.execute("SELECT identity FROM bundles WHERE identity=?",
                                       (identity,)).fetchone()
                if old is None:
                    self._db.execute("INSERT INTO bundles VALUES (?,?)", (identity, manifest))
                    for name in sorted(payloads):
                        if checkpoint is not None:
                            checkpoint()
                        self._db.execute("INSERT INTO members VALUES (?,?,?)",
                                         (identity, name, payloads[name]))
                snapshot = self._load(frozen, limits)
                if any(snapshot.read_file(name) != payload for name, payload in payloads.items()):
                    _fail("stored_bytes_mismatch")
                if checkpoint is not None:
                    checkpoint()
                self._check_file(allow_journal=True)
                self._db.execute("COMMIT")
                begun = False
                self._check_file()
                return frozen
            except BaseException:
                if begun:
                    self._rollback()
                raise

    def _load(self, frozen, limits):
        if type(frozen) is not FrozenBundle:
            _fail("invalid_frozen_reference")
        identity = frozen.storage_ref[len(_REFERENCE):]
        if not frozen.storage_ref.startswith(_REFERENCE) or not _hash(identity):
            _fail("invalid_frozen_reference")
        metadata = self._db.execute(
            "SELECT typeof(manifest),length(manifest) FROM bundles WHERE identity=?",
            (identity,)).fetchone()
        if metadata is None:
            _fail("bundle_missing")
        if metadata[0] != "blob" or metadata[1] > limits.max_manifest_bytes:
            _fail("manifest_limit_or_type")
        count, total, maximum, invalid, longest_path = self._db.execute(
            "SELECT count(*),coalesce(sum(length(payload)),0),coalesce(max(length(payload)),0),"
            "coalesce(sum(CASE WHEN typeof(payload)='blob' AND typeof(path)='text' THEN 0 ELSE 1 END),0),"
            "coalesce(max(length(CAST(path AS BLOB))),0) "
            "FROM members WHERE bundle_id=?", (identity,)).fetchone()
        if (count > limits.max_files or total > limits.max_total_bytes
                or maximum > limits.max_file_bytes or invalid or longest_path > 2048):
            _fail("payload_limit")
        manifest = self._db.execute("SELECT manifest FROM bundles WHERE identity=?",
                                    (identity,)).fetchone()[0]
        if hashlib.sha256(manifest).hexdigest() != identity:
            _fail("manifest_hash")
        try:
            value = json.loads(manifest.decode("utf-8"))
            if type(value) is not dict or set(value) != {
                    "schema", "candidate", "dependencies", "dependency_digest"} or value["schema"] != _FORMAT:
                _fail("manifest_schema")
            candidate = CandidateBundle.from_dict(value["candidate"])
            dependencies = DependencyManifest.from_dict(value["dependencies"])
            expected = self._manifest(candidate, dependencies)
        except (ValueError, KeyError, TypeError, UnicodeError) as error:
            raise BundleStorageError("manifest_schema") from error
        if expected != manifest or candidate != frozen.candidate:
            _fail("manifest_binding")
        rows = self._db.execute("SELECT path,payload,typeof(payload) FROM members "
                                "WHERE bundle_id=? ORDER BY path", (identity,)).fetchall()
        if any(row[2] != "blob" for row in rows):
            _fail("payload_size_or_type")
        payloads = {row[0]: row[1] for row in rows}
        self._input(candidate, payloads, limits)
        return BundleSnapshot(frozen, dependencies, dependencies.bind(candidate),
                              tuple((name, payloads[name]) for name in sorted(payloads)))

    def read(self, frozen, limits):
        self._limits(limits)
        with self._lock:
            self._check_file()
            begun = False
            try:
                self._db.execute("BEGIN")
                begun = True
                self._check_schema()
                result = self._load(frozen, limits)
                self._check_file(allow_journal=True)
                self._db.execute("COMMIT")
                begun = False
                self._check_file()
                return result
            except BaseException:
                if begun:
                    self._rollback()
                raise

    @property
    def closed(self):
        return self._closed

    def close(self):
        with self._lock:
            if self._closed:
                return
            if self._close_attempted:
                _fail("close_failed")
            self._close_attempted = True
            errors = []
            for owned in (self._db, self._anchor):
                try:
                    owned.close()
                except BaseException as error:
                    errors.append(error)
            if errors:
                self._broken = True
                self.close_error = errors[0]
                raise BundleStorageError("close_failed") from errors[0]
            self._closed = True

    def __enter__(self):
        self._check_file()
        return self

    def __exit__(self, kind, error, traceback):
        try:
            self.close()
        except BaseException as cleanup:
            self.close_error = cleanup
            if kind is None:
                raise
        return False
