"""Rehearse R1 recovery refusals on newly owned, inert SQLite fixtures only.

This development tool supports no production database or publication adapter.
Fixture schema 1/2 and its pinned journal endpoint are unrelated to product
schemas, real source binding, crash durability or qualified Python/C execution.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import sys


ROOT = Path(__file__).resolve().parents[1]
POLICY = "synthetic-recovery-v1"
TARGETS = ("python", "c")
SCENARIOS = ("rollback", "snapshot", "forward")
EXPORT_CONSUMERS = ("preview", "export", "sdk")
BASE_EVENTS = (("accept", "run-base", "accepted-base"),
               ("execute", "run-base", "attempt-base"))
NEW_EVENTS = (("accept", "run-new", "accepted-new"),
              ("execute", "run-new", "attempt-new"),
              ("cancel", "run-new", "cancel-new"),
              ("publish", "run-published", "publication-001"),
              ("delivery", "publication-001", "delivery-001"),
              ("ack", "publication-001", "ack-001"),
              ("grant", "grant-001", "consumed"),
              ("quarantine", "resource-001", "unconfirmed"))
STATE_TABLES = ("fixture_facts", "fixture_outbox", "fixture_grants", "fixture_resources")
SCHEMA_DDL = (
    "CREATE TABLE fixture_control (target TEXT, policy TEXT, active INTEGER, epoch INTEGER)",
    "CREATE TABLE fixture_facts (seq INTEGER PRIMARY KEY, target TEXT, kind TEXT, key TEXT, receipt TEXT)",
    "CREATE TABLE fixture_outbox (key TEXT PRIMARY KEY, target TEXT, receipt TEXT, ack INTEGER)",
    "CREATE TABLE fixture_grants (key TEXT PRIMARY KEY, target TEXT, consumed INTEGER)",
    "CREATE TABLE fixture_resources (key TEXT PRIMARY KEY, target TEXT, owner TEXT, quarantined INTEGER, exit_confirmed INTEGER)")
UPGRADE_DDL = "CREATE TABLE fixture_upgrade (slot TEXT)"
JOURNAL_DDL = "CREATE TABLE fixture_journal (seq INTEGER PRIMARY KEY, target TEXT, kind TEXT, key TEXT, receipt TEXT, previous TEXT, digest TEXT)"


class RecoveryDenied(ValueError):
    """Fixed fixture diagnostic; all refusals keep public export closed."""


class _InjectedFailure(Exception):
    pass


class ExportDenied(RecoveryDenied):
    def __init__(self, reason, target, consumer):
        super().__init__(reason)
        self.receipt = dict(decision="denied", reason=reason, target=target,
                            consumer=consumer, payload_bytes=0, source_file="")


class SyntheticExportPort:
    """Admission boundary for inert fixtures; no profile can grant publication.

Reader/writer capabilities deliberately stay unused even for forged success
flags. This exercises refusal, not a production exporter or source gate.
"""

    def __init__(self, reader, writer):
        self.attempts = 0
        self.read_attempts = 0
        self.write_attempts = 0

        def observed_reader():
            self.read_attempts += 1
            return reader()

        def observed_writer(data):
            self.write_attempts += 1
            return writer(data)

        self.reader = observed_reader
        self.writer = observed_writer

    def request(self, record, target, consumer):
        self.attempts += 1
        safe_target = target if target in TARGETS else "unknown"
        safe_consumer = consumer if consumer in EXPORT_CONSUMERS else "unknown"
        reason = "synthetic_profile_not_qualified"
        if safe_target == "unknown" or safe_consumer == "unknown":
            reason = "unknown_export_identity"
        elif type(record) is not dict or record.get("target") != target:
            reason = "export_target_mismatch"
        elif record.get("protocol") != POLICY:
            reason = "unknown_recovery_profile"
        raise ExportDenied(reason, safe_target, safe_consumer)


def _require(condition, code):
    if condition is not True:
        raise RecoveryDenied(code)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _write(path, value):
    path.write_bytes(_json(value) + b"\n")


def _new_output(path, allowed_root):
    path = Path(path)
    _require(".." not in path.parts, "output_escape")
    path = path.absolute()
    root = Path(allowed_root).absolute()
    _require(root.resolve() == root, "noncanonical_output_root")
    _require(path.resolve() == path, "noncanonical_output")
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise RecoveryDenied("output_escape")
    _require(bool(relative.parts) and not path.exists(), "new_owned_output_required")
    for parent in (root,) + tuple(reversed(tuple(path.parents)[:-1])):
        if parent.exists():
            _require(not getattr(parent.lstat(), "st_file_attributes", 0) & 0x400,
                     "reparse_output")
    path.mkdir(parents=True, exist_ok=False)
    return path


def _connect(path, readonly=False):
    if readonly:
        _require(path.is_file(), "missing_fixture_database")
        return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)
    return sqlite3.connect(str(path), timeout=0)


def _state(db):
    return {name: db.execute("SELECT * FROM " + name + " ORDER BY 1").fetchall()
            for name in STATE_TABLES}


def _checksum(db):
    schema = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
    return _hash(_json(dict(schema=schema, version=db.execute("PRAGMA user_version").fetchone()[0],
                           control=db.execute("SELECT * FROM fixture_control").fetchall(), state=_state(db))))


def _journal_rows(target, events):
    previous = "0" * 64
    rows = []
    for seq, (kind, key, receipt) in enumerate(events, 1):
        event = [seq, target, kind, key, receipt]
        digest = _hash(_json([previous, event]))
        rows.append(tuple(event + [previous, digest]))
        previous = digest
    return rows


def _bundle(target):
    payload = ("inert synthetic recovery fixture: " + target + "\n").encode("utf-8")
    return payload, dict(target=target, policy=POLICY, payload_sha256=_hash(payload),
                         receipt=target + ":snapshot-receipt")


def _verified_bundle(fixture):
    payload, manifest = _bundle(fixture.target)
    try:
        path = fixture.folder / "bundle.txt"
        _require(path.stat().st_size == len(payload), "bundle_digest_mismatch")
        _require(path.read_bytes() == payload, "bundle_digest_mismatch")
        observed = json.loads((fixture.folder / "bundle-manifest.json").read_bytes())
    except (OSError, ValueError) as error:
        if isinstance(error, RecoveryDenied):
            raise
        raise RecoveryDenied("bundle_missing_or_invalid") from None
    _require(observed == manifest, "bundle_identity_mismatch")
    return payload, manifest


class Fixture:
    """New fixture namespace; no API accepts an existing business database."""

    def __init__(self, folder, target):
        _require(target in TARGETS, "unknown_target")
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=False)
        self.target = target
        self.path = self.folder / "authority.sqlite3"
        self.snapshot = self.folder / "snapshot.sqlite3"
        self.journal = self.folder / "journal.sqlite3"
        self.journal_snapshot = self.folder / "journal-snapshot.sqlite3"
        self.db = _connect(self.path)
        try:
            self._initialize()
        except BaseException:
            self.db.close()
            raise

    def _initialize(self):
        target = self.target
        self.db.execute("BEGIN IMMEDIATE")
        for sql in SCHEMA_DDL:
            self.db.execute(sql)
        self.db.execute("PRAGMA user_version=1")
        self.db.execute("INSERT INTO fixture_control VALUES (?,?,1,1)", (target, POLICY))
        self.db.executemany("INSERT INTO fixture_facts VALUES (?,?,?,?,?)",
                            [row[:5] for row in _journal_rows(target, BASE_EVENTS)])
        self.db.execute("INSERT INTO fixture_outbox VALUES ('publication-001',?,'publication-001',0)", (target,))
        self.db.execute("INSERT INTO fixture_grants VALUES ('grant-001',?,1)", (target,))
        self.db.execute("INSERT INTO fixture_resources VALUES ('resource-001',?,'synthetic-owner',1,0)", (target,))
        self.db.commit()
        self.baseline_state = _state(self.db)
        self.baseline_checksum = _checksum(self.db)
        backup = _connect(self.snapshot)
        try:
            self.db.backup(backup)
        finally:
            backup.close()
        payload, manifest = _bundle(target)
        (self.folder / "bundle.txt").write_bytes(payload)
        _write(self.folder / "bundle-manifest.json", manifest)
        journal = _connect(self.journal)
        try:
            journal.execute(JOURNAL_DDL)
            journal.execute("PRAGMA user_version=1")
            journal.executemany("INSERT INTO fixture_journal VALUES (?,?,?,?,?,?,?)", _journal_rows(target, BASE_EVENTS))
            journal.commit()
            backup = _connect(self.journal_snapshot)
            try:
                journal.backup(backup)
            finally:
                backup.close()
        finally:
            journal.close()

    def close(self):
        self.db.close()

    def migrate(self):
        self.db.execute("BEGIN IMMEDIATE")
        _control(self)
        self.db.execute(UPGRADE_DDL)
        self.db.execute("PRAGMA user_version=2")
        self.db.commit()

    def add_new_facts(self):
        # Resume synthetic writes, then freeze again. No real writer is opened.
        self.db.execute("UPDATE fixture_control SET active=0")
        self.db.commit()
        rows = _journal_rows(self.target, BASE_EVENTS + NEW_EVENTS)
        journal = _connect(self.journal)
        try:
            journal.executemany("INSERT INTO fixture_journal VALUES (?,?,?,?,?,?,?)", rows[len(BASE_EVENTS):])
            journal.commit()
        finally:
            journal.close()
        self.db.execute("BEGIN IMMEDIATE")
        self.db.executemany("INSERT INTO fixture_facts VALUES (?,?,?,?,?)", [row[:5] for row in rows[len(BASE_EVENTS):]])
        self.db.execute("UPDATE fixture_outbox SET ack=1")
        self.db.execute("UPDATE fixture_control SET active=1")
        self.db.commit()
        # This sidecar is deliberately not a trust source for completeness.
        _write(self.folder / "untrusted-journal-tip.json", dict(seq=rows[-1][0], digest=rows[-1][-1]))


def _control(fixture):
    _require(fixture.db.execute("SELECT * FROM fixture_control").fetchall() ==
             [(fixture.target, POLICY, 1, 1)], "invalid_fence_or_policy")


def _known_schema(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    _require(version in (1, 2), "unknown_fixture_schema")
    statements = SCHEMA_DDL + ((UPGRADE_DDL,) if version == 2 else ())
    expected = {sql.split()[2]: sql for sql in statements}
    _require(dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='table'")) == expected,
             "unknown_fixture_schema")
    objects = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE type!='table'").fetchall()
    wanted = [("index", "sqlite_autoindex_" + table + "_1", table, None)
              for table in ("fixture_outbox", "fixture_grants", "fixture_resources")]
    _require(sorted(objects) == sorted(wanted), "unknown_fixture_schema")


@contextmanager
def _fenced(fixture):
    fixture.db.execute("BEGIN IMMEDIATE")
    try:
        _control(fixture)
        _known_schema(fixture.db)
        yield
        _control(fixture)
    finally:
        fixture.db.rollback()


@contextmanager
def _journal_fenced(fixture):
    _require(fixture.db.in_transaction, "authority_fence_required")
    _control(fixture)
    _require(fixture.journal.is_file(), "missing_fixture_journal")
    journal = _connect(fixture.journal)
    try:
        journal.execute("BEGIN IMMEDIATE")
        yield journal
        _control(fixture)
    finally:
        journal.rollback()
        journal.close()


def _read_journal(db, limit):
    _require(db.execute("PRAGMA user_version").fetchone()[0] == 1 and
             db.execute("SELECT type,name,sql FROM sqlite_master").fetchall() ==
             [("table", "fixture_journal", JOURNAL_DDL)], "unknown_journal_schema")
    return db.execute("SELECT * FROM fixture_journal ORDER BY seq LIMIT ?", (limit,)).fetchall()


def _blocked_result(target, action):
    return dict(protocol=POLICY, target=target, action=action, public_export_allowed=False,
                source_file="", qualified_runner=False, source_binding_verified=False,
                production_schema_support=False, outbox_send_attempts=0,
                resource_released=False)


def rollback_case(fixture):
    before = _checksum(fixture.db)
    try:
        fixture.db.execute("BEGIN IMMEDIATE")
        _control(fixture)
        fixture.db.execute(UPGRADE_DDL)
        fixture.db.execute("PRAGMA user_version=2")
        fixture.db.execute("INSERT INTO fixture_facts VALUES (3,?,'accept','never-committed','never-committed')", (fixture.target,))
        raise _InjectedFailure()
    except _InjectedFailure:
        fixture.db.rollback()
    _require(_checksum(fixture.db) == before == fixture.baseline_checksum, "rollback_verification_failed")
    _require(not fixture.db.in_transaction, "transaction_not_closed")
    return dict(_blocked_result(fixture.target, "rollback_verified"), transaction_rollback_verified=True)


def restore_snapshot(fixture):
    with _fenced(fixture), _journal_fenced(fixture) as journal:
        _require(_state(fixture.db) == fixture.baseline_state, "new_facts_require_forward_recovery")
        baseline_journal = _journal_rows(fixture.target, BASE_EVENTS)
        _require(_read_journal(journal, len(baseline_journal) + 1) == baseline_journal,
                 "new_or_unknown_journal_facts")
        payload, manifest = _verified_bundle(fixture)
        backup = journal_backup = restored = restored_journal = None
        try:
            backup = _connect(fixture.snapshot, readonly=True)
            journal_backup = _connect(fixture.journal_snapshot, readonly=True)
            _require(backup.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
                     "snapshot_integrity")
            _require(journal_backup.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
                     "journal_snapshot_integrity")
            _require(_checksum(backup) == fixture.baseline_checksum, "snapshot_logical_checksum")
            _require(_read_journal(journal_backup, len(baseline_journal) + 1) == baseline_journal,
                     "journal_snapshot_mismatch")
            restored_path = fixture.folder / "restored.sqlite3"
            restored_journal_path = fixture.folder / "restored-journal.sqlite3"
            _require(not restored_path.exists() and not restored_journal_path.exists(),
                     "restore_candidate_exists")
            restored = _connect(restored_path)
            restored_journal = _connect(restored_journal_path)
            backup.backup(restored)
            journal_backup.backup(restored_journal)
            _require(_checksum(restored) == fixture.baseline_checksum, "restored_snapshot_mismatch")
            _require(_read_journal(restored_journal, len(baseline_journal) + 1) == baseline_journal,
                     "restored_journal_mismatch")
            (fixture.folder / "restored-bundle.txt").write_bytes(payload)
            _write(fixture.folder / "restored-bundle-manifest.json", manifest)
        finally:
            for connection in (backup, journal_backup, restored, restored_journal):
                if connection is not None:
                    connection.close()
    return dict(_blocked_result(fixture.target, "snapshot_candidate_verified"),
                whole_fixture_snapshot_verified=True, promoted=False,
                persistent_fence_released=False)


def forward_recovery(fixture):
    with _fenced(fixture), _journal_fenced(fixture) as journal:
        _verified_bundle(fixture)
        # Endpoint is derived from the separately frozen fixture profile, never
        # from the observed journal, its row count, or its writable tip sidecar.
        expected = _journal_rows(fixture.target, BASE_EVENTS + NEW_EVENTS)
        rows = _read_journal(journal, len(expected) + 1)
        previous = "0" * 64
        for seq, row in enumerate(rows, 1):
            _require(row[0] == seq and row[1] == fixture.target and row[5] == previous,
                     "journal_sequence_or_target")
            _require(row[6] == _hash(_json([previous, list(row[:5])])), "journal_checksum")
            previous = row[6]
        _require(len(rows) == len(expected) and previous == expected[-1][-1],
                 "trusted_endpoint_missing")
        _require(fixture.db.execute("SELECT * FROM fixture_facts ORDER BY seq").fetchall() ==
                 [row[:5] for row in rows], "authority_journal_mismatch")
        state = _state(fixture.db)
        wanted = dict(fixture.baseline_state)
        wanted["fixture_facts"] = [row[:5] for row in expected]
        wanted["fixture_outbox"] = [("publication-001", fixture.target, "publication-001", 1)]
        _require(state == wanted, "authority_ledger_mismatch")
        result = dict(_blocked_result(fixture.target, "forward_projection_verified"),
                      journal_tip=previous, last_seq=len(rows), pending_outbox=[],
                      acknowledged_outbox=["publication-001"], grant_consumed=True,
                      quarantine_preserved=True, cancelled_run="run-new",
                      published_run="run-published", authority_retained=True)
        _write(fixture.folder / "projection.json", dict(result, facts=state))
    return result


def rehearse(output, targets=TARGETS, scenarios=SCENARIOS):
    for values, allowed in ((targets, TARGETS), (scenarios, SCENARIOS)):
        _require(type(values) is tuple and bool(values) and
                 all(type(value) is str and value in allowed for value in values) and
                 len(set(values)) == len(values), "invalid_fixture_selection")
    results = []
    for target in targets:
        for scenario in scenarios:
            fixture = None
            try:
                fixture = Fixture(output / (target + "-" + scenario), target)
                if scenario == "rollback":
                    result = rollback_case(fixture)
                else:
                    fixture.migrate()
                    if scenario == "snapshot":
                        result = restore_snapshot(fixture)
                    else:
                        fixture.add_new_facts()
                        try:
                            restore_snapshot(fixture)
                        except RecoveryDenied as error:
                            _require(str(error) == "new_facts_require_forward_recovery", "wrong_snapshot_refusal")
                        else:
                            raise RecoveryDenied("unsafe_snapshot_restore")
                        result = forward_recovery(fixture)
                results.append(dict(result, scenario=scenario, fixture_verified=True))
            except (RecoveryDenied, OSError, sqlite3.Error, ValueError) as error:
                results.append(dict(_blocked_result(target, "recovery_pending"),
                                    scenario=scenario, fixture_verified=False,
                                    diagnostic=str(error) if isinstance(error, RecoveryDenied) else type(error).__name__))
            finally:
                if fixture is not None:
                    fixture.close()
            folder = output / (target + "-" + scenario)
            port = SyntheticExportPort(lambda: (folder / "bundle.txt").read_bytes(),
                                       lambda data: (folder / "exported.txt").write_bytes(data))
            refusals = []
            for consumer in EXPORT_CONSUMERS:
                try:
                    port.request(results[-1], target, consumer)
                except ExportDenied as error:
                    refusals.append(error.receipt)
                else:
                    raise RecoveryDenied("unexpected_export_admission")
            _require(port.attempts == 3 and port.read_attempts == port.write_attempts == 0 and
                     not (folder / "exported.txt").exists(), "export_capability_used")
            results[-1]["export_refusals"] = refusals
            results[-1].update(export_port_attempts=port.attempts,
                               export_payload_reads=port.read_attempts,
                               export_payload_writes=port.write_attempts)
    summary = dict(protocol=POLICY, results=results, production_recovery_qualified=False,
                   full_exporters_migrated=False, real_AI_COM_LV_VM_calls=False,
                   public_export_allowed=False, source_file="")
    _write(output / "summary.json", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--target", choices=("python", "c", "both"), default="both")
    parser.add_argument("--scenario", choices=SCENARIOS + ("all",), default="all")
    parser.add_argument("--profile", choices=("legacy", "full-isolated"), default="legacy")
    args = parser.parse_args(argv)
    if not sys.flags.isolated or not sys.flags.dont_write_bytecode or sys.flags.optimize:
        parser.error("run with -I -B and assertions enabled")
    if args.profile == "full-isolated":
        if args.scenario != "all":
            parser.error("full-isolated requires the complete fixed scenario set")
        sys.path.insert(0, str(ROOT))
        sys.modules.setdefault("scripts.rehearse_recovery_contracts", sys.modules[__name__])
        from scripts import recovery_fixture_matrix as full
        try:
            output = args.out.absolute()
            result = full.run_matrix(output, TARGETS if args.target == "both" else (args.target,),
                                     allowed_root=ROOT / "output")
        except (full.MatrixDenied, OSError, sqlite3.Error, ValueError) as error:
            print(json.dumps(dict(action="recovery_pending", public_export_allowed=False,
                                  source_file="", diagnostic=type(error).__name__)))
            return 1
        print(json.dumps(dict(summary=str(output / "summary.json"), public_export_allowed=False)))
        return 0 if all(row["fixture_verified"] for row in result["results"]) else 1
    try:
        output = _new_output(args.out, ROOT / "output")
        result = rehearse(output, TARGETS if args.target == "both" else (args.target,),
                          SCENARIOS if args.scenario == "all" else (args.scenario,))
    except (RecoveryDenied, OSError) as error:
        print(json.dumps(dict(action="recovery_pending", public_export_allowed=False,
                              source_file="", diagnostic=type(error).__name__)))
        return 1
    print(json.dumps(dict(summary=str(output / "summary.json"), public_export_allowed=False)))
    return 0 if all(row["fixture_verified"] for row in result["results"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
