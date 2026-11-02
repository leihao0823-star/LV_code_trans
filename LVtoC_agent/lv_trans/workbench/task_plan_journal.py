"""Explicit TaskPlan candidate journals and projections, never execution authority.

Each newly created SQLite journal belongs to one plan and request. Revision is
also the contiguous sequence number. Readers require a separately retained tip;
a journal tail or adjacent sidecar cannot supply that trust input. Limits and
deadlines are cooperative, not an OS-level memory or hard-time guarantee.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from ..application.task_plan import PlanStep, TaskPlan
from ..contracts.errors import InternalContractError
from .recovery import RecoveryLimits


_PROFILE = "a07-task-plan-candidate-v1"
_SCHEMA_VERSION = 1
_GENESIS = "0" * 64
_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_DDL = (
    "CREATE TABLE candidate_meta (slot INTEGER PRIMARY KEY CHECK(slot=1), "
    "profile TEXT NOT NULL, journal_id TEXT NOT NULL, plan_id TEXT NOT NULL, "
    "request_id TEXT NOT NULL)",
    "CREATE TABLE candidate_revisions (revision INTEGER PRIMARY KEY CHECK(revision>=1), "
    "plan_json TEXT NOT NULL, previous_digest TEXT NOT NULL, digest TEXT NOT NULL)",
)
_PROJECTION_FIELDS = frozenset(("profile", "schema_version", "kind", "journal_id",
                                "plan_id", "request_id", "revision", "plan_json",
                                "previous_digest", "digest"))


class PlanJournalError(ValueError):
    """Fixed candidate diagnostic; it never carries user SQL or plan contents."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _require(condition, reason):
    if not condition:
        raise PlanJournalError(reason)


def _identity(value):
    _require(type(value) is str and _ID.fullmatch(value) is not None, "invalid_identity")


def _digest(value):
    _require(type(value) is str and _SHA.fullmatch(value) is not None, "invalid_digest")


@dataclass(frozen=True)
class JournalTip:
    journal_id: str
    plan_id: str
    request_id: str
    revision: int
    digest: str

    def __post_init__(self):
        for value in (self.journal_id, self.plan_id, self.request_id):
            _identity(value)
        _require(type(self.revision) is int and 1 <= self.revision <= 2 ** 63 - 1,
                 "invalid_revision")
        _digest(self.digest)


def _tip(value):
    _require(type(value) is JournalTip, "external_tip_required")
    try:
        return JournalTip(*(object.__getattribute__(value, name) for name in
                            ("journal_id", "plan_id", "request_id", "revision", "digest")))
    except AttributeError:
        raise PlanJournalError("invalid_external_tip") from None


def _limits(value):
    _require(type(value) is RecoveryLimits, "explicit_limits_required")
    try:
        result = RecoveryLimits(*(object.__getattribute__(value, name) for name in
                                  ("max_bytes", "max_rows", "timeout_seconds")))
    except (AttributeError, TypeError, ValueError):
        raise PlanJournalError("invalid_limits") from None
    _require(result.max_bytes < 2 ** 63 - 1 and result.max_rows < 2 ** 63 - 1,
             "invalid_limits")
    return result


def _tick(deadline):
    _require(time.monotonic() <= deadline, "time_budget_exhausted")


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def _bytes(text, limits):
    _require(type(text) is str and len(text) <= limits.max_bytes, "byte_limit")
    try:
        raw = str.encode(text, "utf-8")
    except UnicodeError:
        raise PlanJournalError("invalid_utf8") from None
    _require(len(raw) <= limits.max_bytes, "byte_limit")
    return raw


def _freeze_plan(plan, limits):
    """Rebuild declared fields before calling fixed methods on fresh records."""
    _require(type(plan) is TaskPlan, "task_plan_required")
    remaining = [limits.max_bytes]

    def cost(amount):
        remaining[0] -= amount
        _require(remaining[0] >= 0, "byte_limit")

    def text(value):
        _require(type(value) is str, "invalid_plan_data")
        _require(len(value) <= remaining[0], "byte_limit")
        try:
            cost(len(str.encode(value, "utf-8")) + 2)
        except UnicodeError:
            raise PlanJournalError("invalid_utf8") from None
        return value

    def sequence(value):
        _require(type(value) is tuple, "invalid_plan_data")
        cost(2 + len(value))
        return value

    def ids(value):
        return tuple(text(item) for item in sequence(value))

    def pairs(value):
        result = []
        for pair in sequence(value):
            _require(type(pair) is tuple and len(pair) == 2, "invalid_plan_data")
            cost(3)
            result.append((text(pair[0]), text(pair[1])))
        return tuple(result)

    def field(record, name):
        try:
            return object.__getattribute__(record, name)
        except AttributeError:
            raise PlanJournalError("invalid_plan_data") from None

    try:
        steps = []
        for step in sequence(field(plan, "steps")):
            _require(type(step) is PlanStep, "invalid_plan_data")
            cost(100)
            steps.append(PlanStep(text(field(step, "step_id")), text(field(step, "action")),
                                  text(field(step, "target")), ids(field(step, "sources")),
                                  ids(field(step, "depends_on")), ids(field(step, "permissions")),
                                  pairs(field(step, "completed_facts")),
                                  ids(field(step, "needs_confirmation"))))
        fresh = TaskPlan(text(field(plan, "plan_id")), text(field(plan, "request_id")),
                         pairs(field(plan, "source_bindings")),
                         text(field(plan, "configuration_sha256")),
                         pairs(field(plan, "skill_bindings")),
                         text(field(plan, "resource_identity_sha256")), tuple(steps),
                         field(plan, "version"))
        wire = _json(TaskPlan.to_dict(fresh))
        _bytes(wire, limits)
        return fresh, wire
    except (InternalContractError, TypeError, RecursionError):
        raise PlanJournalError("invalid_task_plan") from None


def _parse_plan(wire, limits):
    _bytes(wire, limits)
    try:
        plan = TaskPlan.from_json(wire)
    except (InternalContractError, ValueError, TypeError, RecursionError):
        raise PlanJournalError("invalid_task_plan") from None
    fresh, canonical = _freeze_plan(plan, limits)
    _require(wire == canonical, "noncanonical_plan")
    return fresh


def _path(value, limits, *, new=False, database=False):
    path = Path(value).absolute()
    _require(path.parent.resolve() == path.parent, "noncanonical_path")
    if database:
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                Path(str(path) + suffix).lstat()
            except FileNotFoundError:
                continue
            raise PlanJournalError("unbound_database_sidecar")
    try:
        info = path.lstat()
    except FileNotFoundError:
        if new:
            return path
        raise PlanJournalError("missing_candidate") from None
    if new:
        raise FileExistsError(str(path))
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
             and not getattr(info, "st_file_attributes", 0) & 0x400,
             "invalid_candidate_file")
    _require(info.st_size <= limits.max_bytes, "byte_limit")
    return path


def _pages(connection, limits, deadline):
    _tick(deadline)
    size = connection.execute("PRAGMA page_size").fetchone()[0]
    count = connection.execute("PRAGMA page_count").fetchone()[0]
    _require(type(size) is int and type(count) is int and size > 0 and count >= 0
             and size * count <= limits.max_bytes, "physical_byte_limit")


@contextmanager
def _connection(path, *, writable, deadline):
    connection = None
    try:
        mode = "rw" if writable else "ro"
        connection = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True,
                                     timeout=0, isolation_level=None)
        connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        yield connection
    except sqlite3.Error as error:
        if time.monotonic() > deadline:
            reason = "time_budget_exhausted"
        elif "locked" in str(error).lower() or "busy" in str(error).lower():
            reason = "database_busy"
        else:
            reason = "invalid_candidate_database"
        raise PlanJournalError(reason) from None
    finally:
        if connection is not None:
            if connection.in_transaction:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
            connection.close()


def _schema(connection):
    expected = [("table", name, name, sql) for name, sql in
                zip(("candidate_meta", "candidate_revisions"), _DDL)]
    observed = connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY name LIMIT 3").fetchall()
    _require(observed == expected, "unknown_candidate_schema")
    _require(connection.execute("PRAGMA user_version").fetchone() == (_SCHEMA_VERSION,),
             "unknown_candidate_version")
    _require(connection.execute("PRAGMA journal_mode").fetchone() == ("delete",),
             "unbound_database_journal_mode")
    _require(connection.execute("PRAGMA integrity_check").fetchone() == ("ok",),
             "candidate_integrity")


def _record_digest(journal_id, plan_id, request_id, revision, wire, previous):
    material = [_PROFILE, _SCHEMA_VERSION, journal_id, plan_id, request_id,
                revision, previous, wire]
    return hashlib.sha256(str.encode(_json(material), "utf-8")).hexdigest()


def _insert_revision(connection, row):
    connection.execute("INSERT INTO candidate_revisions VALUES (?,?,?,?)", row)


def _verify(connection, expected_tip, limits, deadline):
    _pages(connection, limits, deadline)
    _schema(connection)
    meta = connection.execute("SELECT * FROM candidate_meta ORDER BY slot LIMIT 2").fetchall()
    _require(meta == [(1, _PROFILE, expected_tip.journal_id, expected_tip.plan_id,
                       expected_tip.request_id)], "journal_identity_mismatch")
    previous, count, consumed = _GENESIS, 0, 0
    last_plan = last_row = None
    rows = connection.execute(
        "SELECT revision,plan_json,previous_digest,digest FROM candidate_revisions "
        "ORDER BY revision LIMIT ?", (limits.max_rows + 1,))
    for row in rows:
        _tick(deadline)
        count += 1
        _require(count <= limits.max_rows, "row_limit")
        revision, wire, prior, digest = row
        _require(type(revision) is int and revision == count, "revision_gap")
        _require(prior == previous, "previous_digest_mismatch")
        _digest(digest)
        consumed += len(_bytes(wire, limits))
        _require(consumed <= limits.max_bytes, "byte_limit")
        plan = _parse_plan(wire, limits)
        _require((plan.plan_id, plan.request_id) == (expected_tip.plan_id, expected_tip.request_id),
                 "plan_identity_mismatch")
        _require(digest == _record_digest(expected_tip.journal_id, plan.plan_id,
                                          plan.request_id, revision, wire, prior),
                 "record_digest_mismatch")
        previous, last_plan, last_row = digest, plan, row
    _require(count == expected_tip.revision and previous == expected_tip.digest,
             "external_tip_mismatch")
    _tick(deadline)
    return last_plan, last_row, consumed


def create_journal(path, plan, *, journal_id, limits):
    """Create a new candidate namespace and its first full TaskPlan revision."""
    limits = _limits(limits)
    deadline = time.monotonic() + limits.timeout_seconds
    _identity(journal_id)
    plan, wire = _freeze_plan(plan, limits)
    path = _path(path, limits, new=True, database=True)
    digest = _record_digest(journal_id, plan.plan_id, plan.request_id, 1, wire, _GENESIS)
    tip = JournalTip(journal_id, plan.plan_id, plan.request_id, 1, digest)
    _tick(deadline)
    # Reserve exclusively. Failed creation remains diagnostic material, never reused.
    with path.open("xb"):
        pass
    with _connection(path, writable=True, deadline=deadline) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("BEGIN IMMEDIATE")
        for statement in _DDL:
            connection.execute(statement)
        connection.execute("PRAGMA user_version=1")
        connection.execute("INSERT INTO candidate_meta VALUES (1,?,?,?,?)",
                           (_PROFILE, journal_id, plan.plan_id, plan.request_id))
        _insert_revision(connection, (1, wire, _GENESIS, digest))
        _pages(connection, limits, deadline)
        connection.commit()
    return tip


def append_plan(path, plan, *, expected_tip, limits):
    """Compare the complete current chain and append under one SQLite write lock."""
    limits, expected_tip = _limits(limits), _tip(expected_tip)
    deadline = time.monotonic() + limits.timeout_seconds
    plan, wire = _freeze_plan(plan, limits)
    _require((plan.plan_id, plan.request_id) == (expected_tip.plan_id, expected_tip.request_id),
             "plan_identity_mismatch")
    path = _path(path, limits, database=True)
    with _connection(path, writable=True, deadline=deadline) as connection:
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("BEGIN IMMEDIATE")
        unused, unused_row, consumed = _verify(connection, expected_tip, limits, deadline)
        revision = expected_tip.revision + 1
        _require(revision <= limits.max_rows, "row_limit")
        _require(consumed + len(_bytes(wire, limits)) <= limits.max_bytes, "byte_limit")
        digest = _record_digest(expected_tip.journal_id, plan.plan_id, plan.request_id,
                                revision, wire, expected_tip.digest)
        tip = JournalTip(expected_tip.journal_id, plan.plan_id, plan.request_id, revision, digest)
        _insert_revision(connection, (revision, wire, expected_tip.digest, digest))
        _pages(connection, limits, deadline)
        connection.commit()
    return tip


def _read_record(path, expected_tip, limits, deadline):
    path = _path(path, limits, database=True)
    with _connection(path, writable=False, deadline=deadline) as connection:
        connection.execute("BEGIN")
        plan, row, unused = _verify(connection, expected_tip, limits, deadline)
        return plan, row


def read_plan(path, *, expected_tip, limits):
    """Read a full revision only when all history matches the external endpoint."""
    limits, expected_tip = _limits(limits), _tip(expected_tip)
    plan, unused = _read_record(path, expected_tip, limits,
                               time.monotonic() + limits.timeout_seconds)
    return plan


def _write_projection(path, raw):
    with path.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def create_projection(journal_path, destination, *, expected_tip, limits):
    """Replay a validated journal to one new data-only JSON projection."""
    limits, expected_tip = _limits(limits), _tip(expected_tip)
    deadline = time.monotonic() + limits.timeout_seconds
    destination = _path(destination, limits, new=True)
    unused, row = _read_record(journal_path, expected_tip, limits, deadline)
    revision, wire, previous, digest = row
    value = dict(profile=_PROFILE, schema_version=_SCHEMA_VERSION,
                 kind="task_plan_candidate_projection", journal_id=expected_tip.journal_id,
                 plan_id=expected_tip.plan_id, request_id=expected_tip.request_id,
                 revision=revision, plan_json=wire, previous_digest=previous, digest=digest)
    raw = _bytes(_json(value), limits)
    _tick(deadline)
    _write_projection(destination, raw)
    _tick(deadline)
    return expected_tip


def _read_projection_json(path, limits):
    path = _path(path, limits)
    try:
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            _require(size <= limits.max_bytes, "byte_limit")
            raw = stream.read(size + 1)
        _require(len(raw) == size, "projection_changed_during_read")
        _require(len(raw) <= limits.max_bytes, "byte_limit")

        def pairs(values):
            result = {}
            for key, value in values:
                _require(key not in result, "duplicate_projection_field")
                result[key] = value
            return result

        def invalid(value):
            raise PlanJournalError("invalid_projection_number")

        return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=invalid)
    except (OSError, UnicodeError, ValueError, OverflowError, RecursionError) as error:
        if isinstance(error, PlanJournalError):
            raise
        raise PlanJournalError("invalid_projection") from None


def read_projection(path, *, expected_tip, limits):
    """Authenticate the projected last record against a separately supplied tip."""
    limits, expected_tip = _limits(limits), _tip(expected_tip)
    deadline = time.monotonic() + limits.timeout_seconds
    value = _read_projection_json(path, limits)
    _require(type(value) is dict and set(value) == _PROJECTION_FIELDS, "invalid_projection_fields")
    _require(type(value["schema_version"]) is int and value["schema_version"] == _SCHEMA_VERSION
             and value["profile"] == _PROFILE and value["kind"] == "task_plan_candidate_projection",
             "unknown_projection_profile")
    tip = JournalTip(value["journal_id"], value["plan_id"], value["request_id"],
                     value["revision"], value["digest"])
    _require(tip == expected_tip, "external_tip_mismatch")
    _require(tip.revision <= limits.max_rows, "row_limit")
    previous = value["previous_digest"]
    _digest(previous)
    _require(tip.revision != 1 or previous == _GENESIS, "previous_digest_mismatch")
    plan = _parse_plan(value["plan_json"], limits)
    _require((plan.plan_id, plan.request_id) == (tip.plan_id, tip.request_id),
             "plan_identity_mismatch")
    _require(tip.digest == _record_digest(tip.journal_id, tip.plan_id, tip.request_id,
                                         tip.revision, value["plan_json"], previous),
             "record_digest_mismatch")
    _tick(deadline)
    return plan


def assess_projection(path, *, expected_tip, limits, sources, configuration_sha256,
                      skills, resource_identity_sha256, resource_observation,
                      permission_check, fact_check):
    """Use fresh observations every time; no assessment is persisted or authorizes execution."""
    plan = read_projection(path, expected_tip=expected_tip, limits=limits)
    return TaskPlan.assess_resume(
        plan, sources=sources, configuration_sha256=configuration_sha256, skills=skills,
        resource_identity_sha256=resource_identity_sha256,
        resource_observation=resource_observation, permission_check=permission_check,
        fact_check=fact_check)
