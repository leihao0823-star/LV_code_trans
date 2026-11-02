"""Runtime authority transactions, using only new isolated databases and fixtures."""
from dataclasses import replace
import hashlib
import json
import sqlite3
import threading

import pytest

from lv_trans.application.context import ExecutionContext
from lv_trans.delivery.authority import AuthorityError, EvidenceLimits, HostEvidenceStore
from lv_trans.delivery.bundle_store import BundleStore
from lv_trans.delivery.contracts import CheckStatus, DeliveryStatus, Target
from lv_trans.delivery.runtime_store import (
    RuntimeAuthorityError, RuntimeAuthorityStore, RuntimeCheckpoint, RuntimeLimits,
)
from test_delivery_bundle_store import LIMITS, DbProxy, pipeline_with_capture, sample
from test_delivery_contracts import make_policy, make_run, make_suite
from test_evidence_authority import CURRENT, GROUPS, PROFILES, fixture_writers, seal_fixture


pytestmark = pytest.mark.integration
RUNTIME_LIMITS = RuntimeLimits(1024, 1024 * 1024, 8 * 1024 * 1024, 32 * 1024 * 1024, 15)
EVIDENCE_LIMITS = EvidenceLimits(1024, 8 * 1024 * 1024)


@pytest.fixture
def runtime(tmp_path):
    candidate, payloads, dependencies = sample()
    bundles = BundleStore.create(tmp_path / 'bytes.db')
    frozen = bundles.freeze(candidate, payloads, dependencies, LIMITS)
    store = RuntimeAuthorityStore.create(tmp_path / 'runtime.db', RUNTIME_LIMITS)
    owner = HostEvidenceStore(bundles, LIMITS, EVIDENCE_LIMITS, runtime_store=store)
    policy = make_policy(scope=candidate.scope)
    suite = replace(make_suite(), source_snapshot_id=candidate.material.source_snapshot_id)
    authority = owner.authority(make_run(), policy, suite, PROFILES, execution_context=ExecutionContext())
    try:
        yield bundles, frozen, store, owner, authority
    finally:
        owner.close()
        store.close()
        bundles.close()


def prepared(runtime, *, qualified=True):
    bundles, frozen, store, owner, authority = runtime
    if qualified:
        seal_fixture(owner, authority, frozen, fixture_writers(owner, authority._policy))
    revision = store.begin_run(authority, frozen, fence='fixture-fence')
    reference = store.prepare_unit(authority, frozen, ('leaf', 'root'), expected_revision=revision)
    return reference


@pytest.mark.parametrize('target', [Target.PYTHON, Target.C])
def test_durable_observations_and_records_use_same_sequence(tmp_path, target):
    candidate, payloads, dependencies = sample(target)
    with BundleStore.create(tmp_path / 'bytes.db') as bundles:
        frozen = bundles.freeze(candidate, payloads, dependencies, LIMITS)
        with RuntimeAuthorityStore.create(tmp_path / 'runtime.db', RUNTIME_LIMITS) as store:
            owner = HostEvidenceStore(bundles, LIMITS, EVIDENCE_LIMITS, runtime_store=store)
            policy = make_policy(target, scope=candidate.scope)
            suite = replace(make_suite(), source_snapshot_id=candidate.material.source_snapshot_id)
            authority = owner.authority(make_run(), policy, suite, PROFILES, execution_context=ExecutionContext())
            reference = seal_fixture(owner, authority, frozen, fixture_writers(owner, policy))
            result = authority.assess_candidate(frozen, reference)
            state = store.diagnostic()['state']
            assert result.decision.status is DeliveryStatus.ALLOWED
            assert state['records'][reference]['host_attempt_id']
            assert state['observations'][-1]['record_ref'] == reference
            assert store.checkpoint().revision == len(owner.audit_events)
            assert not state['commits'] and not state['outbox']
            owner.close()


def test_without_qualifications_commit_is_blocked_and_diagnosis_persists(runtime):
    bundles, frozen, store, owner, authority = runtime
    unit = prepared(runtime, qualified=False)
    result = authority.assess_candidate(frozen)
    assert result.decision.status is DeliveryStatus.BLOCKED
    assert 'source_binding_unproven' in result.decision.reasons
    with pytest.raises(RuntimeAuthorityError, match='delivery_gate_blocked'):
        store.commit_unit(authority, unit, expected_revision=2, idempotency_key='once')
    state = store.diagnostic()['state']
    assert state['observations'][-1]['decision']['status'] == 'blocked'
    assert not state['commits'] and not state['outbox']
    assert state['runs']['run']['status'] == 'prepared'


def test_complete_unit_receipt_core_members_and_outbox_commit_together(runtime):
    bundles, frozen, store, owner, authority = runtime
    unit = prepared(runtime)
    committed = store.commit_unit(authority, unit, expected_revision=2, idempotency_key='once')
    state = store.diagnostic()['state']
    assert state['runs']['run']['terminal_count'] == 1
    assert state['runs']['run']['status'] == 'committed'
    assert committed['members'] == ['leaf', 'root']
    assert committed['core_hash'] == hashlib.sha256(owner._records[committed['record_ref']].core).hexdigest()
    assert committed['outbox']['payload']['files'] == [entry.to_dict() for entry in frozen.candidate.files]
    assert len(state['commits']) == len(store.pending_outbox()) == 1
    value, snapshot = store.read_publication(authority, 'once')
    assert value == committed and snapshot.frozen == frozen


@pytest.mark.parametrize('wrong', [('root',), ('leaf',), ('leaf', 'root', 'extra')])
def test_partial_or_extra_declared_members_cannot_prepare(runtime, wrong):
    bundles, frozen, store, owner, authority = runtime
    store.begin_run(authority, frozen, fence='fixture-fence')
    with pytest.raises(RuntimeAuthorityError, match='incomplete_declared_unit'):
        store.prepare_unit(authority, frozen, wrong, expected_revision=1)
    state = store.diagnostic()['state']
    assert not state['units'] and state['runs']['run']['revision'] == 1


@pytest.mark.parametrize('cancel_first', [True, False])
def test_durable_cancel_publication_order_preserves_one_terminal(runtime, cancel_first):
    bundles, frozen, store, owner, authority = runtime
    unit = prepared(runtime)
    if cancel_first:
        store.cancel_run(authority)
        with pytest.raises(RuntimeAuthorityError, match='run_revision_identity'):
            store.commit_unit(authority, unit, expected_revision=2, idempotency_key='once')
    else:
        store.commit_unit(authority, unit, expected_revision=2, idempotency_key='once')
        store.cancel_run(authority)
    before = store.checkpoint()
    store.cancel_run(authority)
    assert store.checkpoint() == before
    state = store.diagnostic()['state']
    assert len(state['commits']) == (0 if cancel_first else 1)
    assert state['runs']['run']['terminal_count'] == (0 if cancel_first else 1)
    assert state['runs']['run']['cancel_requested']


def test_idempotency_binds_complete_request_and_ack_is_explicit(runtime):
    bundles, frozen, store, owner, authority = runtime
    unit = prepared(runtime)
    result = store.commit_unit(authority, unit, expected_revision=2, idempotency_key='once')
    before = store.checkpoint()
    assert store.commit_unit(authority, unit, expected_revision=2, idempotency_key='once') == result
    assert store.checkpoint() == before
    with pytest.raises(RuntimeAuthorityError, match='idempotency_payload_changed'):
        store.commit_unit(authority, unit, expected_revision=3, idempotency_key='once')
    item = store.pending_outbox()[0]
    assert store.pending_outbox()[0] == item
    with pytest.raises(RuntimeAuthorityError, match='outbox_ack_mismatch'):
        store.acknowledge(owner, item['id'], 'b' * 64)
    assert store.acknowledge(owner, item['id'], item['payload_hash'])
    assert not store.acknowledge(owner, item['id'], item['payload_hash'])
    assert not store.pending_outbox()
    assert store.commit_unit(authority, unit, expected_revision=2, idempotency_key='once') == result
    assert store.read_committed_audit('once', bundles, LIMITS)[0] == result


@pytest.mark.parametrize('change', [dict(attempt_id='other'), dict(generation=2), dict(cancel_epoch=1)])
def test_same_run_id_different_ticket_cannot_commit(runtime, change):
    bundles, frozen, store, owner, authority = runtime
    unit = prepared(runtime)
    other = owner.authority(make_run(**change), authority._policy, authority._suite, PROFILES,
                            execution_context=ExecutionContext())
    with pytest.raises(RuntimeAuthorityError, match='run_revision_identity'):
        store.commit_unit(other, unit, expected_revision=2, idempotency_key='wrong')
    assert not store.pending_outbox()


@pytest.mark.parametrize('revoke', ['provider', 'record', 'authorization'])
def test_current_qualification_and_authorization_rechecked_at_commit(runtime, revoke):
    bundles, frozen, store, owner, authority = runtime
    writers = fixture_writers(owner, authority._policy)
    reference = seal_fixture(owner, authority, frozen, writers)
    revision = store.begin_run(authority, frozen, fence='fixture-fence')
    unit = store.prepare_unit(authority, frozen, ('root', 'leaf'), expected_revision=revision)
    if revoke == 'provider':
        owner.revoke_provider('fixture-only-source', 'fixture withdrawal')
    elif revoke == 'record':
        owner.revoke_record(reference, 'fixture withdrawal')
    else:
        writers['context'].observe_current(authority, frozen, 'authorization', CheckStatus.FAILED)
    with pytest.raises(RuntimeAuthorityError, match='delivery_gate_blocked'):
        store.commit_unit(authority, unit, expected_revision=2, idempotency_key='once')
    assert not store.pending_outbox()


def test_sql_failure_rolls_back_whole_commit_with_original_exception(runtime):
    bundles, frozen, store, owner, authority = runtime
    unit = prepared(runtime)
    before = store.checkpoint()
    actual = store._db
    failure = RuntimeError('fixed state-write failure')
    def fail(sql, parameters):
        if sql.startswith('UPDATE authority_state'):
            raise failure
    class Proxy(DbProxy):
        @property
        def in_transaction(self):
            return self.db.in_transaction
    store._db = Proxy(actual, fail)
    try:
        with pytest.raises(RuntimeError) as caught:
            store.commit_unit(authority, unit, expected_revision=2, idempotency_key='once')
        assert caught.value is failure
    finally:
        store._db = actual
    assert store.checkpoint() == before
    assert not store.pending_outbox()
    assert store.commit_unit(authority, unit, expected_revision=2, idempotency_key='once')


def test_lost_commit_reply_fences_then_owned_reopen_reads_actual_commit(runtime):
    bundles, frozen, store, owner, authority = runtime
    unit = prepared(runtime)
    actual = store._db
    failure = RuntimeError('fixed lost commit reply')
    class Proxy:
        wrote = False
        @property
        def in_transaction(self):
            return actual.in_transaction
        def execute(self, sql, parameters=()):
            result = actual.execute(sql, parameters)
            if sql.startswith('UPDATE authority_meta'):
                self.wrote = True
            if sql == 'COMMIT' and self.wrote:
                raise failure
            return result
    store._db = Proxy()
    try:
        with pytest.raises(RuntimeError) as caught:
            store.commit_unit(authority, unit, expected_revision=2, idempotency_key='once')
        assert caught.value is failure and owner._fenced
    finally:
        store._db = actual
    binding = store.host_binding
    store.close()
    with RuntimeAuthorityStore.open_owned(binding, RUNTIME_LIMITS) as reopened:
        value, snapshot = reopened.read_committed_audit('once', bundles, LIMITS)
        assert value['unit_ref'] == unit and snapshot.frozen == frozen
        assert len(reopened.pending_outbox()) == 1
        assert reopened.diagnostic()['state']['runs']['run']['terminal_count'] == 1


def test_reopen_retains_audit_but_not_writers_current_facts_or_context(runtime):
    bundles, frozen, store, owner, authority = runtime
    unit = prepared(runtime)
    original_record = next(iter(owner._records))
    binding = store.host_binding
    owner.close()
    store.close()
    with RuntimeAuthorityStore.open_owned(binding, RUNTIME_LIMITS) as reopened:
        current = HostEvidenceStore(bundles, LIMITS, EVIDENCE_LIMITS, runtime_store=reopened)
        assert original_record in current._records
        assert not current._writers and not current._active_providers
        assert reopened.diagnostic()['state']['runs']['run']['status'] == 'interrupted'
        with pytest.raises(AuthorityError, match='run_context_already_bound'):
            current.authority(authority._run, authority._policy, authority._suite, PROFILES,
                              execution_context=authority._context)
        new = current.authority(make_run(run_id='new'), authority._policy, authority._suite,
                                PROFILES, execution_context=ExecutionContext())
        assert new.assess_candidate(frozen).decision.status is DeliveryStatus.BLOCKED
        writers = fixture_writers(current, new._policy)
        writers['context'].set_current_run(new._run)
        for name, domains in GROUPS.items():
            for check in set(domains) & CURRENT:
                writers[name].observe_current(new, frozen, check, CheckStatus.PASSED)
        result = new.assess_candidate(frozen, original_record)
        assert result.decision.status is DeliveryStatus.ALLOWED
        assert current._records[original_record].run == authority._run
        current.close()


def test_shared_creator_binding_prevents_two_active_owner_attach(runtime):
    bundles, frozen, store, owner, authority = runtime
    other = RuntimeAuthorityStore.open_owned(store.host_binding, RUNTIME_LIMITS)
    before = store.checkpoint()
    try:
        with pytest.raises(RuntimeAuthorityError, match='active_host_owner'):
            HostEvidenceStore(bundles, LIMITS, EVIDENCE_LIMITS, runtime_store=other)
        assert store.checkpoint() == before
    finally:
        other.close()
    assert not owner._fenced
    assert authority.assess_candidate(frozen).decision.status is DeliveryStatus.BLOCKED


@pytest.mark.parametrize('damage', ['projection', 'gap', 'schema'])
def test_corrupt_authority_returns_pending_never_repairs_or_grants(runtime, damage):
    bundles, frozen, store, owner, authority = runtime
    with sqlite3.connect(str(store.host_binding.path)) as db:
        if damage == 'projection':
            db.execute("UPDATE authority_state SET state=x'7b7d'")
        elif damage == 'gap':
            db.execute('DELETE FROM authority_events WHERE revision=1')
        else:
            db.execute('CREATE TABLE unrecognized(x)')
    raw = store.host_binding.path.read_bytes()
    result = store.diagnostic()
    assert result['action'] == 'recovery_pending'
    assert not result['execution_authorized'] and not result['public_export_allowed']
    assert store.host_binding.path.read_bytes() == raw


def test_external_checkpoint_and_new_projection_are_diagnostic_only(runtime, tmp_path):
    bundles, frozen, store, owner, authority = runtime
    tip = store.checkpoint()
    path = tmp_path / 'projection.json'
    digest = store.create_projection(path, tip)
    value = json.loads(path.read_bytes())
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    assert not value['execution_authorized'] and not value['public_export_allowed']
    assert store.checkpoint() == tip
    with pytest.raises(FileExistsError):
        store.create_projection(path, tip)
    wrong = RuntimeCheckpoint(tip.store_id, tip.revision, 'b' * 64)
    assert store.diagnostic(wrong)['action'] == 'recovery_pending'


def test_pending_real_lease_is_quarantined_across_owner_epoch_and_needs_same_probe(runtime):
    bundles, frozen, store, owner, authority = runtime
    done = threading.Event()
    context = authority._context
    lease = context.owner_resources.acquire(object(), lambda: done.is_set(), context.scope)
    reference = store.hold_resource(authority, lease)
    assert store.hold_resource(authority, lease) == reference
    store.cancel_run(authority)
    binding = store.host_binding
    owner.close()
    store.close()
    with RuntimeAuthorityStore.open_owned(binding, RUNTIME_LIMITS) as reopened:
        current = HostEvidenceStore(bundles, LIMITS, EVIDENCE_LIMITS, runtime_store=reopened)
        hold = reopened.diagnostic()['state']['resource_holds'][reference]
        assert hold['pending'] and hold['quarantined']
        new = current.authority(make_run(run_id='new'), authority._policy, authority._suite,
                                PROFILES, execution_context=ExecutionContext())
        new_lease = new._context.owner_resources.acquire(object(), lambda: True, new._context.scope)
        with pytest.raises(RuntimeAuthorityError, match='resource_capacity_quarantined'):
            reopened.hold_resource(new, new_lease)
        new_lease.request_close()
        new._context.owner_resources.reap()
        lease.request_close()
        with pytest.raises(RuntimeAuthorityError, match='resource_still_pending'):
            reopened.observe_resource_exit(current, reference)
        done.set()
        assert reopened.observe_resource_exit(current, reference)
        assert not reopened.observe_resource_exit(current, reference)
        assert not reopened.diagnostic()['state']['resource_holds'][reference]['pending']
        context.owner_resources.reap()
        current.close()


def test_real_single_capture_persists_actual_blocked_diagnosis(tmp_path):
    from lv_trans.composition.conversion import compose_conversion
    vi, bundles, old_app, pipeline = pipeline_with_capture(tmp_path, (Target.PYTHON,))
    with RuntimeAuthorityStore.create(tmp_path / 'runtime.db', RUNTIME_LIMITS) as store:
        owner = HostEvidenceStore(bundles, LIMITS, EVIDENCE_LIMITS, runtime_store=store)
        authority = owner.authority(make_run(), make_policy(),
                                    replace(make_suite(), source_snapshot_id=old_app.bundle_plans[0].material.source_snapshot_id),
                                    PROFILES, execution_context=old_app.context)
        app = compose_conversion(ai_runtime=old_app.model_runtime, context=old_app.context, bundle_store=bundles,
                                 bundle_plans=old_app.bundle_plans, bundle_limits=LIMITS,
                                 bundle_authorities=(authority,))
        pipeline.bind_conversion_application(app)
        result = pipeline.run(vi, pseudo='x = 1', subvi_info='', export_ir=False)
        assert result
        state = store.diagnostic()['state']
        assert state['observations'] and not state['commits'] and not state['outbox']
        assert state['observations'][-1]['decision']['status'] == 'blocked'
        owner.close()
    bundles.close()


@pytest.mark.parametrize('revoke', ['record', 'provider', 'cancel'])
def test_committed_audit_does_not_bypass_current_consumer_gate(runtime, revoke):
    bundles, frozen, store, owner, authority = runtime
    unit = prepared(runtime)
    value = store.commit_unit(authority, unit, expected_revision=2, idempotency_key='once')
    if revoke == 'record':
        owner.revoke_record(value['record_ref'], 'fixture withdrawal')
    elif revoke == 'provider':
        owner.revoke_provider('fixture-only-source', 'fixture withdrawal')
    else:
        store.cancel_run(authority)
    with pytest.raises(RuntimeAuthorityError, match='publication_current_gate_blocked'):
        store.read_publication(authority, 'once')
    historical, snapshot = store.read_committed_audit('once', bundles, LIMITS)
    assert historical == value and snapshot.frozen == frozen


def test_concurrent_owned_handles_publish_only_one_new_owner(runtime):
    bundles, frozen, store, owner, authority = runtime
    binding = store.host_binding
    owner.close()
    handles = [RuntimeAuthorityStore.open_owned(binding, RUNTIME_LIMITS) for _ in range(2)]
    barrier = threading.Barrier(3)
    results = []
    def attach(handle):
        barrier.wait()
        try:
            results.append(HostEvidenceStore(bundles, LIMITS, EVIDENCE_LIMITS, runtime_store=handle))
        except RuntimeAuthorityError as error:
            results.append(error)
    workers = [threading.Thread(target=attach, args=(handle,)) for handle in handles]
    for worker in workers:
        worker.start()
    barrier.wait()
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive()
    assert sum(type(x) is HostEvidenceStore for x in results) == 1
    assert [x.code for x in results if type(x) is RuntimeAuthorityError] == ['active_host_owner']
    for value in results:
        if type(value) is HostEvidenceStore:
            value.close()
    for handle in handles:
        handle.close()


def test_concurrent_same_lease_is_one_durable_hold(runtime):
    bundles, frozen, store, owner, authority = runtime
    context = authority._context
    lease = context.owner_resources.acquire(object(), lambda: True, context.scope)
    barrier = threading.Barrier(3)
    results, errors = [], []
    def hold():
        barrier.wait()
        try:
            results.append(store.hold_resource(authority, lease))
        except BaseException as error:
            errors.append(error)
    workers = [threading.Thread(target=hold) for _ in range(2)]
    for worker in workers:
        worker.start()
    barrier.wait()
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive()
    assert not errors and len(results) == 2 and results[0] == results[1]
    assert len(store.diagnostic()['state']['resource_holds']) == 1
    lease.request_close()
    store.observe_resource_exit(owner, results[0])
    context.owner_resources.reap()


def test_self_consistent_external_chain_is_not_host_authorship(runtime):
    from lv_trans.delivery.runtime_store import _hash, _json, _reduce, _empty_state
    bundles, frozen, store, owner, authority = runtime
    # An external writer can recompute ordinary hashes. The root-held endpoint
    # still rejects a fabricated continuation without a host prepared command.
    db = sqlite3.connect(str(store.host_binding.path))
    try:
        meta = db.execute('SELECT revision,tip FROM authority_meta').fetchone()
        revision, previous = meta
        event = dict(revision=revision + 1, kind='cancel', value=authority._run.to_dict())
        key = 'forged-but-hash-consistent'
        digest = _hash([event['revision'], key, event, previous])
        state = store.diagnostic()['state']
        state = _reduce(state, event)
        db.execute('INSERT INTO authority_events VALUES (?,?,?,?,?)',
                   (event['revision'], key, _json(event), previous, digest))
        db.execute('UPDATE authority_state SET state=?', (_json(state),))
        db.execute('UPDATE authority_meta SET revision=?,tip=?', (event['revision'], digest))
        db.commit()
    finally:
        db.close()
    result = store.diagnostic()
    assert result['action'] == 'recovery_pending'
    assert result['reason'] == 'host_endpoint_unrecognized'


@pytest.mark.parametrize('field, value', [('max_events', 2), ('max_event_bytes', 100)])
def test_explicit_event_limits_fence_without_evicting_committed_facts(tmp_path, field, value):
    candidate, payloads, dependencies = sample()
    with BundleStore.create(tmp_path / 'bytes.db') as bundles:
        frozen = bundles.freeze(candidate, payloads, dependencies, LIMITS)
        limits = replace(RUNTIME_LIMITS, **{field: value})
        with RuntimeAuthorityStore.create(tmp_path / 'runtime.db', limits) as store:
            owner = HostEvidenceStore(bundles, LIMITS, EVIDENCE_LIMITS, runtime_store=store)
            if field == 'max_events':
                owner.authority(make_run(), make_policy(scope=candidate.scope), make_suite(), PROFILES)
                before = owner.audit_events
                with pytest.raises(RuntimeAuthorityError):
                    fixture_writers(owner, make_policy())
            else:
                before = owner.audit_events
                with pytest.raises(RuntimeAuthorityError):
                    owner.authority(make_run(), make_policy(scope=candidate.scope), make_suite(), PROFILES)
            assert owner._fenced and owner.audit_events == before
            assert store.checkpoint().revision == len(before)
            assert not store.pending_outbox()
            owner.close()


def test_runtime_close_failure_preserves_original_and_attempts_both_owned_handles(runtime):
    bundles, frozen, store, owner, authority = runtime
    actual_db, actual_anchor = store._db, store._anchor
    failure = RuntimeError('fixed close failure')
    closed = []
    class Broken:
        def close(self):
            closed.append('db')
            actual_db.close()
            raise failure
    class Anchor:
        def close(self):
            closed.append('anchor')
            actual_anchor.close()
    store._db, store._anchor = Broken(), Anchor()
    try:
        with pytest.raises(RuntimeError) as caught:
            store.close()
        assert caught.value is failure and closed == ['db', 'anchor'] and owner._fenced
        with pytest.raises(RuntimeAuthorityError, match='runtime_close_failed'):
            store.close()
    finally:
        # Actual resources were both closed; fixture teardown must not retry.
        store._closed = True


def test_command_capacity_failure_also_fences_without_partial_state(runtime):
    bundles, frozen, store, owner, authority = runtime
    before = store.checkpoint()
    history = owner.audit_events
    store._limits = replace(RUNTIME_LIMITS, max_events=before.revision)
    with pytest.raises(RuntimeAuthorityError, match='authority_event_gap_or_limit'):
        store.begin_run(authority, frozen, fence='fixture-fence')
    assert owner._fenced and owner.audit_events == history
    assert store.checkpoint() == before
    assert not store.diagnostic()['state']['runs']
