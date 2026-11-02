"""Explicit, owned-copy-only history index candidate; never selected by launcher.

The default store remains schema v2. Budgets and workspace selection are required
arguments here; none are application defaults or production migration authority.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
import time
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from uuid import uuid4

from ..application.context import ExecutionContext
from ..application.ports import ExecutionContextConsumer
from .conversations import ConversationRepository, MAX_LIST_LIMIT, _row_to_message
from .store import MIGRATIONS, WorkbenchStore, _statements_checksum


CODEC = "python-memory-key-v1"


class CandidateInvalid(ValueError):
    pass


class CandidateCancelled(RuntimeError):
    pass


class CandidateSourceChanged(RuntimeError):
    pass


class CandidateLimit(RuntimeError):
    pass


class _HistoryCancellation:
    def __init__(self, context, cancel):
        self.context, self.cancel = context, cancel
        self.epoch = context.scope.epoch() if context is not None else None
        self.stopped = threading.Event()

    def is_set(self):
        return (self.stopped.is_set() or
                (self.cancel is not None and self.cancel.is_set()) or
                (self.context is not None and not self.context.scope.accepts(self.epoch)))


class CandidateHistoryInput(ExecutionContextConsumer):
    """Explicit Engine input; capture before acceptance, consume in its context."""

    def __init__(self, store, cid, text, quoted_message=None):
        if type(store) is not CandidateHistoryStore or not isinstance(text, str):
            raise TypeError("Explicit candidate store and text required")
        self.store, self.cid, self.text = store, cid, text
        self.anchor = store._anchor(cid)
        self.quote = deepcopy(quoted_message)
        self.context = None
        self._consumed = False

    def bind_execution_context(self, context):
        if not isinstance(context, ExecutionContext) or self.context is not None:
            raise ValueError("Candidate input requires one request context")
        self.context = context

    def __iter__(self):
        if self.context is None or self._consumed:
            raise ValueError("Candidate input is unbound or already consumed")
        self._consumed = True
        return iter(self.store.project_history(
            self.cid, self.text, anchor=self.anchor, execution_context=self.context,
            quoted_message=self.quote))


@dataclass(frozen=True)
class CandidateWorkspace:
    directory: Path
    identity: str

    @classmethod
    def create(cls, directory):
        directory = Path(directory).resolve()
        directory.mkdir(exist_ok=False)
        identity = uuid4().hex
        with (directory / "candidate-workspace.json").open("x", encoding="utf-8") as stream:
            json.dump({"profile": "history-index-copy-v1", "identity": identity,
                       "directory": str(directory)}, stream)
        return cls(directory, identity)

    @classmethod
    def reopen(cls, directory):
        directory = Path(directory).resolve()
        data = json.loads((directory / "candidate-workspace.json").read_text(encoding="utf-8"))
        if (data.get("profile") != "history-index-copy-v1" or data.get("directory") != str(directory)
                or not isinstance(data.get("identity"), str) or len(data["identity"]) != 32):
            raise ValueError("Not an owned candidate workspace")
        return cls(directory, data["identity"])

    @property
    def database(self):
        return self.directory / "candidate.db"

    def validate(self):
        if CandidateWorkspace.reopen(self.directory) != self:
            raise ValueError("Candidate workspace changed")
        if self.database.is_symlink() or (self.database.exists() and
                getattr(self.database.stat(), "st_file_attributes", 0) & 0x400):
            raise ValueError("Candidate database must not be a reparse point")
        if self.database.exists() and self.database.stat().st_nlink != 1:
            raise ValueError("Candidate database must not have external hard links")


@dataclass(frozen=True)
class CandidateBudget:
    page_rows: int
    read_seconds: float
    rebuild_seconds: float
    close_seconds: float
    wal_bytes: int
    generations: int
    rebuild_rows: Optional[int] = None
    rebuild_bytes: Optional[int] = None
    cleanup_generations: Optional[int] = None
    cleanup_facts: Optional[int] = None
    initialization_rows: Optional[int] = None
    initialization_bytes: Optional[int] = None

    def __post_init__(self):
        for value in (self.rebuild_rows, self.rebuild_bytes, self.cleanup_generations, self.cleanup_facts,
                      self.initialization_rows, self.initialization_bytes):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("Explicit nonnegative maintenance cap required")
        for value in (self.page_rows, self.wal_bytes, self.generations):
            if type(value) is not int or value < 1:
                raise ValueError("Explicit positive experimental integer required")
        if self.page_rows > MAX_LIST_LIMIT:
            raise ValueError("Experimental pages must fit the existing page limit")
        for value in (self.read_seconds, self.rebuild_seconds, self.close_seconds):
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError("Explicit positive experimental deadline required")


def _key(payload, kind):
    return (str(json.loads(payload).get("memory_key") or "") or None) if kind == "tool_memory" else None


def _hash(payload):
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


V3_STATEMENTS = (
    "CREATE TABLE candidate_metadata(name TEXT PRIMARY KEY,value TEXT NOT NULL)",
    "INSERT INTO candidate_metadata VALUES('source_id',candidate_workspace_id())",
    "CREATE TABLE candidate_source(cid TEXT PRIMARY KEY,epoch INTEGER NOT NULL,version INTEGER NOT NULL,highwater INTEGER NOT NULL)",
    "INSERT INTO candidate_source SELECT conversation_id,1,COUNT(*),MAX(ordinal) FROM messages GROUP BY conversation_id",
    "CREATE TABLE candidate_generations(id INTEGER PRIMARY KEY AUTOINCREMENT,cid TEXT NOT NULL,epoch INTEGER NOT NULL,codec TEXT NOT NULL,status TEXT NOT NULL,applied INTEGER NOT NULL,highwater INTEGER NOT NULL,base_h INTEGER NOT NULL,progress INTEGER NOT NULL)",
    "CREATE TABLE candidate_facts(generation INTEGER NOT NULL REFERENCES candidate_generations(id) ON DELETE CASCADE,cid TEXT NOT NULL,ordinal INTEGER NOT NULL,memory_key TEXT,payload_hash TEXT NOT NULL,PRIMARY KEY(generation,cid,ordinal))",
    "CREATE INDEX candidate_lookup ON candidate_facts(generation,cid,memory_key,ordinal)",
    "INSERT INTO candidate_generations(cid,epoch,codec,status,applied,highwater,base_h,progress) SELECT cid,epoch,'python-memory-key-v1','ready',version,highwater,highwater,highwater FROM candidate_source",
    "INSERT INTO candidate_facts SELECT g.id,m.conversation_id,m.ordinal,candidate_key(m.payload_json,m.kind),candidate_hash(m.payload_json) FROM messages m JOIN candidate_generations g ON g.cid=m.conversation_id",
    """CREATE TRIGGER candidate_append AFTER INSERT ON messages BEGIN
        INSERT OR IGNORE INTO candidate_source VALUES(NEW.conversation_id,1,0,0);
        UPDATE candidate_source SET version=version+1,highwater=MAX(highwater,NEW.ordinal) WHERE cid=NEW.conversation_id;
        INSERT INTO candidate_generations(cid,epoch,codec,status,applied,highwater,base_h,progress)
          SELECT cid,epoch,'python-memory-key-v1','ready',0,0,0,0 FROM candidate_source
          WHERE cid=NEW.conversation_id AND version=1 AND NOT EXISTS(SELECT 1 FROM candidate_generations WHERE cid=NEW.conversation_id);
        INSERT INTO candidate_facts SELECT id,NEW.conversation_id,NEW.ordinal,candidate_key(NEW.payload_json,NEW.kind),candidate_hash(NEW.payload_json)
          FROM candidate_generations WHERE cid=NEW.conversation_id AND status IN ('ready','building') AND codec='python-memory-key-v1';
        UPDATE candidate_generations SET applied=(SELECT version FROM candidate_source WHERE cid=NEW.conversation_id),highwater=NEW.ordinal
          WHERE cid=NEW.conversation_id AND status IN ('ready','building') AND codec='python-memory-key-v1';
        SELECT candidate_fault('append-derived');
    END""",
    """CREATE TRIGGER candidate_rewrite AFTER UPDATE ON messages BEGIN
        UPDATE candidate_source SET epoch=epoch+1 WHERE cid=OLD.conversation_id;
        UPDATE candidate_generations SET status='invalid' WHERE cid=OLD.conversation_id;
    END""",
    """CREATE TRIGGER candidate_delete AFTER DELETE ON messages BEGIN
        UPDATE candidate_source SET epoch=epoch+1 WHERE cid=OLD.conversation_id;
        UPDATE candidate_generations SET status='invalid' WHERE cid=OLD.conversation_id;
    END""",
)
CANDIDATE_MIGRATION = (3, V3_STATEMENTS, _statements_checksum(V3_STATEMENTS))

# Preserve v3's checksum: existing owned copies upgrade transactionally.
V4_STATEMENTS = (
    "DROP TRIGGER candidate_rewrite",
    "DROP TRIGGER candidate_delete",
    "INSERT OR IGNORE INTO candidate_source SELECT conversation_id,1,0,0 FROM messages GROUP BY conversation_id",
    "UPDATE candidate_source SET epoch=epoch+1,version=version+1,highwater=COALESCE((SELECT MAX(ordinal) FROM messages WHERE conversation_id=cid),0)",
    "UPDATE candidate_generations SET status='invalid'",
    """CREATE TRIGGER candidate_rewrite AFTER UPDATE ON messages BEGIN
        INSERT OR IGNORE INTO candidate_source VALUES(NEW.conversation_id,1,0,0);
        UPDATE candidate_source SET epoch=epoch+1,version=version+1,
          highwater=COALESCE((SELECT MAX(ordinal) FROM messages WHERE conversation_id=cid),0)
          WHERE cid IN (OLD.conversation_id,NEW.conversation_id);
        UPDATE candidate_generations SET status='invalid'
          WHERE cid IN (OLD.conversation_id,NEW.conversation_id);
    END""",
    """CREATE TRIGGER candidate_delete AFTER DELETE ON messages BEGIN
        UPDATE candidate_source SET epoch=epoch+1,version=version+1,
          highwater=COALESCE((SELECT MAX(ordinal) FROM messages WHERE conversation_id=cid),0)
          WHERE cid=OLD.conversation_id;
        UPDATE candidate_generations SET status='invalid' WHERE cid=OLD.conversation_id;
    END""",
)
CANDIDATE_REPAIR_MIGRATION = (4, V4_STATEMENTS, _statements_checksum(V4_STATEMENTS))


class CandidateHistoryStore(WorkbenchStore):
    def __init__(self, workspace: CandidateWorkspace, budget: CandidateBudget, *, cancel=None,
                 execution_context=None):
        if type(workspace) is not CandidateWorkspace or type(budget) is not CandidateBudget:
            raise TypeError("Explicit candidate workspace and experimental budget required")
        if execution_context is not None and not isinstance(execution_context, ExecutionContext):
            raise TypeError("Expected an ExecutionContext")
        workspace.validate()
        self.workspace, self.budget = workspace, budget
        self._owner_context = execution_context
        self._cancel = _HistoryCancellation(execution_context, cancel)
        self._migration_deadline = time.monotonic() + budget.rebuild_seconds
        self._leases = {}
        self._candidate_jobs = {}
        self._failed_readers = set()
        self._condition = threading.Condition()
        self._closing = False
        self.reads_enabled = False
        self._fault_hook = None
        super().__init__(workspace.database, execution_context=execution_context)
        try:
            self._migration_deadline = None
            if self.execute(lambda c: c.execute("SELECT value FROM candidate_metadata WHERE name='source_id'").fetchone()[0]) != workspace.identity:
                raise CandidateInvalid("Candidate source identity mismatch")
            self.transaction(lambda c: c.execute("UPDATE candidate_generations SET status='invalid' WHERE status='building'"))
        except BaseException as error:
            try:
                self.close()
            except BaseException as cleanup_error:
                cleanup_error.store_owner = self
                raise error from cleanup_error
            raise

    def _apply_pragmas(self, connection):
        self._check(self._migration_deadline, self._cancel)
        super()._apply_pragmas(connection)
        connection.create_function("candidate_workspace_id", 0, lambda: self.workspace.identity)
        connection.create_function("candidate_key", 2, _key)
        connection.create_function("candidate_hash", 1, _hash)
        connection.create_function("candidate_fault", 1, self._fault)
        connection.set_progress_handler(lambda: int(self._interrupted(self._migration_deadline, self._cancel)), 100)

    def _apply_migrations(self):
        try:
            self._apply_schema(4, MIGRATIONS + (CANDIDATE_MIGRATION, CANDIDATE_REPAIR_MIGRATION))
        except sqlite3.OperationalError:
            self._check(self._migration_deadline, self._cancel)
            raise
        finally:
            self._executor.submit(lambda: self._connection.set_progress_handler(None, 0), cleanup=True)

    def _migration_checkpoint(self):
        self._check(self._migration_deadline, self._cancel)

    def _migration_admission(self, connection, version):
        super()._migration_admission(connection, version)
        if version not in (3, 4):
            return
        # The same IMMEDIATE transaction protects both admission and bulk fill.
        if self.budget.initialization_rows is not None:
            self._initialization_scan(connection, self.budget.initialization_rows)
        if self.budget.initialization_bytes is not None:
            self._initialization_scan(connection, self.budget.initialization_bytes, payload_bytes=True)

    def _initialization_scan(self, connection, limit, *, payload_bytes=False):
        # Length preflight returns only integers to Python. SQLite still reads
        # source length data; this is not a hard physical IO or memory limit.
        sql = ("SELECT length(CAST(payload_json AS BLOB)) FROM messages" if payload_bytes
               else "SELECT 1 FROM messages")
        reason = "initialization-bytes" if payload_bytes else "initialization-rows"
        self._migration_checkpoint()
        cursor = connection.execute(sql)
        total = 0
        try:
            while True:
                self._migration_checkpoint()
                if payload_bytes:
                    row = cursor.fetchone()
                    self._migration_checkpoint()
                    if row is None:
                        break
                    total += row[0]
                else:
                    rows = cursor.fetchmany(min(self.budget.page_rows, limit - total + 1))
                    self._migration_checkpoint()
                    if not rows:
                        break
                    total += len(rows)
                self._cap(total, limit, reason)
        except BaseException as error:
            try:
                cursor.close()
            except BaseException as cleanup_error:
                raise error from cleanup_error
            raise
        else:
            cursor.close()

    def _fault(self, stage):
        if self._fault_hook is not None:
            self._fault_hook(stage)
        return 0

    def execute(self, operation):
        if self._closing:
            raise CandidateCancelled("Candidate store closing")
        return super().execute(operation)

    def transaction(self, operation):
        if self._closing:
            raise CandidateCancelled("Candidate store closing")
        return super().transaction(operation)

    def _interrupted(self, deadline, cancel):
        return (self._closing or (self._owner_context is not None and self._cancel.is_set()) or
                (cancel is not None and cancel.is_set()) or
                (deadline is not None and time.monotonic() >= deadline))

    def _check(self, deadline, cancel):
        if (self._closing or (self._owner_context is not None and self._cancel.is_set()) or
                (cancel is not None and cancel.is_set())):
            raise CandidateCancelled("Candidate operation canceled")
        if time.monotonic() >= deadline:
            raise CandidateLimit("deadline")

    def _wal_check(self):
        path = self.workspace.database.with_name(self.workspace.database.name + "-wal")
        if path.exists() and path.stat().st_size > self.budget.wal_bytes:
            raise CandidateLimit("wal")

    def _anchor(self, cid):
        def capture(c):
            row = c.execute("SELECT epoch,version,highwater FROM candidate_source WHERE cid=?", (cid,)).fetchone()
            return row or (1, 0, 0)
        return self.execute(capture)

    def _limited_transaction(self, operation, deadline, cancel):
        self._check(deadline, cancel)
        def run(c):
            c.set_progress_handler(lambda: int(self._interrupted(deadline, cancel)), 100)
            try:
                result = operation(c)
                self._check(deadline, cancel)
                return result
            finally:
                c.set_progress_handler(None, 0)
        try:
            return self.transaction(run)
        except sqlite3.OperationalError:
            self._check(deadline, cancel)
            raise

    @contextmanager
    def _candidate_job(self, execution_context, cancel):
        if execution_context is None:
            execution_context = self._owner_context
        if execution_context is not None and not isinstance(execution_context, ExecutionContext):
            raise TypeError("Expected an ExecutionContext")
        job = {"cancel": _HistoryCancellation(execution_context, cancel),
               "context": execution_context, "connection": None, "resource": None,
               "reader_done": threading.Event(), "owner": threading.get_ident(), "finished": False}
        with self._condition:
            if self._closing:
                raise CandidateCancelled("Candidate store closing")
            self._candidate_jobs[id(job)] = job
        primary = None
        try:
            yield job
        except BaseException as error:
            primary = error
            raise
        finally:
            try:
                try:
                    self._close_job_reader(job)
                except BaseException as cleanup_error:
                    if primary is not None:
                        raise primary from cleanup_error
                    raise
            finally:
                # A failed physical close must remain visible to bounded close.
                with self._condition:
                    job["finished"] = True
                    if job["connection"] is None:
                        self._candidate_jobs.pop(id(job), None)
                    self._condition.notify_all()

    def _open_job_reader(self, job, deadline):
        context = job["context"]
        if context is not None:
            job["resource"] = context.owner_resources.acquire(
                job, job["reader_done"].is_set, context.scope,
                cancel_callback=job["cancel"].stopped.set)
        self._check(deadline, job["cancel"])
        reader = sqlite3.connect(str(self.workspace.database), isolation_level=None,
                                 timeout=min(5.0, self.budget.rebuild_seconds))
        job["connection"] = reader
        self._check(deadline, job["cancel"])
        reader.execute("PRAGMA query_only=ON")
        reader.execute("BEGIN")
        reader.set_progress_handler(lambda: int(self._interrupted(deadline, job["cancel"])), 100)
        return reader

    def _close_job_reader(self, job):
        try:
            reader = job["connection"]
            if reader is not None:
                try:
                    reader.set_progress_handler(None, 0)
                    reader.rollback()
                finally:
                    reader.close()
                    job["connection"] = None
        finally:
            if job["connection"] is None:
                job["reader_done"].set()
            if job["resource"] is not None:
                job["resource"].request_close()
                job["context"].owner_resources.reap()
                if job["connection"] is None:
                    job["resource"] = None

    @staticmethod
    def _cap(value, limit, reason):
        if limit is not None and value > limit:
            raise CandidateLimit(reason)

    def cleanup(self, *, cancel=None, execution_context=None):
        with self._candidate_job(execution_context, cancel) as job:
            deadline = time.monotonic() + self.budget.rebuild_seconds
            return self._cleanup(deadline, job["cancel"])

    def _cleanup(self, deadline, cancel):
        def remove(c):
            after, removed, facts = 0, 0, 0
            while True:
                self._check(deadline, cancel)
                cursor = c.execute("SELECT id FROM candidate_generations WHERE id>? AND status IN ('retired','invalid') ORDER BY id LIMIT ?",
                                   (after, self.budget.page_rows))
                try:
                    rows = cursor.fetchall()
                finally:
                    cursor.close()
                if not rows:
                    return removed
                for (generation,) in rows:
                    self._check(deadline, cancel)
                    after = generation
                    # Acquisition runs on this same StoreExecutor; only release
                    # can race. Never hold the close condition across SQL/hooks.
                    with self._condition:
                        leased = bool(self._leases.get(generation, 0))
                    if leased:
                        continue
                    count = c.execute("SELECT COUNT(*) FROM candidate_facts WHERE generation=?", (generation,)).fetchone()[0]
                    self._cap(removed + 1, self.budget.cleanup_generations, "cleanup-generations")
                    self._cap(facts + count, self.budget.cleanup_facts, "cleanup-facts")
                    c.execute("DELETE FROM candidate_generations WHERE id=?", (generation,))
                    removed += 1
                    facts += count
                    self._fault("cleanup-generation")
                del rows
        # One transaction: exceeding a cap never leaves a partial cleanup.
        return self._limited_transaction(remove, deadline, cancel)

    def rebuild(self, cid, *, cancel=None, execution_context=None):
        with self._candidate_job(execution_context, cancel) as job:
            deadline = time.monotonic() + self.budget.rebuild_seconds
            return self._rebuild(cid, deadline, job)

    def _rebuild(self, cid, deadline, job):
        cancel = job["cancel"]
        self._check(deadline, cancel)
        self._wal_check()
        self._cleanup(deadline, cancel)
        epoch, version, h = self._anchor(cid)
        def start(c):
            if c.execute("SELECT COUNT(*) FROM candidate_generations").fetchone()[0] >= self.budget.generations:
                raise CandidateLimit("generations")
            c.execute("INSERT INTO candidate_generations(cid,epoch,codec,status,applied,highwater,base_h,progress) VALUES(?,?,?,'building',?,?,?,0)",
                      (cid, epoch, CODEC, version, h, h))
            return c.execute("SELECT last_insert_rowid()").fetchone()[0]
        generation = self._limited_transaction(start, deadline, cancel)
        try:
            reader = self._open_job_reader(job, deadline)
            after, scanned, payload_bytes = 0, 0, 0
            while True:
                self._check(deadline, cancel)
                self._wal_check()
                # Inspect sizes in the same read snapshot before materializing
                # payloads. Caps count source rows/encoded bytes, not retained output.
                cursor = reader.execute("SELECT ordinal,LENGTH(CAST(payload_json AS BLOB)) FROM messages WHERE conversation_id=? AND ordinal>? AND ordinal<=? ORDER BY ordinal LIMIT ?",
                                        (cid, after, h, self.budget.page_rows))
                try:
                    sizes = cursor.fetchall()
                finally:
                    cursor.close()
                self._check(deadline, cancel)
                if not sizes:
                    break
                scanned += len(sizes)
                payload_bytes += sum(r[1] for r in sizes)
                self._cap(scanned, self.budget.rebuild_rows, "rebuild-rows")
                self._cap(payload_bytes, self.budget.rebuild_bytes, "rebuild-bytes")
                through = sizes[-1][0]
                del sizes
                cursor = reader.execute("SELECT ordinal,kind,payload_json FROM messages WHERE conversation_id=? AND ordinal>? AND ordinal<=? ORDER BY ordinal LIMIT ?",
                                        (cid, after, through, self.budget.page_rows))
                try:
                    rows = cursor.fetchall()
                finally:
                    cursor.close()
                self._check(deadline, cancel)
                after = rows[-1][0]
                facts = [(generation, cid, r[0], _key(r[2], r[1]), _hash(r[2])) for r in rows]
                def batch(c):
                    c.executemany("INSERT OR REPLACE INTO candidate_facts VALUES(?,?,?,?,?)", facts)
                    c.execute("UPDATE candidate_generations SET progress=? WHERE id=?", (after, generation))
                self._limited_transaction(batch, deadline, cancel)
                del rows, facts
                self._fault("rebuild-batch")
            self._close_job_reader(job)
            expected = self._anchor(cid)
            self._fault("publish")
            def publish(c):
                current = c.execute("SELECT epoch,version,highwater FROM candidate_source WHERE cid=?", (cid,)).fetchone() or (1, 0, 0)
                meta = c.execute("SELECT status,applied,base_h,progress FROM candidate_generations WHERE id=?", (generation,)).fetchone()
                if current != expected or current[0] != epoch or meta[0] != "building" or meta[1] != current[1] or meta[2] != meta[3]:
                    raise CandidateInvalid("Source advanced or incomplete candidate")
                c.execute("UPDATE candidate_generations SET status='retired' WHERE cid=? AND status='ready'", (cid,))
                c.execute("UPDATE candidate_generations SET status='ready' WHERE id=?", (generation,))
            self._limited_transaction(publish, deadline, cancel)
            return generation
        except BaseException as error:
            if isinstance(error, sqlite3.OperationalError):
                try:
                    self._check(deadline, cancel)
                except (CandidateCancelled, CandidateLimit) as interrupted:
                    error = interrupted
            # Marker failure does not replace the primary operation error.
            # Closing defers the marker to existing reopen invalidation.
            if not self._closing:
                try:
                    self.transaction(lambda c: c.execute("UPDATE candidate_generations SET status='invalid' WHERE id=? AND status='building'", (generation,)))
                except BaseException as cleanup_error:
                    raise error from cleanup_error
            raise error

    def lease(self, cid, *, cancel=None, anchor=None, execution_context=None):
        if execution_context is None:
            execution_context = self._owner_context
        self._wal_check()
        deadline = time.monotonic() + self.budget.read_seconds
        self._check(deadline, cancel)
        def acquire(c):
            with self._condition:
                if self._closing:
                    raise CandidateCancelled("Candidate store closing")
                current = c.execute("SELECT epoch,version,highwater FROM candidate_source WHERE cid=?", (cid,)).fetchone() or (1, 0, 0)
                requested = current if anchor is None else anchor
                if requested[0] != current[0] or requested[1] > current[1] or requested[2] > current[2]:
                    raise CandidateSourceChanged("Captured source changed")
                row = c.execute("SELECT id,epoch,codec,applied FROM candidate_generations WHERE cid=? AND status='ready' ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
                if row is None or row[1] != current[0] or row[2] != CODEC or row[3] != current[1]:
                    raise CandidateInvalid("No current index generation")
                self._leases[row[0]] = self._leases.get(row[0], 0) + 1
                return row[0], requested
        generation, anchor = self.execute(acquire)
        # The constructor owns the acquired generation even if physical close fails.
        return CandidateReadLease(self, cid, generation, anchor, deadline, cancel, execution_context)

    def _release(self, generation):
        with self._condition:
            self._leases[generation] -= 1
            if not self._leases[generation]:
                del self._leases[generation]
            self._condition.notify_all()

    def project_history(self, cid, text, *, cancel=None, anchor=None,
                        execution_context=None, quoted_message=None):
        from .service import _project_model_request_pages
        if execution_context is not None and not isinstance(execution_context, ExecutionContext):
            raise TypeError("Expected an ExecutionContext")
        cancel = _HistoryCancellation(execution_context, cancel)
        anchor = self._anchor(cid) if anchor is None else anchor
        h = anchor[2]
        deadline = time.monotonic() + self.budget.read_seconds
        if self.reads_enabled:
            try:
                with self.lease(cid, cancel=cancel, anchor=anchor, execution_context=execution_context) as lease:
                    result = _project_model_request_pages(lease.pages(), text, quoted_message)
                    self._check(deadline, cancel)
                    return result
            except CandidateInvalid:
                pass  # Discard partial projections; retry original pages at the same H.
        repository = ConversationRepository(self)
        def pages():
            after = 0
            while True:
                self._check(deadline, cancel)
                rows = repository.list_messages(cid, after_ordinal=after, through_ordinal=h, limit=self.budget.page_rows)
                self._check(deadline, cancel)
                if self._anchor(cid)[0] != anchor[0]:
                    raise CandidateSourceChanged("Captured source changed")
                yield rows
                if len(rows) < self.budget.page_rows:
                    return
                after = rows[-1].ordinal
                del rows
        result = _project_model_request_pages(pages(), text, quoted_message)
        self._check(deadline, cancel)
        return result

    def close(self):
        with self._condition:
            self._closing = True
            deadline = time.monotonic() + self.budget.close_seconds
            for job in self._candidate_jobs.values():
                job["cancel"].stopped.set()
            failed = [reader for reader in self._failed_readers
                      if reader._owner == threading.get_ident()]
            finished_jobs = [job for job in self._candidate_jobs.values()
                             if job["finished"] and job["owner"] == threading.get_ident()]
        cleanup_error = None
        for reader in failed:
            try:
                reader.close()  # Explicit store close retries only failed owner-thread closes.
            except Exception as error:
                cleanup_error = error
        for job in finished_jobs:
            try:
                self._close_job_reader(job)
            except Exception as error:
                cleanup_error = error
            finally:
                if job["connection"] is None:
                    with self._condition:
                        self._candidate_jobs.pop(id(job), None)
                        self._condition.notify_all()
        with self._condition:
            while self._leases or self._candidate_jobs:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CandidateLimit("active-maintenance" if self._candidate_jobs else "active-leases") from cleanup_error
                self._condition.wait(remaining)
        super().close()


class CandidateReadLease:
    def __init__(self, store, cid, generation, anchor, deadline, cancel, context=None):
        self.store, self.cid, self.generation = store, cid, generation
        self.epoch, self.version, self.h = anchor
        self.deadline = deadline
        self.cancel = None
        self.connection = None
        self._resource = None
        self._reader_done = threading.Event()
        self._resources = None
        self._owner = threading.get_ident()
        self._generation_released = False
        try:
            self.cancel = _HistoryCancellation(context, cancel)
            self._resources = context.owner_resources if context is not None else None
            if context is not None:
                self._resource = self._resources.acquire(
                    self, self._reader_done.is_set, context.scope,
                    cancel_callback=self.cancel.stopped.set)
            store._check(deadline, self.cancel)
            self.connection = sqlite3.connect(str(store.workspace.database), isolation_level=None,
                                               timeout=min(5.0, store.budget.read_seconds))
            store._check(deadline, self.cancel)
            self.connection.execute("PRAGMA query_only=ON")
            self.connection.execute("BEGIN")
            self.connection.set_progress_handler(lambda: int(store._closing or store._interrupted(deadline, self.cancel)), 100)
            identity = self.connection.execute("SELECT value FROM candidate_metadata WHERE name='source_id'").fetchone()[0]
            if identity != store.workspace.identity:
                raise CandidateInvalid("Read source identity changed")
        except BaseException as error:
            try:
                try:
                    self._close_connection()
                except BaseException as cleanup_error:
                    raise error from cleanup_error
            finally:
                self._finish_generation_close()
            if isinstance(error, sqlite3.OperationalError):
                store._check(deadline, self.cancel)
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _check(self):
        self.store._check(self.deadline, self.cancel)
        self.store._wal_check()
        if self.store._anchor(self.cid)[0] != self.epoch:
            raise CandidateSourceChanged("Source epoch changed")

    def pages(self):
        try:
            yield from self._pages()
        except sqlite3.OperationalError:
            self._check()
            raise

    def _pages(self):
        c = self.connection
        self._check()
        cursor = c.execute("SELECT m.ordinal,m.kind,m.payload_json,f.ordinal,f.memory_key,f.payload_hash FROM messages m LEFT JOIN candidate_facts f ON f.generation=? AND f.cid=m.conversation_id AND f.ordinal=m.ordinal WHERE m.conversation_id=? AND m.ordinal<=? ORDER BY m.ordinal", (self.generation, self.cid, self.h))
        count = 0
        try:
            while True:
                self._check()
                rows = cursor.fetchmany(self.store.budget.page_rows)
                if not rows:
                    break
                for ordinal, kind, payload, fact_ordinal, key, digest in rows:
                    if ordinal != fact_ordinal or key != _key(payload, kind) or digest != _hash(payload):
                        raise CandidateInvalid("Index facts changed")
                    count += 1
                del rows
        finally:
            cursor.close()
        total = c.execute("SELECT COUNT(*) FROM candidate_facts WHERE generation=? AND cid=? AND ordinal<=?", (self.generation, self.cid, self.h)).fetchone()[0]
        if total != count:
            raise CandidateInvalid("Index membership changed")
        after = 0
        while True:
            self._check()
            cursor = c.execute("SELECT m.id,m.conversation_id,m.request_id,m.ordinal,m.role,m.kind,m.payload_version,m.payload_json FROM messages m JOIN candidate_facts f ON f.generation=? AND f.cid=m.conversation_id AND f.ordinal=m.ordinal WHERE m.conversation_id=? AND m.ordinal>? AND m.ordinal<=? AND (f.memory_key IS NULL OR m.ordinal=(SELECT MAX(v.ordinal) FROM candidate_facts v WHERE v.generation=f.generation AND v.cid=f.cid AND v.memory_key=f.memory_key AND v.ordinal<=?)) ORDER BY m.ordinal LIMIT ?", (self.generation, self.cid, after, self.h, self.h, self.store.budget.page_rows))
            try:
                rows = cursor.fetchall()
                page = [_row_to_message(row) for row in rows]
            finally:
                cursor.close()
            if not page:
                return
            after = page[-1].ordinal
            last = len(page) < self.store.budget.page_rows
            del rows
            self._check()
            yield page
            del page
            if last:
                return

    def _close_connection(self):
        try:
            if self.connection is not None:
                try:
                    self.connection.set_progress_handler(None, 0)
                    self.connection.rollback()
                finally:
                    self.connection.close()
                    self.connection = None
        finally:
            if self.connection is None:
                self._reader_done.set()
            if self._resource is not None:
                self._resource.request_close()
                self._resources.reap()

    def _finish_generation_close(self):
        with self.store._condition:
            if self.connection is None:
                self.store._failed_readers.discard(self)
                if not self._generation_released:
                    self._generation_released = True
                    self.store._release(self.generation)
            else:
                self.store._failed_readers.add(self)

    def close(self):
        if threading.get_ident() != self._owner:
            raise RuntimeError("Candidate read lease must close on its owner thread")
        try:
            if self.connection is not None:
                self._close_connection()
        finally:
            self._finish_generation_close()
