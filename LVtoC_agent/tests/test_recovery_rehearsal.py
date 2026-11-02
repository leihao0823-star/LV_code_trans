"""R1 synthetic recovery witnesses; no product database or exporter qualification."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import rehearse_recovery_contracts as recovery


pytestmark = pytest.mark.contract


@pytest.fixture(params=recovery.TARGETS)
def target(request):
    return request.param


@pytest.fixture
def fixture(tmp_path, target):
    value = recovery.Fixture(tmp_path / "fixture", target)
    try:
        yield value
    finally:
        value.close()


def _assert_export_closed(row):
    assert row["public_export_allowed"] is False
    assert row["source_file"] == ""
    assert row["qualified_runner"] is False
    assert row["source_binding_verified"] is False
    assert row["production_schema_support"] is False
    assert row["outbox_send_attempts"] == 0
    assert row["resource_released"] is False


def _assert_refusal_receipts(row):
    receipts = row["export_refusals"]
    assert len(receipts) == 3
    assert {value["consumer"] for value in receipts} == {"preview", "export", "sdk"}
    assert all(value["decision"] == "denied" and value["target"] == row["target"] and
               value["payload_bytes"] == 0 and value["source_file"] == "" for value in receipts)
    assert row["export_port_attempts"] == 3
    assert row["export_payload_reads"] == row["export_payload_writes"] == 0


@pytest.mark.parametrize("scenario", recovery.SCENARIOS)
def test_recovery_three_windows_keep_target_and_export_boundary(tmp_path, target, scenario):
    output = recovery._new_output(tmp_path / "owned", tmp_path)
    result = recovery.rehearse(output, (target,), (scenario,))
    assert json.loads((output / "summary.json").read_bytes()) == result
    assert result["production_recovery_qualified"] is False
    assert result["full_exporters_migrated"] is False
    assert len(result["results"]) == 1
    row = result["results"][0]
    assert row["target"] == target
    assert row["fixture_verified"] is True
    _assert_export_closed(row)
    _assert_refusal_receipts(row)
    folder = output / (target + "-" + scenario)
    db = recovery._connect(folder / "authority.sqlite3", readonly=True)
    try:
        assert db.execute("SELECT * FROM fixture_control").fetchall() == [(target, recovery.POLICY, 1, 1)]
        assert db.execute("SELECT target,quarantined,exit_confirmed FROM fixture_resources").fetchall() == [(target, 1, 0)]
        assert db.execute("SELECT consumed FROM fixture_grants").fetchall() == [(1,)]
        if scenario == "rollback":
            assert db.execute("PRAGMA user_version").fetchone()[0] == 1
            assert db.execute("SELECT name FROM sqlite_master WHERE name='fixture_upgrade'").fetchall() == []
            assert db.execute("SELECT COUNT(*) FROM fixture_facts").fetchone()[0] == 2
            assert row["transaction_rollback_verified"] is True
        elif scenario == "snapshot":
            assert row["whole_fixture_snapshot_verified"] is True
            assert row["promoted"] is False and row["persistent_fence_released"] is False
            assert (folder / "restored-bundle.txt").read_bytes() == recovery._bundle(target)[0]
            restored = recovery._connect(folder / "restored.sqlite3", readonly=True)
            try:
                assert restored.execute("PRAGMA user_version").fetchone()[0] == 1
                assert restored.execute("SELECT ack FROM fixture_outbox").fetchall() == [(0,)]
            finally:
                restored.close()
            restored_journal = recovery._connect(folder / "restored-journal.sqlite3", readonly=True)
            try:
                assert recovery._read_journal(restored_journal, 3) == recovery._journal_rows(target, recovery.BASE_EVENTS)
            finally:
                restored_journal.close()
        else:
            assert not (folder / "restored.sqlite3").exists()
            assert row["acknowledged_outbox"] == ["publication-001"] and row["pending_outbox"] == []
            assert row["cancelled_run"] != row["published_run"]
            assert row["grant_consumed"] is True and row["quarantine_preserved"] is True
            assert row["authority_retained"] is True
            projection = json.loads((folder / "projection.json").read_bytes())
            assert projection["target"] == target and projection["public_export_allowed"] is False
            assert all(fact[1] == target for fact in projection["facts"]["fixture_facts"])
    finally:
        db.close()


@pytest.mark.parametrize("change", ["accept", "execute", "cancel", "publish", "delivery", "ack", "grant", "quarantine"])
def test_recovery_snapshot_refuses_every_new_fact_window(fixture, change):
    fixture.migrate()
    if change in ("accept", "execute", "cancel", "publish", "delivery"):
        fixture.db.execute("INSERT INTO fixture_facts VALUES (3,?,?,?,?)",
                           (fixture.target, change, "new-key", "new-receipt"))
    elif change == "ack":
        fixture.db.execute("UPDATE fixture_outbox SET ack=1")
    elif change == "grant":
        fixture.db.execute("UPDATE fixture_grants SET consumed=0")
    else:
        fixture.db.execute("UPDATE fixture_resources SET quarantined=0,exit_confirmed=1")
    fixture.db.commit()
    before = recovery._checksum(fixture.db)
    with pytest.raises(recovery.RecoveryDenied, match="new_facts_require_forward_recovery"):
        recovery.restore_snapshot(fixture)
    assert recovery._checksum(fixture.db) == before
    assert not (fixture.folder / "restored.sqlite3").exists()


@pytest.mark.parametrize("failure", ["new_log_only", "truncated_log", "missing_log_snapshot"])
def test_recovery_snapshot_requires_same_journal_consistency_point(fixture, failure):
    fixture.migrate()
    if failure == "missing_log_snapshot":
        fixture.journal_snapshot.unlink()
    else:
        db = recovery._connect(fixture.journal)
        try:
            if failure == "new_log_only":
                rows = recovery._journal_rows(fixture.target, recovery.BASE_EVENTS + recovery.NEW_EVENTS)
                db.executemany("INSERT INTO fixture_journal VALUES (?,?,?,?,?,?,?)", rows[2:])
            else:
                db.execute("DELETE FROM fixture_journal WHERE seq=2")
            db.commit()
        finally:
            db.close()
    before = recovery._checksum(fixture.db)
    with pytest.raises(recovery.RecoveryDenied):
        recovery.restore_snapshot(fixture)
    assert recovery._checksum(fixture.db) == before
    assert not (fixture.folder / "restored.sqlite3").exists()


@pytest.mark.parametrize("failure", ["tail", "tail_self_tip", "gap", "digest", "other_target", "missing"])
def test_recovery_forward_requires_independent_complete_journal_endpoint(fixture, failure):
    fixture.migrate()
    fixture.add_new_facts()
    before = recovery._checksum(fixture.db)
    if failure == "missing":
        fixture.journal.unlink()
    else:
        db = recovery._connect(fixture.journal)
        try:
            if failure in ("tail", "tail_self_tip"):
                db.execute("DELETE FROM fixture_journal WHERE seq=(SELECT MAX(seq) FROM fixture_journal)")
                if failure == "tail_self_tip":
                    tip = db.execute("SELECT seq,digest FROM fixture_journal ORDER BY seq DESC LIMIT 1").fetchone()
                    recovery._write(fixture.folder / "untrusted-journal-tip.json", dict(seq=tip[0], digest=tip[1]))
            elif failure == "gap":
                db.execute("DELETE FROM fixture_journal WHERE seq=4")
            elif failure == "digest":
                db.execute("UPDATE fixture_journal SET digest=? WHERE seq=1", ("f" * 64,))
            else:
                other = "c" if fixture.target == "python" else "python"
                db.execute("DELETE FROM fixture_journal")
                db.executemany("INSERT INTO fixture_journal VALUES (?,?,?,?,?,?,?)",
                               recovery._journal_rows(other, recovery.BASE_EVENTS + recovery.NEW_EVENTS))
            db.commit()
        finally:
            db.close()
    with pytest.raises(recovery.RecoveryDenied):
        recovery.forward_recovery(fixture)
    assert recovery._checksum(fixture.db) == before
    assert not (fixture.folder / "projection.json").exists()


@pytest.mark.parametrize("change", ["ack", "grant", "quarantine"])
def test_recovery_forward_does_not_reinterpret_authority_ledgers(fixture, change):
    fixture.migrate()
    fixture.add_new_facts()
    if change == "ack":
        fixture.db.execute("UPDATE fixture_outbox SET ack=0")
    elif change == "grant":
        fixture.db.execute("UPDATE fixture_grants SET consumed=0")
    else:
        fixture.db.execute("UPDATE fixture_resources SET owner='different-owner'")
    fixture.db.commit()
    before = recovery._checksum(fixture.db)
    with pytest.raises(recovery.RecoveryDenied, match="authority_ledger_mismatch"):
        recovery.forward_recovery(fixture)
    assert recovery._checksum(fixture.db) == before


@pytest.mark.parametrize("failure", ["missing_payload", "changed_payload", "missing_manifest", "manifest_target"])
def test_recovery_forward_requires_bundle_evidence_and_target(fixture, failure):
    fixture.migrate()
    fixture.add_new_facts()
    if failure == "missing_payload":
        (fixture.folder / "bundle.txt").unlink()
    elif failure == "changed_payload":
        (fixture.folder / "bundle.txt").write_bytes(b"changed")
    elif failure == "missing_manifest":
        (fixture.folder / "bundle-manifest.json").unlink()
    else:
        path = fixture.folder / "bundle-manifest.json"
        value = json.loads(path.read_bytes())
        value["target"] = "c" if fixture.target == "python" else "python"
        recovery._write(path, value)
    before = recovery._checksum(fixture.db)
    with pytest.raises(recovery.RecoveryDenied):
        recovery.forward_recovery(fixture)
    assert recovery._checksum(fixture.db) == before
    assert not (fixture.folder / "projection.json").exists()


@pytest.mark.parametrize("failure", ["payload", "manifest_target", "snapshot_state", "missing_snapshot",
                                     "schema", "fence", "policy", "extra_schema"])
def test_recovery_snapshot_refuses_bad_material_or_invalid_fence(fixture, failure):
    fixture.migrate()
    if failure == "payload":
        (fixture.folder / "bundle.txt").write_bytes(b"changed")
    elif failure == "manifest_target":
        path = fixture.folder / "bundle-manifest.json"
        value = json.loads(path.read_bytes())
        value["target"] = "c" if fixture.target == "python" else "python"
        recovery._write(path, value)
    elif failure == "snapshot_state":
        db = recovery._connect(fixture.snapshot)
        try:
            db.execute("UPDATE fixture_outbox SET ack=1")
            db.commit()
        finally:
            db.close()
    elif failure == "missing_snapshot":
        fixture.snapshot.unlink()
    elif failure == "schema":
        fixture.db.execute("PRAGMA user_version=99")
    elif failure == "fence":
        fixture.db.execute("UPDATE fixture_control SET active=0")
    elif failure == "policy":
        fixture.db.execute("UPDATE fixture_control SET policy='unknown-policy'")
    else:
        fixture.db.execute("CREATE VIEW fixture_extra AS SELECT 1")
    fixture.db.commit()
    before = recovery._checksum(fixture.db)
    with pytest.raises(recovery.RecoveryDenied):
        recovery.restore_snapshot(fixture)
    assert recovery._checksum(fixture.db) == before
    assert not (fixture.folder / "restored.sqlite3").exists()


@pytest.mark.parametrize("route", ["snapshot", "forward"])
def test_recovery_actual_write_fence_covers_check_and_candidate(fixture, route, monkeypatch):
    fixture.migrate()
    if route == "forward":
        fixture.add_new_facts()
    original = recovery._state
    witnesses = []

    def observed_state(db):
        if db is fixture.db:
            assert db.in_transaction is True
            other = recovery._connect(fixture.path)
            try:
                with pytest.raises(sqlite3.OperationalError):
                    other.execute("UPDATE fixture_control SET active=0")
            finally:
                other.close()
            other_log = recovery._connect(fixture.journal)
            try:
                with pytest.raises(sqlite3.OperationalError):
                    other_log.execute("DELETE FROM fixture_journal WHERE seq=1")
            finally:
                other_log.close()
            witnesses.append("second writer denied")
        return original(db)

    monkeypatch.setattr(recovery, "_state", observed_state)
    result = recovery.restore_snapshot(fixture) if route == "snapshot" else recovery.forward_recovery(fixture)
    _assert_export_closed(result)
    assert witnesses
    assert fixture.db.in_transaction is False
    assert fixture.db.execute("SELECT active FROM fixture_control").fetchall() == [(1,)]


@pytest.mark.parametrize("scenario", recovery.SCENARIOS)
def test_recovery_failure_summary_never_exposes_export_or_source(tmp_path, target, scenario, monkeypatch):
    name = {"rollback": "rollback_case", "snapshot": "restore_snapshot", "forward": "forward_recovery"}[scenario]

    def refused(value):
        raise recovery.RecoveryDenied("injected_refusal")

    monkeypatch.setattr(recovery, name, refused)
    output = recovery._new_output(tmp_path / "failed", tmp_path)
    result = recovery.rehearse(output, (target,), (scenario,))
    row = result["results"][0]
    assert row["fixture_verified"] is False and row["action"] == "recovery_pending"
    _assert_export_closed(row)
    _assert_refusal_receipts(row)
    assert result["public_export_allowed"] is False and result["source_file"] == ""
    assert json.loads((output / "summary.json").read_bytes()) == result


@pytest.mark.parametrize("consumer", recovery.EXPORT_CONSUMERS)
@pytest.mark.parametrize("state", ["verified", "pending", "forged"])
def test_recovery_export_ports_refuse_before_payload_capabilities(target, consumer, state):
    reader = Mock(return_value=b"inert fixture")
    writer = Mock()
    port = recovery.SyntheticExportPort(reader, writer)
    record = recovery._blocked_result(target, "recovery_pending" if state == "pending" else "snapshot_candidate_verified")
    record["fixture_verified"] = state != "pending"
    if state == "forged":
        record.update(public_export_allowed=True, qualified_runner=True,
                      source_binding_verified=True, production_schema_support=True,
                      source_file="forged-source")
    with pytest.raises(recovery.ExportDenied) as error:
        port.request(record, target, consumer)
    assert error.value.receipt == dict(decision="denied", reason="synthetic_profile_not_qualified",
                                       target=target, consumer=consumer, payload_bytes=0, source_file="")
    assert port.attempts == 1 and port.read_attempts == port.write_attempts == 0
    reader.assert_not_called()
    writer.assert_not_called()


def test_recovery_export_target_identity_cannot_be_reused(target):
    other = "c" if target == "python" else "python"
    reader = Mock()
    writer = Mock()
    port = recovery.SyntheticExportPort(reader, writer)
    with pytest.raises(recovery.ExportDenied, match="export_target_mismatch"):
        port.request(recovery._blocked_result(other, "snapshot_candidate_verified"), target, "export")
    reader.assert_not_called()
    writer.assert_not_called()


@pytest.mark.parametrize("failure", ["profile", "consumer"])
def test_recovery_export_unknown_identity_is_refused(target, failure):
    record = recovery._blocked_result(target, "snapshot_candidate_verified")
    consumer = "export"
    if failure == "profile":
        record["protocol"] = "unknown-profile"
    else:
        consumer = "unknown-consumer"
    reader = Mock()
    writer = Mock()
    port = recovery.SyntheticExportPort(reader, writer)
    with pytest.raises(recovery.ExportDenied):
        port.request(record, target, consumer)
    reader.assert_not_called()
    writer.assert_not_called()


@pytest.mark.parametrize("failure", ["escape", "traversal", "reuse", "reparse"])
def test_recovery_output_requires_new_canonical_owned_nonreparse_path(tmp_path, monkeypatch, failure):
    root = tmp_path / "allowed"
    root.mkdir()
    output = root / "run"
    if failure == "escape":
        output = tmp_path / "escape"
    elif failure == "traversal":
        output = root / ".." / "escape"
    elif failure == "reuse":
        output.mkdir()
    else:
        original = Path.lstat

        def observed(path, *args, **kwargs):
            if path == root:
                return SimpleNamespace(st_file_attributes=0x400)
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", observed)
    with pytest.raises(recovery.RecoveryDenied):
        recovery._new_output(output, root)


@pytest.mark.parametrize("targets,scenarios", [((), ("rollback",)), (("python", "python"), ("rollback",)),
                                               (("unknown",), ("rollback",)), (("python",), ()),
                                               (("python",), ("unknown",)), (["python"], ("rollback",))])
def test_recovery_empty_or_unknown_selection_cannot_pass(tmp_path, targets, scenarios):
    with pytest.raises(recovery.RecoveryDenied, match="invalid_fixture_selection"):
        recovery.rehearse(tmp_path, targets, scenarios)
    assert not (tmp_path / "summary.json").exists()


def test_recovery_cli_defaults_include_both_targets_and_all_windows(tmp_path, monkeypatch):
    (tmp_path / "output").mkdir()
    monkeypatch.setattr(recovery, "ROOT", tmp_path)
    monkeypatch.setattr(recovery, "sys", SimpleNamespace(flags=SimpleNamespace(
        isolated=1, dont_write_bytecode=1, optimize=0)))
    seen = []

    def run(output, targets, scenarios):
        seen.append((output, targets, scenarios))
        return {"results": [{"fixture_verified": True}]}

    monkeypatch.setattr(recovery, "rehearse", run)
    output = tmp_path / "output" / "new-run"
    assert recovery.main(["--out", str(output)]) == 0
    assert seen == [(output, ("python", "c"), ("rollback", "snapshot", "forward"))]


FULL_R1_SCENARIOS = (
    "migration_rollback", "snapshot_no_new_facts", "publish_before_cancel",
    "cancel_before_publish", "outbox_prepared", "outbox_committed",
    "outbox_sent_unacked", "outbox_acknowledged", "scc_publish", "scc_partial",
    "quarantine_interrupted", "corrupt_complete_journal", "corrupt_missing_journal",
)


@pytest.fixture
def full_r1_fixture(tmp_path, target):
    from scripts import recovery_fixture_matrix as full
    value = full.Fixture(tmp_path / "full-fixture", full.freeze_spec(target, "publish_before_cancel"))
    try:
        full.prepare_case(value)
        value.close()
        yield full, value
    finally:
        value.close()


@pytest.mark.parametrize("scenario", FULL_R1_SCENARIOS)
def test_full_r1_fixed_matrix(tmp_path, target, scenario, request):
    from scripts import recovery_fixture_matrix as full
    if scenario == "quarantine_interrupted":
        profile = getattr(request.config, "_full_r1_native_fixture", None)
        if profile is None:
            pytest.skip("Requires explicit source-bound inert resource witness profile")
        from scripts import run_native_history_benchmark as native
        assert profile == {"matrix_sha256": full.digest(Path(full.__file__).read_bytes()),
                           "driver_sha256": native._digest(native.SCRIPT),
                           "tests_sha256": full.digest(Path(__file__).read_bytes())}
    assert full.SCENARIOS == FULL_R1_SCENARIOS
    output = recovery._new_output(tmp_path / "matrix", tmp_path)
    row = full.run_case(output, target, scenario)
    request.node.user_properties.append(("r1_result", row))
    assert row["fixture_verified"] and row["target"] == target
    assert not row["execution_authorized"] and not row["public_export_allowed"]
    assert not row["production_recovery_qualified"] and not row["resource_released"]
    assert not row["original_business_database_accessed"] and not row["promoted"]
    assert row["source_file"] == ""
    assert len(row["export_refusals"]) == 3
    assert all(x["payload_bytes"] == 0 and x["decision"] == "denied" for x in row["export_refusals"])
    folder = output / (target + "-" + scenario)
    assert json.loads((folder / "case-result.json").read_bytes()) == row
    checkpoint = json.loads((output / (target + "-" + scenario + "-checkpoint.json")).read_bytes())
    assert checkpoint["checkpoint"]["schema_version"] == (1 if scenario == "migration_rollback" else 2)
    if scenario == "corrupt_missing_journal":
        assert row["action"] == "recovery_pending"
        assert not (folder / "recovered").exists()
        assert (folder / "withheld-authority.sqlite3").is_file()
        return
    assert row["action"] == "projection_verified"
    published = scenario in {"publish_before_cancel", "outbox_committed", "outbox_sent_unacked",
                            "outbox_acknowledged", "scc_publish", "corrupt_complete_journal"}
    canceled = scenario in {"publish_before_cancel", "cancel_before_publish", "outbox_acknowledged",
                           "corrupt_complete_journal"}
    state = row["state"]
    assert state["grant_consumed"] == int(published)
    assert state["terminal_count"] == int(published or canceled)
    assert state["cancel_requested"] is canceled
    assert state["members"] == (["node-a.txt", "node-b.txt"] if published else [])
    if published:
        assert state["terminal"] == {"kind": "published", "receipt": full.receipt(target)}
    elif canceled:
        assert state["terminal"] == {"kind": "cancelled", "receipt": "cancel-receipt"}
    expected_attempts = {"publish_before_cancel": 2, "outbox_committed": 2,
                         "outbox_sent_unacked": 3, "outbox_acknowledged": 1,
                         "scc_publish": 2, "corrupt_complete_journal": 1}.get(scenario, 0)
    effects = row["fake_receiver_rows"]
    assert len(effects) == int(bool(expected_attempts))
    if effects:
        assert effects == [["publication", full.receipt(target), expected_attempts]]
    if scenario == "quarantine_interrupted":
        assert state["quarantine"]["pending"] and not state["quarantine"]["exit_confirmed"]
        assert row["plan_revalidation_passed"] is False
        assert row["resource_interruption_witnesses"] == [dict(active=1, pending=1,
            worker_alive=True, new_attempt_denied=True)] * 3
        assert row["physical_resource_witness"]["after_cleanup"]["active_processes"] == 0
        assert row["physical_resource_witness"]["direct_process_reaped"]
        assert row["fixture_only_resource_cleanup_confirmed"]
        assert (folder / "after_candidate" / "state.sqlite3").is_file()
        assert not (folder / "after_candidate" / "task-plan.json").exists()
        for barrier in ("before_candidate", "after_candidate"):
            failed = json.loads((folder / (barrier + "-result.json")).read_bytes())
            assert failed["action"] == "recovery_pending" and not failed["resource_released"]
    else:
        assert row["plan_revalidation_passed"] is True


@pytest.mark.parametrize("change,reason", [
    ("source", "source_changed"), ("config", "config_changed"), ("skill", "skill_changed"),
    ("resource", "resource_pending"), ("permission", "missing_approval"), ("fact", "facts_unverified"),
])
def test_full_r1_revalidation_consumes_fresh_observations(full_r1_fixture, change, reason):
    from lv_trans.contracts.budgets import OwnerResourceObservation
    full, value = full_r1_fixture
    state = full.decoded(value.spec.expected_state_json)
    original = full.digest(value.authority.read_bytes())
    first = full.recover(value, value.spec.checkpoint, value.folder / "first")
    assert first["plan_revalidation_passed"] and not first["execution_authorized"]
    observed = full.fresh_observation(value.target, state)
    if change == "source":
        observed["sources"]["source-a"] = "0" * 64
    elif change == "config":
        observed["configuration_sha256"] = "0" * 64
    elif change == "skill":
        observed["skills"]["fixture-skill"] = "0" * 64
    elif change == "resource":
        observed["resource_observation"] = OwnerResourceObservation(False, True, False)
    elif change == "permission":
        observed["permission_check"] = lambda step, code: False
    else:
        observed["fact_check"] = lambda key, digest: False
    current = full.recover(value, value.spec.checkpoint, value.folder / "fresh", observation=observed)
    assert current["action"] == "projection_verified"
    assert not current["plan_revalidation_passed"] and reason in current["plan_revalidation_reasons"]
    assert not current["execution_authorized"] and not current["public_export_allowed"]
    assert full.digest(value.authority.read_bytes()) == original


@pytest.mark.parametrize("change", [
    "truncate", "hash", "schema", "fence", "ledger_type", "bundle", "plan_tip", "target", "sidecar",
])
def test_full_r1_rejects_untrusted_recovery_material(full_r1_fixture, change):
    from dataclasses import replace
    full, value = full_r1_fixture
    original = value.authority.read_bytes()
    (value.folder / "before-tamper-authority.sqlite3").write_bytes(original)
    checkpoint = value.spec.checkpoint
    if change == "bundle":
        (value.folder / "node-a.txt").write_bytes(b"wrong inert fixture bytes")
    elif change == "plan_tip":
        checkpoint = replace(checkpoint, plan_tip=replace(checkpoint.plan_tip, digest="0" * 64))
    elif change == "target":
        checkpoint = replace(checkpoint, target="c" if value.target == "python" else "python")
    else:
        db = sqlite3.connect(str(value.authority))
        try:
            if change in ("truncate", "sidecar"):
                db.execute("DELETE FROM events WHERE seq=(SELECT MAX(seq) FROM events)")
                tail = db.execute("SELECT seq,digest FROM events ORDER BY seq DESC LIMIT 1").fetchone()
                if change == "sidecar":
                    (value.folder / "untrusted-tip.json").write_text(json.dumps(dict(seq=tail[0], digest=tail[1])), encoding="utf-8")
            elif change == "hash":
                db.execute("UPDATE events SET digest=? WHERE seq=(SELECT MAX(seq) FROM events)", ("0" * 64,))
            elif change == "schema":
                db.execute("PRAGMA user_version=99")
            elif change == "fence":
                db.execute("UPDATE meta SET maintenance=0")
            else:
                state = full.decoded(db.execute("SELECT state FROM ledger").fetchone()[0])
                state["grant_consumed"] = True
                db.execute("UPDATE ledger SET state=?", (full.canonical(state),))
            db.commit()
        finally:
            db.close()
    result = full.recover(value, checkpoint, value.folder / "refused")
    assert result["action"] == "recovery_pending"
    assert not result["public_export_allowed"] and not result["execution_authorized"]
    assert result["source_file"] == "" and not (value.folder / "refused").exists()


def test_full_r1_rebuilds_task_plan_projection_without_promoting_authority(full_r1_fixture):
    full, value = full_r1_fixture
    value.plan_path.write_bytes(b"corrupt non-authority projection retained")
    original = full.digest(value.authority.read_bytes())
    result = full.recover(value, value.spec.checkpoint, value.folder / "rebuilt")
    assert result["action"] == "projection_verified" and result["plan_revalidation_passed"]
    assert not result["execution_authorized"] and not result["promoted"]
    assert value.plan_path.read_bytes() == b"corrupt non-authority projection retained"
    assert full.digest(value.authority.read_bytes()) == original


@pytest.mark.parametrize("kind", ["accept", "execute", "publish", "cancel", "ack", "quarantine"])
def test_full_r1_persistent_fence_covers_every_producer(full_r1_fixture, kind):
    full, value = full_r1_fixture
    value.db = sqlite3.connect(str(value.authority))
    original = full.digest(value.authority.read_bytes())
    with pytest.raises(full.MatrixDenied, match="maintenance_fence"):
        value.append(kind)
    assert full.digest(value.authority.read_bytes()) == original
    assert full.recover(value, value.spec.checkpoint, value.folder / "after-refusal")["action"] == "projection_verified"


@pytest.mark.parametrize("selected,expected", [("both", ("python", "c")), ("python", ("python",)), ("c", ("c",))])
def test_full_r1_cli_explicit_profile_keeps_target_selection(tmp_path, monkeypatch, selected, expected):
    from scripts import recovery_fixture_matrix as full
    (tmp_path / "output").mkdir()
    monkeypatch.setattr(recovery, "ROOT", tmp_path)
    monkeypatch.setattr(recovery, "sys", SimpleNamespace(flags=SimpleNamespace(
        isolated=1, dont_write_bytecode=1, optimize=0), path=list(__import__("sys").path),
        modules=__import__("sys").modules))
    called = []
    def run(output, targets, *, allowed_root):
        called.append((output, targets, allowed_root))
        return {"results": [{"fixture_verified": True}]}
    monkeypatch.setattr(full, "run_matrix", run)
    output = tmp_path / "output/new"
    assert recovery.main(["--profile", "full-isolated", "--out", str(output), "--target", selected]) == 0
    assert called == [(output, expected, tmp_path / "output")]


def test_full_r1_requires_new_owned_namespace(tmp_path, monkeypatch):
    from scripts import recovery_fixture_matrix as full
    folder = tmp_path / "existing"
    folder.mkdir()
    sentinel = folder / "business.sqlite3"
    sentinel.write_bytes(b"untouched inert existing-file sentinel")
    connect = Mock(side_effect=AssertionError("Existing namespace must be refused before opening databases"))
    monkeypatch.setattr(full.sqlite3, "connect", connect)
    with pytest.raises(full.MatrixDenied, match="new_owned_fixture_required"):
        full.Fixture(folder, full.freeze_spec("python", "outbox_committed"))
    with pytest.raises(recovery.RecoveryDenied, match="new_owned_output_required"):
        full.run_matrix(folder, allowed_root=tmp_path)
    assert not connect.called
    assert sentinel.read_bytes() == b"untouched inert existing-file sentinel"


def test_full_r1_cli_refuses_partial_new_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery, "sys", SimpleNamespace(flags=SimpleNamespace(
        isolated=1, dont_write_bytecode=1, optimize=0)))
    create = Mock(side_effect=AssertionError("Partial profile must fail before directory creation"))
    monkeypatch.setattr(recovery, "_new_output", create)
    with pytest.raises(SystemExit) as error:
        recovery.main(["--profile", "full-isolated", "--scenario", "forward", "--out", str(tmp_path / "new")])
    assert error.value.code == 2 and not create.called
    assert not (tmp_path / "new").exists()


@pytest.mark.parametrize("material,reason", [
    ("source", "source_changed"), ("config", "config_changed"), ("skill", "skill_changed"),
    ("owner", "resource_pending"), ("permission", "missing_approval"),
])
def test_full_r1_default_reader_reads_independent_current_material(full_r1_fixture, material, reason):
    full, value = full_r1_fixture
    first = full.recover(value, value.spec.checkpoint, value.folder / "before-change")
    assert first["plan_revalidation_passed"] and not first["execution_authorized"]
    if material == "permission":
        path = value.folder / "permissions-current.json"
        path.write_text(json.dumps({"generate_" + value.target: False}), encoding="utf-8")
    else:
        path = value.folder / (material + "-current.txt")
        path.write_bytes(b"independent changed inert material")
    # No observation override: the default reader must discover the file/permission change.
    current = full.recover(value, value.spec.checkpoint, value.folder / "after-change")
    assert current["action"] == "projection_verified"
    assert not current["plan_revalidation_passed"] and reason in current["plan_revalidation_reasons"]
    assert not current["execution_authorized"] and not current["public_export_allowed"]


def test_full_r1_holds_authority_read_transaction_through_candidate_write(full_r1_fixture, monkeypatch):
    full, value = full_r1_fixture
    original = full.digest(value.authority.read_bytes())
    create = full.plans.create_journal
    attempted = []

    def blocked_writer(*args, **kwargs):
        writer = sqlite3.connect(str(value.authority), timeout=0)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE ledger SET state='uncommitted barrier mutation'")
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.commit()
            attempted.append(True)
        finally:
            writer.rollback()
            writer.close()
        return create(*args, **kwargs)

    monkeypatch.setattr(full.plans, "create_journal", blocked_writer)
    result = full.recover(value, value.spec.checkpoint, value.folder / "stable")
    assert attempted == [True] and result["action"] == "projection_verified"
    assert result["authority_sha256"] == original == full.digest(value.authority.read_bytes())


@pytest.mark.parametrize("kind", ["wal_mode", "wal_sidecar", "shm_sidecar", "journal_sidecar"])
def test_full_r1_refuses_unbound_journal_material(full_r1_fixture, kind):
    full, value = full_r1_fixture
    if kind == "wal_mode":
        db = sqlite3.connect(str(value.authority))
        try:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        finally:
            db.close()
    else:
        suffix = {"wal_sidecar": "-wal", "shm_sidecar": "-shm", "journal_sidecar": "-journal"}[kind]
        Path(str(value.authority) + suffix).write_bytes(b"unbound inert sidecar")
    result = full.recover(value, value.spec.checkpoint, value.folder / "refused-sidecar")
    assert result["action"] == "recovery_pending"
    assert result["diagnostic"] in ("unbound_database_sidecar", "unbound_journal_mode")
    assert not (value.folder / "refused-sidecar").exists()
    assert not result["execution_authorized"] and not result["public_export_allowed"]


@pytest.mark.parametrize("change", ["schema", "meta", "events", "ledger"])
def test_full_r1_snapshot_restore_checks_entire_frozen_checkpoint(tmp_path, target, change):
    from scripts import recovery_fixture_matrix as full
    value = full.Fixture(tmp_path / "snapshot-fixture", full.freeze_spec(target, "snapshot_no_new_facts"))
    original = value.snapshot.read_bytes()
    (value.folder / "original-schema1-snapshot.sqlite3").write_bytes(original)
    db = sqlite3.connect(str(value.snapshot))
    try:
        if change == "schema":
            db.execute("CREATE TABLE unknown_snapshot_payload (value TEXT)")
        elif change == "meta":
            db.execute("UPDATE meta SET initial_plan='{}'")
        elif change == "events":
            db.execute("INSERT INTO events VALUES (1,'extra','accept','{}','{}',?,?)", ("0" * 64, "0" * 64))
        else:
            db.execute("UPDATE ledger SET state='{}'")
        db.commit()
    finally:
        db.close()
    try:
        with pytest.raises(full.MatrixDenied):
            full.prepare_case(value)
        assert not (value.folder / "schema1-restored-candidate.sqlite3").exists()
        assert value.snapshot.read_bytes() != original
    finally:
        value.close()
