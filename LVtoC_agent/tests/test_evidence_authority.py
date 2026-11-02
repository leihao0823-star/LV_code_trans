"""Host custody/withdrawal fixtures, never production source/runner qualification."""
from dataclasses import fields, replace
import hashlib
import json
import threading

import pytest

from lv_trans.delivery.authority import (
    AuthorityError, EvidenceAuthority, EvidenceLimits, ExecutionObservation,
    HostEvidenceStore, _Writer,
)
from lv_trans.delivery.bundle_store import BundleStorageError, BundleStore
from lv_trans.delivery.contracts import CheckStatus, DeliveryStatus, Target
from lv_trans.delivery.gate import GateChecks
from test_delivery_bundle_store import LIMITS, pipeline_with_capture, sample
from test_delivery_contracts import make_evidence, make_policy, make_run, make_suite


pytestmark = pytest.mark.integration
H = 'a' * 64
PROFILES = (('source-binding', 'fixture-v1', H), ('runner', 'fixture-v1', H))
CURRENT = {'source_current', 'dependencies_current', 'policy_current', 'authorization', 'run_current'}
GROUPS = {
    'source': ('source_current', 'dependencies_current', 'source_binding'),
    'semantic': ('operation_ledger', 'supported_semantics', 'standards', 'interface_abi'),
    'suite': ('test_spec',),
    'runner': ('target_build', 'entrypoints', 'assertions', 'execution'),
    'context': ('policy_current', 'authorization', 'run_current'),
}


def session(tmp_path, target=Target.PYTHON, **policy_changes):
    candidate, payloads, dependencies = sample(target)
    bundles = BundleStore.create(tmp_path / 'bytes.db')
    frozen = bundles.freeze(candidate, payloads, dependencies, LIMITS)
    policy = make_policy(target, scope=candidate.scope, **policy_changes)
    suite = replace(make_suite(), source_snapshot_id=candidate.material.source_snapshot_id)
    owner = HostEvidenceStore(bundles, LIMITS, EvidenceLimits(512, 4 * 1024 * 1024))
    authority = owner.authority(make_run(), policy, suite, PROFILES)
    return bundles, frozen, owner, authority


def fixture_writers(owner, policy, omit=None):
    # Only this isolated root registers these synthetic providers. No production
    # adapter, VM, qualification file or live source is involved or established.
    return {name: owner.register_provider('fixture-only-' + name, 'fixture-v1', H,
                                         'fixture-only-qualification-' + name, H,
                                         domains, (policy.support_profile,), targets=(policy.target,),
                                         environments=(policy.environment_hash,) if name == 'runner' else ())
            for name, domains in GROUPS.items() if name != omit}


def execution(**changes):
    value = dict(started_at='2026-10-25T00:00:00+00:00',
                 ended_at='2026-10-25T00:00:01+00:00', duration_seconds=1.0,
                 completed_case_ids=('normal',), invoked_entrypoints=('module.convert',),
                 assertion_count=1, comparison=CheckStatus.PASSED,
                 cleanup=CheckStatus.PASSED, build=CheckStatus.PASSED,
                 exit_code=0, timed_out=False, canceled=False)
    value.update(changes)
    return ExecutionObservation(**value)


def seal_fixture(owner, authority, frozen, writers, **execution_changes):
    token = owner.begin(authority, frozen)
    for name, domains in GROUPS.items():
        if name not in writers:
            continue
        for check in domains:
            if check != 'execution':
                writers[name].observe(token, check, CheckStatus.PASSED)
    if 'runner' in writers:
        writers['runner'].execution(token, execution(**execution_changes))
    reference = owner.finish(token)
    if 'context' in writers:
        writers['context'].set_current_run(authority._run)
    for name, domains in GROUPS.items():
        if name not in writers:
            continue
        for check in set(domains) & CURRENT:
            writers[name].observe_current(authority, frozen, check, CheckStatus.PASSED)
    return reference


@pytest.mark.parametrize('target', [Target.PYTHON, Target.C])
def test_isolated_host_custody_rechecks_actual_bytes_without_publishing(tmp_path, target):
    bundles, frozen, owner, authority = session(tmp_path, target)
    try:
        writers = fixture_writers(owner, authority._policy)
        reference = seal_fixture(owner, authority, frozen, writers)
        result = authority.assess_candidate(frozen, reference)
        assert result.snapshot == bundles.read(frozen, LIMITS)
        assert result.decision.status is DeliveryStatus.ALLOWED
        assert result.record_reference == reference
        assert not hasattr(result, 'published_bundle')
        record = owner._records[reference]
        assert record.evidence.evidence_core_hash == hashlib.sha256(record.core).hexdigest()
        core = json.loads(record.core)
        assert core['inputs']['bundle'] == frozen.to_dict()
        assert core['inputs']['dependency_digest'] == result.snapshot.dependency_digest
        assert not {'receipt_id', 'evidence_core_hash', 'published_at', 'report'} & set(core)
        assert len(owner.audit_events) == result.authority_revision
        assert owner.audit_events == tuple(owner.audit_events)
    finally:
        owner.close()
        bundles.close()


def test_no_host_qualifications_never_derive_passes_from_hashes_or_guest_dto(tmp_path):
    bundles, frozen, owner, authority = session(tmp_path)
    try:
        result = authority.assess_candidate(frozen)
        assert result.decision.status is DeliveryStatus.BLOCKED
        assert {'source_binding_unproven', 'evidence_untrusted', 'evidence_missing',
                'test_spec_unqualified', 'run_not_current'} <= set(result.decision.reasons)
        for guest in (True, {'allowed': True}, frozen.to_dict(), make_evidence()):
            with pytest.raises(AuthorityError):
                authority.assess_candidate(guest)
            with pytest.raises(AuthorityError):
                authority.assess_candidate(frozen, guest)
        with pytest.raises(TypeError):
            authority.assess_candidate(frozen, checks=GateChecks())
        assert authority.assess_candidate(frozen, 'invented-host-id').decision.status is DeliveryStatus.BLOCKED
        assert not any(hasattr(authority, x) for x in ('register_provider', 'observe', 'finish', 'issue'))
    finally:
        bundles.close()


def test_writer_domain_identity_and_status_are_enforced(tmp_path):
    bundles, frozen, owner, authority = session(tmp_path)
    try:
        writers = fixture_writers(owner, authority._policy)
        token = owner.begin(authority, frozen)
        with pytest.raises(AuthorityError, match='provider_domain'):
            writers['semantic'].observe(token, 'source_binding', CheckStatus.PASSED)
        with pytest.raises(AuthorityError, match='provider_domain'):
            writers['suite'].execution(token, execution())
        with pytest.raises(AuthorityError, match='unknown_host_writer'):
            _Writer(owner, 'fixture-only-source').observe(token, 'source_binding', CheckStatus.PASSED)
        for value in (True, 'passed', 1):
            with pytest.raises(AuthorityError):
                writers['source'].observe(token, 'source_binding', value)
        writers['source'].observe(token, 'source_binding', CheckStatus.PASSED)
        before = owner.audit_events
        writers['source'].observe(token, 'source_binding', CheckStatus.PASSED)
        assert owner.audit_events == before
        with pytest.raises(AuthorityError, match='already_recorded'):
            writers['source'].observe(token, 'source_binding', CheckStatus.FAILED)
        reference = owner.finish(token)
        with pytest.raises(AuthorityError, match='unknown_host_attempt'):
            owner.finish(token)
        assert authority.assess_candidate(frozen, reference).decision.status is DeliveryStatus.BLOCKED
    finally:
        bundles.close()


@pytest.mark.parametrize('missing', ['source', 'runner', 'suite', 'context'])
def test_missing_qualified_host_domain_cannot_be_replaced_by_other_writers(tmp_path, missing):
    bundles, frozen, owner, authority = session(tmp_path)
    try:
        writers = fixture_writers(owner, authority._policy, omit=missing)
        reference = seal_fixture(owner, authority, frozen, writers)
        result = authority.assess_candidate(frozen, reference)
        assert result.decision.status is DeliveryStatus.BLOCKED
        reasons = {'source': 'source_binding_unproven', 'runner': 'target_build_not_passed',
                   'suite': 'test_spec_unqualified', 'context': 'run_not_current'}
        assert reasons[missing] in result.decision.reasons
        assert not {reason for name, reason in reasons.items() if name != missing} & set(result.decision.reasons)
    finally:
        bundles.close()


@pytest.mark.parametrize('kind', ['provider', 'record', 'source_current', 'generation', 'cancel'])
def test_revocation_current_failure_generation_and_cancel_preserve_old_facts(tmp_path, kind):
    bundles, frozen, owner, authority = session(tmp_path)
    try:
        writers = fixture_writers(owner, authority._policy)
        reference = seal_fixture(owner, authority, frozen, writers)
        before = owner.audit_events
        record = owner._records[reference]
        if kind == 'provider':
            owner.revoke_provider('fixture-only-source', 'fixture protocol revoked')
        elif kind == 'record':
            owner.revoke_record(reference, 'fixture record withdrawn')
        elif kind == 'source_current':
            writers['source'].observe_current(authority, frozen, 'source_current', CheckStatus.FAILED)
        elif kind == 'generation':
            writers['context'].set_current_run(replace(authority._run, generation=2))
        else:
            owner.cancel_run(authority._run)
        result = authority.assess_candidate(frozen, reference)
        assert result.decision.status is (DeliveryStatus.CANCELED if kind == 'cancel' else DeliveryStatus.BLOCKED)
        assert owner._records[reference] is record
        assert owner.audit_events[:len(before)] == before
        assert len(owner.audit_events) > len(before)
    finally:
        bundles.close()


def test_revocation_while_actual_bundle_reading_cannot_return_stale_allowed(tmp_path, monkeypatch):
    bundles, frozen, owner, authority = session(tmp_path)
    writers = fixture_writers(owner, authority._policy)
    reference = seal_fixture(owner, authority, frozen, writers)
    read = bundles.read
    entered, release = threading.Event(), threading.Event()
    results, errors = [], []

    def held(*args, **kwargs):
        value = read(*args, **kwargs)
        entered.set()
        assert release.wait(5)
        return value

    def assess():
        try:
            results.append(authority.assess_candidate(frozen, reference))
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(bundles, 'read', held)
    thread = threading.Thread(target=assess)
    try:
        thread.start()
        assert entered.wait(5)
        owner.revoke_record(reference, 'fixture concurrent revocation')
        release.set()
        thread.join(5)
        assert not thread.is_alive() and not errors
        assert results[0].decision.status is DeliveryStatus.BLOCKED
        assert 'authority_state_changed' in results[0].decision.reasons
    finally:
        release.set()
        thread.join(5)
        bundles.close()


@pytest.mark.parametrize('field', ['suite', 'profile', 'dependency', 'policy', 'provider'])
def test_validation_inputs_change_with_actual_profile_qualification_and_policy(tmp_path, field):
    bundles, frozen, owner, authority = session(tmp_path)
    try:
        fixture_writers(owner, authority._policy)
        before = authority.assess_candidate(frozen).decision.request.validation_key
        suite, profiles, policy, dependencies = authority._suite, PROFILES, authority._policy, ()
        if field == 'suite':
            suite = replace(suite, comparator_hash='b' * 64)
        elif field == 'profile':
            profiles = (('runner', 'fixture-v2', 'b' * 64),)
        elif field == 'dependency':
            dependencies = (('external-component', 'b' * 64),)
        elif field == 'policy':
            policy = replace(policy, policy_version='fixture-v2')
        else:
            owner.revoke_provider('fixture-only-runner', 'fixture version changed')
            owner.register_provider('fixture-only-runner-v2', 'v2', 'b' * 64, 'fixture-only-qualification-v2',
                                    'b' * 64, GROUPS['runner'], (policy.support_profile,),
                                    targets=(policy.target,), environments=(policy.environment_hash,))
        other = owner.authority(authority._run, policy, suite, profiles, dependencies)
        assert other.assess_candidate(frozen).decision.request.validation_key != before
    finally:
        bundles.close()


@pytest.mark.parametrize('fresh', [False, True])
def test_key_reuse_keeps_original_run_time_and_fresh_profile_blocks(tmp_path, fresh):
    bundles, frozen, owner, authority = session(tmp_path, require_fresh_execution=fresh)
    try:
        writers = fixture_writers(owner, authority._policy)
        reference = seal_fixture(owner, authority, frozen, writers)
        old = authority.assess_candidate(frozen, reference)
        other = owner.authority(make_run(run_id='next-run'), authority._policy, authority._suite, PROFILES)
        writers['context'].set_current_run(other._run)
        for name, domains in GROUPS.items():
            for check in set(domains) & CURRENT:
                writers[name].observe_current(other, frozen, check, CheckStatus.PASSED)
        reused = other.assess_candidate(frozen, reference)
        assert reused.decision.request.validation_key == old.decision.request.validation_key
        assert reused.decision.status is (DeliveryStatus.BLOCKED if fresh else DeliveryStatus.ALLOWED)
        if fresh:
            assert 'fresh_execution_required' in reused.decision.reasons
        else:
            assert reused.decision.evidence_reused
        assert owner._records[reference].evidence.original_run == authority._run
        assert owner._records[reference].evidence.started_at == execution().started_at
    finally:
        bundles.close()


@pytest.mark.parametrize('changes', [dict(assertion_count=0), dict(cleanup=CheckStatus.NOT_RUN),
                                   dict(completed_case_ids=()), dict(timed_out=True), dict(exit_code=2)])
def test_actual_execution_records_are_not_replaced_by_passed_check_names(tmp_path, changes):
    bundles, frozen, owner, authority = session(tmp_path)
    try:
        writers = fixture_writers(owner, authority._policy)
        reference = seal_fixture(owner, authority, frozen, writers, **changes)
        assert authority.assess_candidate(frozen, reference).decision.status is DeliveryStatus.BLOCKED
    finally:
        bundles.close()


@pytest.mark.parametrize('part', ['evidence', 'core', 'binding'])
def test_corrupt_host_record_is_not_trusted_only_because_its_id_is_known(tmp_path, part):
    bundles, frozen, owner, authority = session(tmp_path)
    try:
        writers = fixture_writers(owner, authority._policy)
        reference = seal_fixture(owner, authority, frozen, writers)
        record = owner._records[reference]
        if part == 'evidence':
            record = replace(record, evidence=replace(record.evidence, assertion_count=99))
        elif part == 'core':
            record = replace(record, core=record.core + b' ')
        else:
            record = replace(record, binding=replace(record.binding, dependency_digest='b' * 64))
        owner._records[reference] = record
        assert authority.assess_candidate(frozen, reference).decision.status is DeliveryStatus.BLOCKED
    finally:
        bundles.close()


def test_full_candidate_identity_and_real_corrupt_bundle_are_rechecked(tmp_path):
    from test_delivery_bundle_store import mutate
    bundles, frozen, owner, authority = session(tmp_path)
    try:
        writers = fixture_writers(owner, authority._policy)
        reference = seal_fixture(owner, authority, frozen, writers)
        candidate = replace(frozen.candidate, component_id='other-component')
        assert candidate.bundle_hash == frozen.candidate.bundle_hash
        original = bundles.read(frozen, LIMITS)
        other = bundles.freeze(candidate, dict(original.members), original.dependencies, LIMITS)
        assert authority.assess_candidate(other, reference).decision.status is DeliveryStatus.BLOCKED
        mutate(bundles, 'UPDATE members SET payload=? WHERE bundle_id=?',
               (b'corrupted', frozen.storage_ref.split(':', 1)[1]))
        with pytest.raises(BundleStorageError):
            authority.assess_candidate(frozen, reference)
    finally:
        bundles.close()


def test_capacity_failure_fences_old_readers_without_eviction_and_close_preserves_history(tmp_path):
    bundles, frozen, owner, authority = session(tmp_path)
    try:
        writers = fixture_writers(owner, authority._policy)
        reference = seal_fixture(owner, authority, frozen, writers)
        before = owner.audit_events
        owner._limits = EvidenceLimits(len(before), 4 * 1024 * 1024)
        with pytest.raises(AuthorityError, match='capacity_fenced'):
            owner.revoke_record(reference, 'capacity fault while withdrawing')
        assert owner.audit_events == before
        with pytest.raises(AuthorityError, match='unavailable'):
            authority.assess_candidate(frozen, reference)
        owner.close()
        assert owner.audit_events == before
        with pytest.raises(AuthorityError):
            owner.authority(make_run(), authority._policy, authority._suite, PROFILES)
    finally:
        bundles.close()


@pytest.mark.parametrize('target', [Target.PYTHON, Target.C])
def test_real_single_capture_consumes_authority_and_keeps_default_public_result(tmp_path, target):
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.contracts.targets import TargetLanguage
    vi, bundles, old_app, pipeline = pipeline_with_capture(tmp_path, (target,))
    owner = HostEvidenceStore(bundles, LIMITS, EvidenceLimits(512, 4 * 1024 * 1024))
    try:
        plan = old_app.bundle_plans[0]
        authority = owner.authority(make_run(), make_policy(target),
                                    replace(make_suite(), source_snapshot_id=plan.material.source_snapshot_id), PROFILES,
                                    execution_context=old_app.context)
        app = compose_conversion(ai_runtime=old_app.model_runtime, context=old_app.context,
                                 bundle_store=bundles, bundle_plans=old_app.bundle_plans,
                                 bundle_limits=LIMITS, bundle_authorities=(authority,))
        pipeline.bind_conversion_application(app)
        result = (pipeline.run_target(vi, TargetLanguage.C, pseudo='x = 1', subvi_info='', export_ir=False)
                  if target is Target.C else pipeline.run(vi, pseudo='x = 1', subvi_info='', export_ir=False))
        assert not result.errors and len(app.bundle_assessments) == 1
        assessment = app.bundle_assessments[0]
        assert assessment.snapshot == app.bundle_snapshots[0]
        assert assessment.decision.status is DeliveryStatus.BLOCKED
        assert 'source_binding_unproven' in assessment.decision.reasons
        assert 'evidence_untrusted' in assessment.decision.reasons
        assert app.child().bundle_assessments is app.bundle_assessments
        assert app.child().bundle_authorities is app.bundle_authorities
        assert not hasattr(result, 'evidence') and not hasattr(result, 'published_bundle')
    finally:
        owner.close()
        bundles.close()


def test_actual_capture_authority_rejects_different_request_context_before_work(tmp_path):
    from lv_trans.application.context import ExecutionContext
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.contracts.errors import InternalContractError
    vi, bundles, old_app, pipeline = pipeline_with_capture(tmp_path, (Target.PYTHON,))
    owner = HostEvidenceStore(bundles, LIMITS, EvidenceLimits(512, 4 * 1024 * 1024))
    try:
        authority = owner.authority(make_run(), make_policy(), make_suite(), PROFILES,
                                    execution_context=old_app.context)
        kwargs = dict(ai_runtime=old_app.model_runtime, bundle_store=bundles,
                      bundle_plans=old_app.bundle_plans, bundle_limits=LIMITS,
                      bundle_authorities=(authority,))
        other = ExecutionContext()
        with pytest.raises(AuthorityError, match='run_context_already_bound'):
            owner.authority(authority._run, make_policy(), make_suite(), PROFILES,
                            execution_context=other)
        with pytest.raises(AuthorityError, match='run_context_already_bound'):
            owner.authority(authority._run, make_policy(), make_suite(), PROFILES)
        with pytest.raises(AuthorityError, match='run_context_already_bound'):
            EvidenceAuthority(owner, authority._run, make_policy(), make_suite(), PROFILES, ())
        unbound = make_run(run_id='unbound-run')
        owner.authority(unbound, make_policy(), make_suite(), PROFILES)
        with pytest.raises(AuthorityError, match='run_context_already_bound'):
            owner.authority(unbound, make_policy(), make_suite(), PROFILES,
                            execution_context=old_app.context)
        with pytest.raises(InternalContractError):
            compose_conversion(context=other, **kwargs)
        app = compose_conversion(context=old_app.context, **kwargs)
        with pytest.raises(InternalContractError):
            app.bind_context(other)
        assert app.context is old_app.context and app.child().context is old_app.context
        app.context = other
        with pytest.raises(InternalContractError):
            app.capture_generated_bundle(vi, (), '', '', '', False)
        assert not app.bundle_assessments and not app.bundle_snapshots
        assert bundles._db.execute('SELECT count(*) FROM bundles').fetchone()[0] == 0
    finally:
        bundles.close()


def test_context_cancel_during_actual_single_authority_read_does_not_append_assessment(tmp_path, monkeypatch):
    from lv_trans.application.context import AdmissionRejected
    from lv_trans.composition.conversion import compose_conversion
    vi, bundles, old_app, pipeline = pipeline_with_capture(tmp_path, (Target.PYTHON,))
    owner = HostEvidenceStore(bundles, LIMITS, EvidenceLimits(512, 4 * 1024 * 1024))
    authority = owner.authority(make_run(), make_policy(), make_suite(), PROFILES,
                                execution_context=old_app.context)
    app = compose_conversion(ai_runtime=old_app.model_runtime, context=old_app.context,
                             bundle_store=bundles, bundle_plans=old_app.bundle_plans,
                             bundle_limits=LIMITS, bundle_authorities=(authority,))
    pipeline.bind_conversion_application(app)
    read = bundles.read
    observed = []
    assess = authority.assess_candidate

    def cancel_read(*args, **kwargs):
        snapshot = read(*args, **kwargs)
        app.context.cancel()
        return snapshot

    def during_assessment(*args, **kwargs):
        monkeypatch.setattr(bundles, 'read', cancel_read)
        value = assess(*args, **kwargs)
        observed.append(value)
        return value

    monkeypatch.setattr(authority, 'assess_candidate', during_assessment)
    try:
        with pytest.raises(AdmissionRejected):
            pipeline.run(vi, pseudo='x = 1', subvi_info='', export_ir=False)
        assert len(observed) == 1 and observed[0].decision.status is DeliveryStatus.CANCELED
        assert not app.bundle_assessments and not app.bundle_snapshots
    finally:
        bundles.close()


@pytest.mark.parametrize('changed', ['target', 'qualification', 'environment'])
def test_host_runner_cannot_relabel_qualification_target_or_environment(tmp_path, changed):
    bundles, frozen, owner, authority = session(tmp_path)
    try:
        writers = fixture_writers(owner, authority._policy)
        policy = authority._policy
        if changed == 'target':
            candidate, payloads, dependencies = sample(Target.C)
            frozen = bundles.freeze(candidate, payloads, dependencies, LIMITS)
            policy = make_policy(Target.C, scope=candidate.scope)
        elif changed == 'qualification':
            policy = replace(policy, runner_qualification_hash='b' * 64)
        else:
            policy = replace(policy, environment_hash='b' * 64)
        other = owner.authority(authority._run, policy, authority._suite, PROFILES)
        multi_source = None
        if changed == 'target':
            multi_source = owner.register_provider('fixture-only-common-source', 'v1', H,
                                                   'fixture-only-common-source-qualification', H,
                                                   GROUPS['source'], (policy.support_profile,),
                                                   targets=(Target.PYTHON, Target.C))
        token = owner.begin(other, frozen)
        with pytest.raises(AuthorityError):
            writers['runner'].execution(token, execution())
        if changed == 'target':
            with pytest.raises(AuthorityError):
                writers['source'].observe(token, 'source_binding', CheckStatus.PASSED)
            multi_source.observe(token, 'source_binding', CheckStatus.PASSED)
        if changed == 'environment':
            with pytest.raises(AuthorityError):
                writers['runner'].observe(token, 'target_build', CheckStatus.PASSED)
    finally:
        bundles.close()
