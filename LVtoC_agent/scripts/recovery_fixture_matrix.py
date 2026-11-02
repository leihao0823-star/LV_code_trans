"""Explicit R1 fixture matrix; no production database, publication or recovery activation.

The single authority is a new SQLite event/ledger transaction. State databases
and TaskPlan journals are projections. Every expected endpoint is frozen from
the fixture recipe before any database is written, never from an observed tail.
"""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
import stat
import sys

from lv_trans.application.task_plan import PlanStep, TaskPlan
from lv_trans.contracts.budgets import OwnerResourceObservation
from lv_trans.workbench import task_plan_journal as plans
from lv_trans.workbench.recovery import RecoveryLimits
from scripts import rehearse_recovery_contracts as legacy


PROFILE = "synthetic-r1-full-v2"
SCENARIOS = (
    "migration_rollback", "snapshot_no_new_facts", "publish_before_cancel",
    "cancel_before_publish", "outbox_prepared", "outbox_committed",
    "outbox_sent_unacked", "outbox_acknowledged", "scc_publish", "scc_partial",
    "quarantine_interrupted", "corrupt_complete_journal", "corrupt_missing_journal",
)
LIMITS = RecoveryLimits(1024 * 1024, 256, 5)
RESOURCE_WORKER_SOURCE = "import time; print('R1-WORKER',flush=True); time.sleep(30)"
DDL = (
    "CREATE TABLE meta (slot INTEGER PRIMARY KEY CHECK(slot=1), profile TEXT, target TEXT, run_id TEXT, scenario TEXT, maintenance INTEGER, initial_plan TEXT)",
    "CREATE TABLE events (seq INTEGER PRIMARY KEY, event_key TEXT UNIQUE NOT NULL, kind TEXT, payload TEXT, plan_json TEXT, previous TEXT, digest TEXT)",
    "CREATE TABLE ledger (slot INTEGER PRIMARY KEY CHECK(slot=1), state TEXT NOT NULL)",
)
UPGRADE = "CREATE TABLE fixture_upgrade (slot INTEGER)"


class MatrixDenied(ValueError):
    pass


class _Crash(Exception):
    pass


def require(value, reason):
    if value is not True:
        raise MatrixDenied(reason)


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode("utf-8")).hexdigest()


def decoded(text):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, "duplicate_json_key")
            result[key] = value
        return result
    def invalid(value):
        raise MatrixDenied("invalid_json_number")
    return json.loads(text, object_pairs_hook=pairs, parse_constant=invalid)


def write_new(path, value):
    with Path(path).open("x", encoding="utf-8") as stream:
        stream.write(canonical(value) + "\n")


def material(target):
    data = {"node-" + name + ".txt": ("inert R1 " + target + " " + name + "\n").encode("utf-8")
            for name in ("a", "b")}
    manifest = dict(profile=PROFILE, target=target,
                    members=[[name, digest(value)] for name, value in sorted(data.items())])
    return data, manifest


def receipt(target):
    return digest(canonical([PROFILE, target, material(target)[1]]))


def initial_state():
    return dict(status="new", terminal=None, terminal_count=0, cancel_requested=False,
                grant_consumed=0, outbox=None, members=[], event_count=0,
                quarantine=dict(owner="fixture-owner", pending=False, exit_confirmed=True))


def oracle_state(target, kinds):
    """Recipe oracle, separate from the producer's transition code."""
    result = initial_state()
    published, canceled = "publish" in kinds, "cancel" in kinds
    if published:
        result.update(status="published", terminal=dict(kind="published", receipt=receipt(target)),
                      terminal_count=1, grant_consumed=1, members=["node-a.txt", "node-b.txt"],
                      outbox=dict(key="publication", receipt=receipt(target), target=target,
                                  acknowledged="ack" in kinds))
    elif canceled:
        result.update(status="cancelled", terminal=dict(kind="cancelled", receipt="cancel-receipt"),
                      terminal_count=1)
    elif "execute" in kinds:
        result["status"] = "running"
    elif "accept" in kinds:
        result["status"] = "accepted"
    result["cancel_requested"] = canceled
    result["event_count"] = len(kinds)
    if "quarantine" in kinds:
        result["quarantine"].update(pending=True, exit_confirmed=False)
    return result


def make_plan(target, scenario, state):
    facts = (("terminal", digest(canonical(state["terminal"]))),) if state["terminal"] else ()
    return TaskPlan("plan-" + target + "-" + scenario, "run-" + target,
                    (("source-a", digest("synthetic-source-" + target)),), digest("fixture-config"),
                    (("fixture-skill", digest("fixture-skill")),), digest("fixture-owner"),
                    (PlanStep("generate", "generate", target, ("source-a",), (),
                              ("generate_" + target,), facts),))


def expected_kinds(scenario):
    if scenario in ("migration_rollback", "snapshot_no_new_facts"):
        return ()
    base = ("accept", "execute")
    if scenario == "publish_before_cancel":
        return base + ("publish", "cancel")
    if scenario == "cancel_before_publish":
        return base + ("cancel",)
    if scenario in ("outbox_prepared", "scc_partial"):
        return base
    if scenario in ("outbox_committed", "outbox_sent_unacked", "scc_publish"):
        return base + ("publish",)
    if scenario == "quarantine_interrupted":
        return base + ("quarantine",)
    return base + ("publish", "cancel", "ack")


def event_payload(target, kind):
    return dict(target=target, run_id="run-" + target, kind=kind,
                receipt=receipt(target) if kind in ("publish", "ack") else None,
                material_sha256=digest(canonical(material(target)[1])))


def event_row(target, kind, sequence, plan_json, previous):
    first = [sequence, kind, kind, canonical(event_payload(target, kind)), plan_json, previous]
    return tuple(first + [digest(canonical(first))])


@dataclass(frozen=True)
class Checkpoint:
    target: str
    scenario: str
    genesis: str
    row_count: int
    endpoint: str
    initial_plan_sha256: str
    plan_tip: plans.JournalTip
    schema_version: int


@dataclass(frozen=True)
class ScenarioSpec:
    checkpoint: Checkpoint
    expected_state_json: str
    snapshot_checkpoint: Checkpoint


def freeze_spec(target, scenario):
    require(target in legacy.TARGETS and scenario in SCENARIOS, "invalid_fixture_selection")
    initial = make_plan(target, scenario, initial_state())
    initial_wire = initial.to_json()
    genesis = digest(canonical([PROFILE, target, scenario, digest(initial_wire), material(target)[1]]))
    previous = genesis
    journal_id = "journal-" + target + "-" + scenario
    plan_digest = plans._record_digest(journal_id, initial.plan_id, initial.request_id, 1,
                                      plans._json(initial.to_dict()), "0" * 64)
    snapshot_tip = plans.JournalTip(journal_id, initial.plan_id, initial.request_id, 1, plan_digest)
    kinds = expected_kinds(scenario)
    for index, kind in enumerate(kinds, 1):
        plan = make_plan(target, scenario, oracle_state(target, kinds[:index]))
        previous = event_row(target, kind, index, plan.to_json(), previous)[-1]
        plan_digest = plans._record_digest(journal_id, plan.plan_id, plan.request_id, index + 1,
                                          plans._json(plan.to_dict()), plan_digest)
    tip = plans.JournalTip(journal_id, initial.plan_id, initial.request_id, len(kinds) + 1, plan_digest)
    checkpoint = Checkpoint(target, scenario, genesis, len(kinds), previous, digest(initial_wire), tip,
                            1 if scenario == "migration_rollback" else 2)
    snapshot_checkpoint = Checkpoint(target, scenario, genesis, 0, genesis,
                                     digest(initial_wire), snapshot_tip, 1)
    return ScenarioSpec(checkpoint, canonical(oracle_state(target, kinds)), snapshot_checkpoint)


class Fixture:
    """Creates a new namespace; no constructor accepts an existing database."""

    def __init__(self, folder, spec):
        require(type(spec) is ScenarioSpec and type(spec.checkpoint) is Checkpoint, "frozen_spec_required")
        self.folder = Path(folder).absolute()
        require(self.folder.resolve() == self.folder and not self.folder.exists(), "new_owned_fixture_required")
        self.folder.mkdir()
        self.spec, self.target = spec, spec.checkpoint.target
        self.authority = self.folder / "authority-journal.sqlite3"
        self.state_path = self.folder / "state.sqlite3"
        self.plan_path = self.folder / "plan-journal.sqlite3"
        self.snapshot = self.folder / "schema1-snapshot.sqlite3"
        self.db = None
        try:
            self._initialize()
        except BaseException:
            self.close()
            raise

    def _initialize(self):
        spec = self.spec
        self.db = sqlite3.connect(str(self.authority), timeout=0)
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("BEGIN IMMEDIATE")
        for sql in DDL:
            self.db.execute(sql)
        initial = make_plan(self.target, spec.checkpoint.scenario, initial_state())
        self.db.execute("INSERT INTO meta VALUES (1,?,?,?,?,1,?)",
                        (PROFILE, self.target, initial.request_id, spec.checkpoint.scenario, initial.to_json()))
        self.db.execute("INSERT INTO ledger VALUES (1,?)", (canonical(initial_state()),))
        self.db.execute("PRAGMA user_version=1")
        self.db.commit()
        backup = sqlite3.connect(str(self.snapshot))
        try:
            self.db.backup(backup)
        finally:
            backup.close()
        self.plan_tip = plans.create_journal(self.plan_path, initial,
                                             journal_id=spec.checkpoint.plan_tip.journal_id, limits=LIMITS)
        for name, data in material(self.target)[0].items():
            with (self.folder / name).open("xb") as stream:
                stream.write(data)
        for name, data in (("source-current.txt", "synthetic-source-" + self.target),
                           ("config-current.txt", "fixture-config"),
                           ("skill-current.txt", "fixture-skill"),
                           ("owner-current.txt", "fixture-owner")):
            with (self.folder / name).open("x", encoding="utf-8") as stream:
                stream.write(data)
        write_new(self.folder / "permissions-current.json", {"generate_" + self.target: True})
        write_new(self.folder / "bundle-manifest.json", material(self.target)[1])
        self.previous = spec.checkpoint.genesis
        self.sequence = 0
        self.started = False
        self.sink_path = self.folder / "fake-receiver.sqlite3"
        sink = sqlite3.connect(str(self.sink_path))
        try:
            sink.execute("CREATE TABLE effects (event_key TEXT PRIMARY KEY, receipt TEXT, attempts INTEGER)")
            sink.commit()
        finally:
            sink.close()
        self.write_state_projection()

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None

    def upgrade(self, fail=False):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            require(self.db.execute("SELECT maintenance FROM meta").fetchone() == (1,), "maintenance_required")
            self.db.execute(UPGRADE)
            self.db.execute("PRAGMA user_version=2")
            if fail:
                raise _Crash("migration_before_commit")
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def start(self):
        require(not self.started and self.sequence == 0, "fixture_start_once")
        self.db.execute("UPDATE meta SET maintenance=0")
        self.db.commit()
        self.started = True

    def state(self):
        return decoded(self.db.execute("SELECT state FROM ledger").fetchone()[0])

    def append(self, kind, fault=None):
        require(kind in ("accept", "execute", "publish", "cancel", "ack", "quarantine"), "unknown_event")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            require(self.db.execute("SELECT maintenance FROM meta").fetchone() == (0,), "maintenance_fence")
            body = canonical(event_payload(self.target, kind))
            duplicate = self.db.execute("SELECT payload FROM events WHERE event_key=?", (kind,)).fetchone()
            if duplicate:
                require(duplicate == (body,), "idempotency_payload_changed")
                self.db.rollback()
                return False
            state = self.state()
            if kind == "accept":
                require(state["status"] == "new", "invalid_accept")
                state["status"] = "accepted"
            elif kind == "execute":
                require(state["status"] == "accepted" and not state["quarantine"]["pending"], "resource_quarantined")
                state["status"] = "running"
            elif kind == "publish":
                require(not state["cancel_requested"] and state["status"] == "running", "cancelled_or_invalid_publication")
                verify_bundle(self)
                state["members"].append("node-a.txt")
                if fault == "scc_member":
                    self.db.execute("UPDATE ledger SET state=?", (canonical(state),))
                    raise _Crash("scc_first_member_uncommitted")
                state["members"].append("node-b.txt")
                state.update(status="published", terminal=dict(kind="published", receipt=receipt(self.target)),
                             terminal_count=1, grant_consumed=1,
                             outbox=dict(key="publication", receipt=receipt(self.target), target=self.target, acknowledged=False))
            elif kind == "cancel":
                state["cancel_requested"] = True
                if state["status"] != "published":
                    state.update(status="cancelled", terminal=dict(kind="cancelled", receipt="cancel-receipt"), terminal_count=1)
            elif kind == "ack":
                require(state["outbox"] is not None, "missing_outbox")
                state["outbox"]["acknowledged"] = True
            else:
                require(state["status"] == "running", "invalid_quarantine")
                state["quarantine"].update(pending=True, exit_confirmed=False)
            state["event_count"] += 1
            plan = make_plan(self.target, self.spec.checkpoint.scenario, state)
            row = event_row(self.target, kind, self.sequence + 1, plan.to_json(), self.previous)
            self.db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?)", row)
            self.db.execute("UPDATE ledger SET state=?", (canonical(state),))
            if fault:
                raise _Crash("outbox_or_ack_before_commit")
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        self.sequence, self.previous = row[0], row[-1]
        self.plan_tip = plans.append_plan(self.plan_path, plan, expected_tip=self.plan_tip, limits=LIMITS)
        self.write_state_projection()
        return True

    def freeze(self):
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("UPDATE meta SET maintenance=1")
        self.db.commit()

    def write_state_projection(self):
        db = sqlite3.connect(str(self.state_path))
        try:
            db.execute("CREATE TABLE IF NOT EXISTS projection (slot INTEGER PRIMARY KEY, state TEXT)")
            db.execute("INSERT OR REPLACE INTO projection VALUES (1,?)", (canonical(self.state()),))
            db.commit()
        finally:
            db.close()

    def receive(self, key, value):
        """Durable inert receiver: attempts may repeat; immutable effect is once."""
        db = sqlite3.connect(str(self.sink_path), timeout=0)
        try:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT receipt,attempts FROM effects WHERE event_key=?", (key,)).fetchone()
            if old:
                require(old[0] == value, "receiver_idempotency_mismatch")
                db.execute("UPDATE effects SET attempts=attempts+1 WHERE event_key=?", (key,))
            else:
                db.execute("INSERT INTO effects VALUES (?,?,1)", (key, value))
            db.commit()
        finally:
            db.close()

    def receiver_state(self):
        db = sqlite3.connect(self.sink_path.as_uri() + "?mode=ro", uri=True)
        try:
            return db.execute("SELECT * FROM effects ORDER BY event_key").fetchall()
        finally:
            db.close()


def owned_file(fixture, path):
    path = Path(path).absolute()
    require(path.parent.resolve() == path.parent and fixture.folder in path.parents, "fixture_path_escape")
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, "st_file_attributes", 0) & 0x400
            and info.st_size <= LIMITS.max_bytes, "invalid_fixture_file")
    return path


def verify_bundle(fixture):
    data, manifest = material(fixture.target)
    for name, value in data.items():
        require(owned_file(fixture, fixture.folder / name).read_bytes() == value, "bundle_identity_mismatch")
    require(decoded(owned_file(fixture, fixture.folder / "bundle-manifest.json").read_text(encoding="utf-8")) == manifest,
            "bundle_manifest_mismatch")


def bound_database(fixture, path):
    path = owned_file(fixture, path)
    for suffix in ("-wal", "-shm", "-journal"):
        require(not Path(str(path) + suffix).exists(), "unbound_database_sidecar")
    header = path.read_bytes()[:20]
    require(header[:16] == b"SQLite format 3\x00" and header[18:20] == b"\x01\x01",
            "unbound_journal_mode")
    return path


@contextmanager
def authority_snapshot(fixture, checkpoint, *, authority_path=None):
    require(type(fixture) is Fixture and type(checkpoint) is Checkpoint, "external_checkpoint_required")
    require(checkpoint.target == fixture.target, "checkpoint_target_mismatch")
    require(checkpoint.scenario == fixture.spec.checkpoint.scenario
            and type(checkpoint.row_count) is int and 0 <= checkpoint.row_count <= LIMITS.max_rows,
            "invalid_external_checkpoint")
    path = bound_database(fixture, authority_path if authority_path is not None else fixture.authority)
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        require(version in (1, 2) and version == checkpoint.schema_version, "unknown_fixture_schema")
        expected = {sql.split()[2]: sql for sql in DDL + ((UPGRADE,) if version == 2 else ())}
        require(dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='table'")) == expected,
                "unknown_fixture_schema")
        require(db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE type!='table'").fetchall() ==
                [("index", "sqlite_autoindex_events_1", "events", None)], "unknown_fixture_schema")
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "authority_integrity")
        require(db.execute("PRAGMA journal_mode").fetchone() == ("delete",), "unbound_journal_mode")
        bound_database(fixture, path)
        before = digest(path.read_bytes())
        meta = db.execute("SELECT * FROM meta").fetchall()
        require(len(meta) == 1 and meta[0][:6] == (1, PROFILE, checkpoint.target,
                "run-" + checkpoint.target, checkpoint.scenario, 1), "authority_fence_or_identity")
        initial_wire = meta[0][6]
        require(digest(initial_wire) == checkpoint.initial_plan_sha256, "initial_plan_mismatch")
        initial = TaskPlan.from_json(initial_wire)
        rows = db.execute("SELECT * FROM events ORDER BY seq LIMIT ?", (LIMITS.max_rows + 1,)).fetchall()
        require(len(rows) == checkpoint.row_count <= LIMITS.max_rows, "authority_endpoint_missing")
        previous, kinds, restored_plans = checkpoint.genesis, [], [initial]
        for index, row in enumerate(rows, 1):
            kind = row[2]
            require(kind in ("accept", "execute", "publish", "cancel", "ack", "quarantine"), "unknown_event")
            require(row[0] == index and row[1] == kind and row[3] == canonical(event_payload(checkpoint.target, kind)),
                    "event_identity_mismatch")
            kinds.append(kind)
            state = oracle_state(checkpoint.target, tuple(kinds))
            expected_plan = make_plan(checkpoint.target, checkpoint.scenario, state)
            require(row == event_row(checkpoint.target, kind, index, expected_plan.to_json(), previous),
                    "event_chain_or_plan_mismatch")
            restored_plans.append(TaskPlan.from_json(row[4]))
            previous = row[-1]
        require(previous == checkpoint.endpoint, "authority_endpoint_missing")
        state = oracle_state(checkpoint.target, tuple(kinds))
        require(db.execute("SELECT * FROM ledger").fetchall() == [(1, canonical(state))], "authority_ledger_mismatch")
        verify_bundle(fixture)
        yield state, restored_plans, before
        bound_database(fixture, path)
        require(digest(path.read_bytes()) == before, "authority_mutated_by_reader")
    finally:
        db.close()


def fresh_observation(target, state, resource=None, *, fixture=None):
    plan = make_plan(target, "observation", state)
    facts = dict(plan.steps[0].completed_facts)
    sources, config, skills, owner = (dict(plan.source_bindings), plan.configuration_sha256,
                                    dict(plan.skill_bindings), plan.resource_identity_sha256)
    permissions = {"generate_" + target: True}
    if fixture is not None:
        sources = {"source-a": digest(owned_file(fixture, fixture.folder / "source-current.txt").read_bytes())}
        config = digest(owned_file(fixture, fixture.folder / "config-current.txt").read_bytes())
        skills = {"fixture-skill": digest(owned_file(fixture, fixture.folder / "skill-current.txt").read_bytes())}
        owner = digest(owned_file(fixture, fixture.folder / "owner-current.txt").read_bytes())
        permissions = decoded(owned_file(fixture, fixture.folder / "permissions-current.json").read_text(encoding="utf-8"))
        require(type(permissions) is dict and set(permissions) == {"generate_" + target}
                and all(type(value) is bool for value in permissions.values()), "invalid_fixture_permission")
    return dict(sources=sources, configuration_sha256=config, skills=skills, resource_identity_sha256=owner,
                resource_observation=resource or OwnerResourceObservation(False, False, True),
                permission_check=lambda step, permission: permissions.get(permission) is True,
                fact_check=lambda key, value: facts.get(key) == value)


def checked_plan_endpoint(restored_plans, checkpoint):
    initial = restored_plans[0]
    expected = checkpoint.plan_tip
    require(expected.journal_id == "journal-" + checkpoint.target + "-" + checkpoint.scenario
            and expected.plan_id == initial.plan_id and expected.request_id == initial.request_id,
            "plan_identity_mismatch")
    previous = "0" * 64
    for revision, plan in enumerate(restored_plans, 1):
        previous = plans._record_digest(expected.journal_id, plan.plan_id, plan.request_id,
                                         revision, plans._json(plan.to_dict()), previous)
    require(expected.revision == len(restored_plans) and expected.digest == previous,
            "reconstructed_plan_endpoint_mismatch")


def recover(fixture, checkpoint, destination, *, observation=None, interrupt=None):
    """Only create new projections. Never replace authority or grant execution."""
    target = fixture.target
    base = dict(profile=PROFILE, target=target, action="recovery_pending", execution_authorized=False,
                public_export_allowed=False, source_file="", production_recovery_qualified=False,
                qualified_runner=False, source_binding_verified=False, production_schema_support=False,
                outbox_send_attempts=0, resource_released=False, promoted=False)
    try:
        with authority_snapshot(fixture, checkpoint) as snapshot:
            state, restored_plans, before = snapshot
            checked_plan_endpoint(restored_plans, checkpoint)
            if interrupt == "before_candidate":
                raise _Crash("before_candidate")
            destination = Path(destination).absolute()
            require(destination.parent == fixture.folder and not destination.exists(), "new_projection_required")
            destination.mkdir()
            db = sqlite3.connect(str(destination / "state.sqlite3"))
            try:
                db.execute("CREATE TABLE projection (slot INTEGER PRIMARY KEY, state TEXT)")
                db.execute("INSERT INTO projection VALUES (1,?)", (canonical(state),))
                db.commit()
            finally:
                db.close()
            if interrupt == "after_candidate":
                raise _Crash("after_candidate")
            journal_path = destination / "plan-journal.sqlite3"
            tip = plans.create_journal(journal_path, restored_plans[0], journal_id=checkpoint.plan_tip.journal_id, limits=LIMITS)
            for plan in restored_plans[1:]:
                tip = plans.append_plan(journal_path, plan, expected_tip=tip, limits=LIMITS)
            require(tip == checkpoint.plan_tip, "reconstructed_plan_endpoint_mismatch")
            projection = destination / "task-plan.json"
            plans.create_projection(journal_path, projection, expected_tip=checkpoint.plan_tip, limits=LIMITS)
            current = observation if observation is not None else fresh_observation(target, state, fixture=fixture)
            assessment = plans.assess_projection(projection, expected_tip=checkpoint.plan_tip, limits=LIMITS, **current)
            require(not assessment.execution_authorized, "candidate_must_not_authorize")
            require(digest(fixture.authority.read_bytes()) == before, "authority_mutated_by_reader")
            result = dict(base, action="projection_verified", state=state,
                          plan_revalidation_passed=assessment.revalidation_passed,
                          plan_revalidation_reasons=list(assessment.reasons),
                          plan_projection=str(projection), authority_sha256=before,
                          pending_outbox=[] if not state["outbox"] or state["outbox"]["acknowledged"] else ["publication"])
        write_new(destination / "result.json", result)
        return result
    except (MatrixDenied, plans.PlanJournalError, OSError, sqlite3.Error, ValueError, _Crash) as error:
        return dict(base, diagnostic=str(error) if isinstance(error, (MatrixDenied, _Crash)) else type(error).__name__)


def _expected_crash(call, code):
    try:
        call()
    except _Crash as error:
        require(str(error) == code, "wrong_fault_barrier")
    else:
        raise MatrixDenied("fault_barrier_not_reached")


def prepare_case(fixture):
    name = fixture.spec.checkpoint.scenario
    if name == "migration_rollback":
        _expected_crash(lambda: fixture.upgrade(True), "migration_before_commit")
        require(fixture.db.execute("PRAGMA user_version").fetchone() == (1,), "rollback_schema_changed")
        require(fixture.db.execute("SELECT name FROM sqlite_master WHERE name='fixture_upgrade'").fetchall() == [],
                "rollback_ddl_remained")
        return
    fixture.upgrade()
    if name == "snapshot_no_new_facts":
        require(fixture.db.execute("SELECT COUNT(*) FROM events").fetchone() == (0,), "new_facts_prevent_snapshot")
        checkpoint = fixture.spec.snapshot_checkpoint
        with authority_snapshot(fixture, checkpoint, authority_path=fixture.snapshot):
            candidate_path = fixture.folder / "schema1-restored-candidate.sqlite3"
            require(not candidate_path.exists(), "new_snapshot_candidate_required")
            candidate = sqlite3.connect(str(candidate_path))
            source = sqlite3.connect(fixture.snapshot.as_uri() + "?mode=ro", uri=True)
            try:
                source.backup(candidate)
            finally:
                source.close()
                candidate.close()
            with authority_snapshot(fixture, checkpoint, authority_path=candidate_path) as snapshot:
                state, restored_plans, unused = snapshot
                checked_plan_endpoint(restored_plans, checkpoint)
                require(canonical(state) == canonical(initial_state()) and len(restored_plans) == 1,
                        "snapshot_facts_mismatch")
        return
    fixture.start()
    fixture.append("accept")
    fixture.append("execute")
    if name == "cancel_before_publish":
        fixture.append("cancel")
        try:
            fixture.append("publish")
        except MatrixDenied as error:
            require(str(error) == "cancelled_or_invalid_publication", "wrong_cancel_refusal")
        else:
            raise MatrixDenied("cancelled_publication_accepted")
    elif name in ("outbox_prepared", "scc_partial"):
        _expected_crash(lambda: fixture.append("publish", "prepared" if name == "outbox_prepared" else "scc_member"),
                        "outbox_or_ack_before_commit" if name == "outbox_prepared" else "scc_first_member_uncommitted")
    elif name == "quarantine_interrupted":
        fixture.append("quarantine")
    else:
        fixture.append("publish")
        if name == "scc_publish":
            require(fixture.append("publish") is False, "duplicate_publication_added_fact")
        if name in ("publish_before_cancel", "outbox_acknowledged", "corrupt_complete_journal", "corrupt_missing_journal"):
            original = canonical(fixture.state()["terminal"])
            fixture.append("cancel")
            require(canonical(fixture.state()["terminal"]) == original, "published_receipt_reinterpreted")
        if name in ("outbox_sent_unacked", "outbox_acknowledged", "corrupt_complete_journal", "corrupt_missing_journal"):
            fixture.receive("publication", receipt(fixture.target))
            if name == "outbox_sent_unacked":
                _expected_crash(lambda: fixture.append("ack", "ack"), "outbox_or_ack_before_commit")
            else:
                fixture.append("ack")
    fixture.freeze()


def run_case(output, target, scenario):
    spec = freeze_spec(target, scenario)  # before creating any database
    write_new(Path(output) / (target + "-" + scenario + "-checkpoint.json"),
              dict(profile=PROFILE, checkpoint=asdict(spec.checkpoint),
                   expected_state_sha256=digest(spec.expected_state_json),
                   schema1_snapshot_checkpoint=asdict(spec.snapshot_checkpoint)))
    fixture = Fixture(Path(output) / (target + "-" + scenario), spec)
    result = None
    physical = None
    try:
        prepare_case(fixture)
        require(canonical(fixture.state()) == spec.expected_state_json, "producer_differs_from_frozen_oracle")
        require(fixture.previous == spec.checkpoint.endpoint and fixture.plan_tip == spec.checkpoint.plan_tip,
                "producer_endpoint_differs_from_frozen_spec")
        source_plan = plans.read_plan(fixture.plan_path, expected_tip=spec.checkpoint.plan_tip, limits=LIMITS)
        require(source_plan.to_json() == make_plan(target, scenario, fixture.state()).to_json(), "producer_plan_mismatch")
        fixture.close()
        if scenario.startswith("corrupt_"):
            fixture.state_path.write_bytes(b"corrupt projection retained as evidence")
        if scenario == "corrupt_missing_journal":
            fixture.authority.rename(fixture.folder / "withheld-authority.sqlite3")
        if scenario == "quarantine_interrupted":
            from scripts.run_native_history_benchmark import _OwnedProcessTree
            from lv_trans.application.context import (
                BudgetExceeded, ExecutionContext, ResourceLedger, ResourcePendingError, TaskLedger,
            )
            from lv_trans.contracts.budgets import BudgetPolicy
            physical = {}
            bank = ResourceLedger()
            context = ExecutionContext(TaskLedger("r1-resource-" + target,
                policy=BudgetPolicy(identity="isolated-r1-resource", resource=1)), owner_resources=bank)
            with _OwnedProcessTree([sys.executable, "-I", "-B", "-c", RESOURCE_WORKER_SOURCE],
                                   cwd=fixture.folder, record=physical) as worker:
                require(worker.stdout.readline().rstrip(b"\r\n") == b"R1-WORKER", "resource_worker_start_failed")
                lease = bank.acquire(worker, lambda: worker.poll() is not None, context.scope)
                lease.request_close()
                witnesses = []
                def observed():
                    state = bank.observation()
                    require(state.active == 1 and state.pending == 1 and worker.poll() is None,
                            "quarantine_capacity_released")
                    for key, expected in ((worker, ResourcePendingError), (object(), BudgetExceeded)):
                        try:
                            bank.acquire(key, lambda: False, context.scope)
                        except expected:
                            pass
                        else:
                            raise MatrixDenied("new_attempt_admitted_while_quarantined")
                    witnesses.append(dict(active=state.active, pending=state.pending,
                                          worker_alive=True, new_attempt_denied=True))
                    return fresh_observation(target, decoded(spec.expected_state_json),
                                             OwnerResourceObservation(True, True, False), fixture=fixture)
                authority_before = digest(fixture.authority.read_bytes())
                for barrier in ("before_candidate", "after_candidate"):
                    require(worker.poll() is None, "resource_worker_exited_early")
                    failed = recover(fixture, spec.checkpoint, fixture.folder / barrier,
                                     observation=observed(), interrupt=barrier)
                    write_new(fixture.folder / (barrier + "-result.json"), failed)
                    require(failed["action"] == "recovery_pending" and not failed["resource_released"],
                            "interrupted_recovery_released_resource")
                    require(worker.poll() is None, "recovery_stopped_resource_worker")
                    require(digest(fixture.authority.read_bytes()) == authority_before, "interruption_changed_authority")
                result = recover(fixture, spec.checkpoint, fixture.folder / "recovered",
                                 observation=observed())
                require(worker.poll() is None and result["plan_revalidation_passed"] is False
                        and "resource_pending" in result["plan_revalidation_reasons"], "quarantine_not_preserved")
                result["resource_interruption_witnesses"] = witnesses
            require(physical["after_cleanup"]["active_processes"] == 0 and physical["direct_process_reaped"],
                    "fixture_worker_cleanup_failed")
            bank.reap()
            require(bank.observation().active == 0, "fixture_resource_cleanup_unconfirmed")
            result["fixture_only_resource_cleanup_confirmed"] = True
        else:
            result = recover(fixture, spec.checkpoint, fixture.folder / "recovered")
        missing = scenario == "corrupt_missing_journal"
        require(result["action"] == ("recovery_pending" if missing else "projection_verified"), "unexpected_recovery_outcome")
        if not missing:
            require(canonical(result["state"]) == spec.expected_state_json, "recovered_state_differs")
            require(result["state"]["terminal_count"] <= 1 and result["state"]["grant_consumed"] <= 1,
                    "duplicate_terminal_or_grant")
            for key in result["pending_outbox"]:
                fixture.receive(key, receipt(target))
                fixture.receive(key, receipt(target))
        effects = fixture.receiver_state()
        require(len(effects) <= 1 and all(row[1] == receipt(target) for row in effects), "duplicate_receiver_effect")
        port = legacy.SyntheticExportPort(lambda: b"must-not-read", lambda data: None)
        refusals = []
        for consumer in legacy.EXPORT_CONSUMERS:
            try:
                port.request(dict(protocol=legacy.POLICY, target=target, verified=True,
                                  recovery_pending=False), target, consumer)
            except legacy.ExportDenied as error:
                refusals.append(error.receipt)
        require(len(refusals) == 3 and port.read_attempts == port.write_attempts == 0, "fixture_export_opened")
        result.update(scenario=scenario, fixture_verified=True, fake_receiver_rows=[list(x) for x in effects],
                      export_refusals=refusals, physical_resource_witness=physical,
                      fixture_schema_support_only=True, original_business_database_accessed=False)
        write_new(fixture.folder / "case-result.json", result)
        return result
    finally:
        fixture.close()


def run_matrix(output, targets=legacy.TARGETS, *, allowed_root=None):
    require(type(targets) is tuple and bool(targets) and len(set(targets)) == len(targets)
            and all(target in legacy.TARGETS for target in targets), "invalid_fixture_selection")
    output = legacy._new_output(output, allowed_root or legacy.ROOT / "output")
    write_new(output / "frozen-specs.json", [dict(target=target, scenario=scenario,
              authority_endpoint=freeze_spec(target, scenario).checkpoint.endpoint,
              plan_endpoint=freeze_spec(target, scenario).checkpoint.plan_tip.digest)
              for target in targets for scenario in SCENARIOS])
    rows = [run_case(output, target, scenario) for target in targets for scenario in SCENARIOS]
    summary = dict(profile=PROFILE, results=rows, all_fixture_conditions_verified=True,
                   production_recovery_qualified=False, public_export_allowed=False,
                   execution_authorized=False, actual_business_database_accessed=False)
    write_new(output / "summary.json", summary)
    return summary
