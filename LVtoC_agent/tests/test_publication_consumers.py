"""Actual publication consumers; all source/runner registrations below are synthetic."""
from dataclasses import replace
import threading

import pytest

from lv_trans.application.context import AdmissionRejected, ExecutionContext
from lv_trans.agent.cancellation import CancellationScope
from lv_trans.delivery.authority import EvidenceLimits, HostEvidenceStore
from lv_trans.delivery.bundle_store import BundleCapturePlan, BundleStore
from lv_trans.delivery.contracts import FileRole, Target
from lv_trans.delivery.publication import PublicationError, PublicationService
from lv_trans.delivery.runtime_store import RuntimeAuthorityError, RuntimeAuthorityStore, RuntimeLimits
from test_delivery_bundle_store import DbProxy, LIMITS, sample
from test_delivery_contracts import make_policy, make_run, make_suite
from test_evidence_authority import GROUPS, PROFILES, seal_fixture


pytestmark = pytest.mark.integration
H = 'a' * 64
RUNTIME_LIMITS = RuntimeLimits(4096, 1024 * 1024, 16 * 1024 * 1024, 64 * 1024 * 1024, 20)


def _composed_publication(publication, tmp_path, *, bindings_change=None):
    from lv_trans.workbench.production import make_publication_factory
    from lv_trans.workbench.execution import CapturedContext, ToolExecutionContext
    previous, runtime, owner, _ = publication
    previous.close()
    context = ExecutionContext()
    execution = ToolExecutionContext(CapturedContext('fixture', context.ledger.request_id, 1),
        threading.Event(), None, None, {}, execution_context=context)
    seen = []
    def bindings(execution):
        value = tuple((owner.authority(make_run(run_id=execution.context.request_id),
            authority._policy, authority._suite, PROFILES,
            execution_context=execution.execution_context), plan)
            for authority, plan in previous._bindings)
        seen.extend(value)
        return bindings_change(value) if bindings_change else value
    parent = tmp_path / 'explicit-root'
    parent.mkdir()
    factory = make_publication_factory(runtime_store=runtime, bindings_factory=bindings,
        root_directory=parent, com_broker=object(), conversations_reader=lambda: None)
    return factory, execution, seen, parent


def test_production_publication_factory_binds_real_registry_and_remains_unqualified(publication, tmp_path):
    factory, execution, _, parent = _composed_publication(publication, tmp_path)
    service, registry = factory(execution)
    try:
        assert service.context is execution.execution_context
        assert registry._publication_service is service
        assert registry.output_root.relative_to(service.staging).parts
        assert service.root.parent == parent and service.list_artifacts() == ()
        assert not publication[2]._active_providers
        with pytest.raises(ValueError, match='bind once'):
            factory(execution)
        assert len(list(parent.iterdir())) == 1
    finally:
        service.close()
    assert publication[1].request_info(service._authority)['status'] == 'blocked'


@pytest.mark.parametrize('change', ['cancel', 'request', 'bindings', 'parent'])
def test_production_publication_factory_rejects_changed_custody_before_accept(publication, tmp_path, change):
    from dataclasses import replace
    factory, execution, seen, parent = _composed_publication(publication, tmp_path,
        bindings_change=(lambda value: list(value)) if change == 'bindings' else None)
    before = publication[1].checkpoint()
    if change == 'cancel':
        execution.stop_event.set()
    elif change == 'request':
        execution.context = replace(execution.context, request_id='different')
    elif change == 'parent':
        parent.rename(tmp_path / 'old-root')
        parent.mkdir()
    with pytest.raises((ValueError, TypeError)):
        factory(execution)
    assert list(parent.iterdir()) == []
    after = publication[1].checkpoint()
    if change == 'bindings':
        # Creating the trusted authority records its context, not a request accept.
        assert after.revision == before.revision + 1
        assert execution.context.request_id not in publication[1].diagnostic()['state']['requests']
    else:
        assert after == before
    assert bool(seen) is (change == 'bindings')


def test_production_publication_factory_closes_failed_registry_without_legacy_fallback(publication, tmp_path, monkeypatch):
    from lv_trans.workbench import production
    factory, execution, seen, parent = _composed_publication(publication, tmp_path)
    primary = RuntimeError('registry construction failed')
    def fail(**kwargs):
        raise primary
    monkeypatch.setattr(production, 'WorkbenchToolRegistry', fail)
    with pytest.raises(RuntimeError) as error:
        factory(execution)
    assert error.value is primary
    bound = execution.execution_context.ledger._publication
    assert bound._closed and bound._close_outcome == 'blocked'
    assert publication[1].request_info(seen[0][0])['status'] == 'blocked'
    assert len(list(parent.iterdir())) == 1  # Retain diagnostics, never delete request evidence.
    from lv_trans.application.context import TaskEndedError
    with pytest.raises(TaskEndedError):
        factory(execution)


@pytest.mark.parametrize('byte_limit', [RUNTIME_LIMITS.max_state_bytes, 10 ** 100])
def test_external_history_pin_reads_without_live_authority(publication, tmp_path, byte_limit):
    from lv_trans.delivery.diagnostic_history import DiagnosticHistoryBinding
    from lv_trans.workbench.artifacts import ArtifactService
    service, runtime, owner, frozen = publication
    service._bindings[0][0].assess_candidate(frozen[0])
    tip = runtime.checkpoint()
    path = tmp_path / 'diagnostic.json'
    digest = runtime.create_projection(path, tip)
    request_id = service.context.ledger.request_id
    binding = DiagnosticHistoryBinding('conversation', request_id, str(path), digest, tip,
                                      replace(RUNTIME_LIMITS, max_state_bytes=byte_limit))
    service.close()
    reader = ArtifactService(None, diagnostic_history=(binding,))
    result = reader.run_diagnostics(request_id, conversation_id='conversation')
    assert result['availability'] == 'unavailable' and result['units'] == []
    assert result['history_source'] == 'externally_pinned_snapshot'
    assert result['total_assessments'] == 1
    assert result['assessment_history'][0]['status'] == 'blocked'
    assert result['assessment_history'][0]['current_qualification'] is False
    assert reader.run_diagnostics(request_id, conversation_id='other')['history_source'] == 'unavailable'
    assert ArtifactService(None).run_diagnostics(request_id)['history_source'] == 'unavailable'
    assert not runtime.pending_outbox()


@pytest.mark.parametrize('mutation', ['bytes', 'checkpoint', 'limit', 'missing'])
def test_external_history_pin_fails_closed(publication, tmp_path, mutation):
    from lv_trans.delivery.diagnostic_history import DiagnosticHistoryBinding
    from lv_trans.workbench.artifacts import ArtifactService
    service, runtime, owner, frozen = publication
    service._bindings[0][0].assess_candidate(frozen[0])
    path = tmp_path / 'diagnostic.json'
    tip = runtime.checkpoint()
    digest = runtime.create_projection(path, tip)
    limits = RUNTIME_LIMITS
    if mutation == 'bytes':
        path.write_bytes(path.read_bytes() + b' ')
    elif mutation == 'checkpoint':
        tip = replace(tip, revision=tip.revision + 1)
    elif mutation == 'limit':
        limits = replace(limits, max_state_bytes=1)
    else:
        path = tmp_path / 'absent.json'
    binding = DiagnosticHistoryBinding('conversation', service.context.ledger.request_id,
                                      str(path), digest, tip, limits)
    result = ArtifactService(None, diagnostic_history=(binding,)).run_diagnostics(
        service.context.ledger.request_id, conversation_id='conversation')
    assert result['availability'] == 'unavailable' and result['history_source'] == 'unavailable'
    assert not result.get('assessment_history')


def test_frontend_retry_rejects_sdk_owner_side_table_binding(publication, tmp_path, monkeypatch):
    from test_w3_plan_contracts import _failed_frontend_retry
    from lv_trans.pipeline.frontend_retry import FrontendRetryError
    from lv_trans.application import producer_materials as values
    pipeline, app, retry = _failed_frontend_retry(tmp_path, monkeypatch)
    try:
        before = values._capture(pipeline.sdk)
        pipeline.sdk.bind_publication_candidate(publication[0])
        assert values._capture(pipeline.sdk) == before
        count = len(app.stage_attempts)
        with pytest.raises(FrontendRetryError, match='owner_changed'):
            retry.retry('no-owner-borrow')
        assert len(app.stage_attempts) == count and retry._result is None
    finally:
        retry.__exit__(None, None, None)


def test_external_history_pin_rejects_malformed_pinned_projection(publication, tmp_path):
    import hashlib
    import json
    from lv_trans.delivery.diagnostic_history import DiagnosticHistoryBinding
    from lv_trans.delivery.runtime_store import _json
    from lv_trans.workbench.artifacts import ArtifactService
    service, runtime, owner, frozen = publication
    service._bindings[0][0].assess_candidate(frozen[0])
    path = tmp_path / 'malformed.json'
    tip = runtime.checkpoint()
    runtime.create_projection(path, tip)
    value = json.loads(path.read_bytes())
    for request in value['state']['requests'].values():
        for plan in request['plans'].values():
            plan['producer_path'] = 7
    raw = _json(value)
    path.write_bytes(raw)
    binding = DiagnosticHistoryBinding('conversation', service.context.ledger.request_id,
        str(path), hashlib.sha256(raw).hexdigest(), tip, RUNTIME_LIMITS)
    result = ArtifactService(None, diagnostic_history=(binding,)).run_diagnostics(
        service.context.ledger.request_id, conversation_id='conversation')
    assert result['history_source'] == 'unavailable'


@pytest.fixture
def publication(tmp_path, request):
    bundles = BundleStore.create(tmp_path / 'bytes.db')
    runtime = RuntimeAuthorityStore.create(tmp_path / 'runtime.db', RUNTIME_LIMITS)
    owner = HostEvidenceStore(bundles, LIMITS, EvidenceLimits(4096, 16 * 1024 * 1024),
                              runtime_store=runtime)
    context = ExecutionContext()
    if hasattr(request, 'param'):
        from lv_trans.application.context import TaskLedger
        from lv_trans.contracts.budgets import default_finite_budget_profile
        profile = default_finite_budget_profile()
        context = ExecutionContext(TaskLedger('fixture-stages', finite_profile=replace(
            profile, accounts=replace(profile.accounts, stage_attempt=request.param))))
    bindings, frozen_values = [], []
    for target in (Target.PYTHON, Target.C):
        candidate, payloads, dependencies = sample(target)
        frozen = bundles.freeze(candidate, payloads, dependencies, LIMITS)
        auxiliary = tuple((entry, payloads[entry.relative_path]) for entry in candidate.files
                          if entry.role in (FileRole.HELPER, FileRole.DEPENDENCY))
        plan = BundleCapturePlan('fixture-main.vi', target, candidate.scope, candidate.component_id,
                                 candidate.material, dependencies,
                                 'main.py' if target is Target.PYTHON else 'main.c',
                                 None if target is Target.PYTHON else 'main.h', auxiliary)
        policy = make_policy(target, scope=candidate.scope)
        suite = replace(make_suite(), source_snapshot_id=candidate.material.source_snapshot_id)
        authority = owner.authority(make_run(), policy, suite, PROFILES, execution_context=context)
        bindings.append((authority, plan))
        frozen_values.append(frozen)
    service = PublicationService(runtime, tuple(bindings), tmp_path / 'owned-publication')
    for frozen in frozen_values:
        service._record_capture(context, frozen)
    try:
        yield service, runtime, owner, tuple(frozen_values)
    finally:
        service.close()
        owner.close()
        runtime.close()
        bundles.close()


def qualify(publication):
    service, runtime, owner, frozen = publication
    writers = {name: owner.register_provider(
        'fixture-only-' + name, 'fixture-v1', H, 'fixture-only-' + name, H,
        domains, ('pure-static-v1',), targets=(Target.PYTHON, Target.C),
        environments=(H,) if name == 'runner' else ())
        for name, domains in GROUPS.items()}
    for (authority, plan), item in zip(service._bindings, frozen):
        seal_fixture(owner, authority, item, writers)
    return writers


@pytest.mark.parametrize('target,kind,stage', [
    (target, kind, stage)
    for target in (Target.PYTHON, Target.C)
    for kind in ('single', 'batch')
    for stage in ('semantic', 'codegen', 'review')
    # Single C assesses its candidate inside codegen; no separate review stage.
    if not (target == Target.C and kind == 'single' and stage == 'review')
])
def test_live_production_stage_recovery_keeps_owner_and_never_grants_publication(tmp_path, monkeypatch, stage, kind, target):
    from test_delivery_bundle_store import pipeline_with_capture
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.application.stage_selection import StageSelection, StageSelectionPolicy, selection_scope
    vi, bundles, old_app, pipeline = pipeline_with_capture(tmp_path, (target,))
    runtime = RuntimeAuthorityStore.create(tmp_path / 'retry-runtime.db', RUNTIME_LIMITS)
    owner = HostEvidenceStore(bundles, LIMITS, EvidenceLimits(4096, 16 * 1024 * 1024), runtime_store=runtime)
    plan = old_app.bundle_plans[0]
    authority = owner.authority(make_run(), make_policy(target),
        replace(make_suite(), source_snapshot_id=plan.material.source_snapshot_id), PROFILES,
        execution_context=old_app.context)
    service = PublicationService(runtime, ((authority, plan),), tmp_path / 'retry-publication')
    app = compose_conversion(ai_runtime=old_app.model_runtime, publication_service=service)
    pipeline.bind_conversion_application(app)
    if kind == 'batch':
        from types import SimpleNamespace
        from lv_trans.batch.orchestrator import BatchConverter
        from lv_trans.bridge.agent import ConversionResult
        agent = SimpleNamespace(client=None, extract=lambda task:
            ConversionResult(str(vi), target.value, 'x = 1', ''))
        pipeline = BatchConverter(agent=agent, ai_runtime=old_app.model_runtime, max_retries=1)
        pipeline.bind_conversion_application(app)
        monkeypatch.setenv('LV_AGENT_PARSE_WORKERS', '1')
    original, frames = app.attempt, []
    def fail_once(name, callback, *args, **kwargs):
        if name == stage:
            frames.append(service.current_frame())
            if len(frames) == 1:
                def fail():
                    sdk = pipeline.sdk if kind == 'single' else pipeline._current_sdk
                    sdk.enums['partial'] = {'value': 1}
                    raise RuntimeError('controlled live production failure')
                return original(name, fail, *args, **kwargs)
        return original(name, callback, *args, **kwargs)
    monkeypatch.setattr(app, 'attempt', fail_once)
    if kind == 'batch' and stage == 'semantic':
        material_recipe = pipeline._material_recipe
        def fail_ir(path, recipe, registry, target, inputs, callback):
            if recipe == 'batch.ir' and not frames:
                def fail():
                    frames.append(service.current_frame())
                    pipeline._current_sdk.enums['partial'] = {'value': 1}
                    raise RuntimeError('controlled live production IR failure')
                callback = fail
            return material_recipe(path, recipe, registry, target, inputs, callback)
        monkeypatch.setattr(pipeline, '_material_recipe', fail_ir)
    selection = StageSelection(app.context, threading.Event(), StageSelectionPolicy(4 * 1024 * 1024, 1, 2, 8))
    def choose(timeout=None):
        item = selection.snapshot()[-1]
        selection.submit(item['ticket'], 'original-frame-only')
    monkeypatch.setattr(selection._condition, 'wait', choose)
    try:
        with selection_scope(selection):
            try:
                if kind == 'single':
                    pipeline.run(vi, pseudo='x = 1', subvi_info='', export_ir=False, emit_c=target is Target.C)
                else:
                    from lv_trans.contracts.targets import TargetLanguage
                    pipeline.convert_folder(tmp_path, TargetLanguage(target.value), tmp_path / 'unused-out')
            except RuntimeError as error:
                raise AssertionError(selection.snapshot()) from error
        assert len(frames) == 2 and frames[0] is frames[1] and not frames[0].active
        assert selection.snapshot()[0]['status'] == 'recovered'
        assert not selection.snapshot()[0]['published']
        sdk = pipeline.sdk if kind == 'single' else pipeline._committed_sdk
        assert sdk.publication_owner() is service
        assert 'partial' not in sdk.enums
        assert not runtime.pending_outbox() and not list(service.exports.iterdir())
        assert service.report()['delivery_status'] == 'blocked'
    finally:
        service.close(); owner.close(); runtime.close(); bundles.close()


@pytest.mark.parametrize('change', ['frame', 'cancel', 'plan', 'fence', 'revocation'])
def test_production_stage_binding_rejects_stale_scope_and_material(publication, change):
    service, runtime, owner, frozen = publication
    with service.producing(service.context):
        binding = service.stage_recovery_binding(service.context, [service.plans[0].producer_path])
        binding.check()
        if change == 'frame': service._local.frame = None
        elif change == 'cancel': service.context.cancel()
        elif change == 'plan': service._bindings = service._bindings[:1]
        elif change == 'fence': service._fenced = True
        else: owner._revoked_records.add('synthetic-revocation')
        with pytest.raises((PublicationError, AdmissionRejected, RuntimeAuthorityError)):
            binding.check()
    assert not runtime.pending_outbox()


def test_production_component_cancel_obeys_owner_before_ledger_lock_order(publication):
    from lv_trans.sdk.component import ComponentEffects
    from lv_trans.sdk import SDKLibrary
    service, runtime, owner, frozen = publication
    sdk = service.private_sdk(SDKLibrary())
    started, done = threading.Event(), threading.Event()
    errors = []
    def cancel():
        started.set()
        try:
            service.context.cancel()
        except BaseException as error:
            errors.append(error)
        finally:
            done.set()
    with service.producing(service.context):
        effects = ComponentEffects(sdk, service.context, [service.plans[0].producer_path])
        thread = threading.Thread(target=cancel)
        def validate():
            thread.start()
            assert started.wait(1)
            assert not done.is_set()
        try:
            effects.commit_local(validate)
            assert effects.committed
        finally:
            thread.join(2)
            effects.close()
        assert done.is_set() and not thread.is_alive() and not errors
    assert not runtime.pending_outbox()


def test_complex_ir_cache_keeps_publication_owner_request_local(publication):
    from pathlib import Path
    from test_w3_plan_contracts import _pure_facts_application
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.application.ir_materials import freeze
    from lv_trans.ast.models import OpKind, OpNode, VI_AST
    from lv_trans.semantic.enrich import EnrichedVI_AST
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    from lv_trans.sdk import SDKLibrary
    service, runtime, owner, frozen = publication
    path = Path(service.plans[0].producer_path)
    shared, results = SharedPureFacts(), []
    sdk = service.private_sdk(SDKLibrary())
    for unused in range(2):
        app = _pure_facts_application()
        app.context = service.context
        app.facts_pool._shared_rules = shared
        enriched = EnrichedVI_AST(VI_AST(str(path), path.stem, operations=[
            OpNode(OpKind.FOR_LOOP, body_ops=[OpNode(OpKind.ASSIGN, attrs={'expr': '1'})])]))
        with service.producing(service.context), app.facts_pool.request(app.context):
            results.append(build_module_from_enriched(enriched, path, '', sdk, facts_access=app.facts_access))
    assert freeze(results[0]) == freeze(results[1])
    assert results[0] is not results[1]
    assert shared.computed == shared.hits == 1
    assert sdk.publication_owner() is service and not runtime.pending_outbox()


def test_actual_generation_cache_survives_suite_runner_changes_but_admission_does_not(tmp_path):
    from test_delivery_bundle_store import pipeline_with_capture
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.application.materials import SharedPureFacts
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    vi, bundles, old_app, unused = pipeline_with_capture(tmp_path, (Target.PYTHON,))
    shared = SharedPureFacts()
    sources, validations, computes = [], [], []
    try:
        for index in range(3):
            runtime = RuntimeAuthorityStore.create(tmp_path / ('runtime-%s.db' % index), RUNTIME_LIMITS)
            owner = HostEvidenceStore(bundles, LIMITS, EvidenceLimits(4096, 16 * 1024 * 1024), runtime_store=runtime)
            context = ExecutionContext()
            plan = old_app.bundle_plans[0]
            suite = replace(make_suite(), source_snapshot_id=plan.material.source_snapshot_id,
                            comparator_hash=('b' if index else 'a') * 64)
            profiles = PROFILES if index < 2 else (('runner', 'fixture-new-runner', 'c' * 64),)
            authority = owner.authority(make_run(run_id='cache-run-%s' % index), make_policy(Target.PYTHON),
                suite, profiles, execution_context=context)
            service = PublicationService(runtime, ((authority, plan),), tmp_path / ('publication-%s' % index))
            app = compose_conversion(ai_runtime=old_app.model_runtime, publication_service=service)
            app.facts_pool._shared_rules = shared
            pipeline = SingleVIPipeline(output_dir=tmp_path / 'never-public', ai_runtime=old_app.model_runtime,
                conversion_application=app, use_llm_codegen=False)
            try:
                pipeline.run(vi, pseudo='x = 1', subvi_info='', export_ir=False)
                frozen = app.bundle_snapshots[-1].frozen
                sources.append(bundles.read(frozen, LIMITS).read_file('main.py'))
                decision = authority.assess_candidate(frozen).decision
                validations.append(decision.request.validation_key)
                computes.append(shared.computed)
                assert decision.status.value == 'blocked' and not runtime.pending_outbox()
                assert app.stage_attempts and not list(service.exports.iterdir())
            finally:
                service.close(); owner.close(); runtime.close()
        assert sources[0] == sources[1] == sources[2]
        assert computes[0] == computes[1] == computes[2] and shared.hits > 0
        assert len(set(validations)) == 3
    finally:
        bundles.close()


def test_actual_parent_request_owns_two_targets_and_one_terminal(publication):
    service, runtime, owner, frozen = publication
    qualify(publication)
    first = service.submit_unit(frozen[0])
    second = service.submit_unit(frozen[1])
    assert first['status'] == second['status'] == 'published'
    info = runtime.request_info(service._authority)
    assert info['status'] == 'running' and len(info['units']) == 2
    assert len(runtime.pending_outbox()) == 2
    assert len(service.list_artifacts()) == 7
    service.context.ledger.seal()
    assert service.report()['status'] == 'completed'
    assert runtime.request_info(service._authority)['terminal_count'] == 1
    assert service.read_member(first['publication_ref'], 'main.py') == b'x = 1\n'
    assert service.read_member(second['publication_ref'], 'main.h') == b'int main(void);\n'


def test_missing_qualifications_persist_blocked_without_exports(publication):
    service, runtime, owner, frozen = publication
    for item in frozen:
        result = service.submit_unit(item)
        assert result['status'] == 'blocked'
        assert 'source_binding_unproven' in result['reasons']
        assert not result['publication_ref'] and not result['artifact_ids']
    assert not list(service.exports.iterdir())
    assert not runtime.pending_outbox()
    service.context.ledger.seal()
    assert service.report()['status'] == 'blocked'


def test_one_request_cancel_prevents_future_units_but_preserves_prior_commit(publication):
    service, runtime, owner, frozen = publication
    qualify(publication)
    first = service.submit_unit(frozen[0])
    service.context.cancel()
    info = runtime.request_info(service._authority)
    assert info['status'] == 'canceled' and info['cancel_requested'] and info['terminal_count'] == 1
    before = runtime.checkpoint()
    with pytest.raises((AdmissionRejected, RuntimeAuthorityError, PublicationError)):
        service.submit_unit(frozen[1])
    assert runtime.checkpoint() == before and len(runtime.pending_outbox()) == 1
    # Cancellation stops unfinished work. It does not falsely retract an
    # independently committed version; current issuer/authorization still apply.
    assert service.read_member(first['publication_ref'], 'main.py') == b'x = 1\n'


def test_child_scope_cancel_blocks_only_its_prepared_unit(publication):
    service, runtime, owner, frozen = publication
    qualify(publication)
    child = service.context.child()
    authority, plan = service._bindings[0]
    info = runtime.request_info(authority)
    capture = service._record_capture(child, frozen[0])
    reference = runtime.prepare_request_unit(authority, plan, frozen[0], capture,
                                             expected_revision=info['revision'])
    child.cancel()
    info = runtime.request_info(authority)
    with pytest.raises(RuntimeAuthorityError, match='ownership_or_scope'):
        runtime.commit_request_unit(authority, reference, expected_revision=info['revision'],
                                    idempotency_key='late-child')
    assert service.submit_unit(frozen[1])['status'] == 'published'
    assert not service.context.scope.event.is_set()
    assert len(runtime.pending_outbox()) == 1


def test_terminal_request_rejects_late_new_unit_without_rewriting_audit(publication):
    service, runtime, owner, frozen = publication
    qualify(publication)
    first = service.submit_unit(frozen[0])
    assert service.finish() == 'partial'
    before = runtime.checkpoint()
    with pytest.raises(RuntimeAuthorityError, match='request_canceled_or_terminal'):
        service.submit_unit(frozen[1])
    assert runtime.checkpoint() == before
    assert service.read_member(first['publication_ref'], 'main.py')


@pytest.mark.parametrize('revocation', ['record', 'provider', 'authorization'])
def test_each_current_read_rechecks_receipt_issuer_and_authorization(publication, revocation):
    from lv_trans.delivery.contracts import CheckStatus
    service, runtime, owner, frozen = publication
    writers = qualify(publication)
    result = service.submit_unit(frozen[0])
    commit = runtime.request_publications(service._authority)[0]
    if revocation == 'record':
        owner.revoke_record(commit['record_ref'], 'fixture withdrawal')
    elif revocation == 'provider':
        owner.revoke_provider('fixture-only-source', 'fixture withdrawal')
    else:
        writers['context'].observe_current(service._authority, frozen[0], 'authorization', CheckStatus.FAILED)
    with pytest.raises(RuntimeAuthorityError, match='publication_current_gate_blocked'):
        service.read_member(result['publication_ref'], 'main.py')
    assert runtime.read_committed_audit(result['publication_ref'], service.bundle_store, LIMITS)[0] == commit


def test_exports_are_new_owned_current_bytes_and_changes_are_rejected(publication):
    service, runtime, owner, frozen = publication
    qualify(publication)
    result = service.submit_unit(frozen[1])
    directory = service.export_bundle(result['publication_ref'])
    assert service.exports in directory.parents
    assert (directory / 'main.h').read_bytes() == b'int main(void);\n'
    assert service.export_bundle(result['publication_ref']) == directory
    (directory / 'main.h').write_bytes(b'changed')
    with pytest.raises(PublicationError, match='export_changed'):
        service.export_bundle(result['publication_ref'])


def test_public_cancellation_chain_does_not_swallow_persistence_failure(publication):
    service, runtime, owner, frozen = publication
    parent = CancellationScope()
    child = parent.child()
    service.context.bind_cancellation(child)
    original = runtime._db
    failure = RuntimeError('fixed durable-cancel failure')
    class Proxy(DbProxy):
        @property
        def in_transaction(self):
            return self.db.in_transaction
    def fail(sql, parameters):
        if sql.startswith('UPDATE authority_state'):
            raise failure
    runtime._db = Proxy(original, fail)
    try:
        for scope in (parent, child, parent):
            with pytest.raises(RuntimeError) as caught:
                scope.cancel()
            assert caught.value is failure
        assert service._fenced and owner._fenced and service.context.scope.event.is_set()
    finally:
        runtime._db = original
        child.close()
        parent.close()


def test_repeated_public_cancel_waits_for_same_durable_result(publication):
    service, runtime, owner, frozen = publication
    scope = CancellationScope()
    service.context.bind_cancellation(scope)
    entered, release, second_done = threading.Event(), threading.Event(), threading.Event()
    original = runtime._db
    class Proxy(DbProxy):
        @property
        def in_transaction(self):
            return self.db.in_transaction
    def pause(sql, parameters):
        if sql.startswith('UPDATE authority_state'):
            entered.set()
            assert release.wait(5)
    runtime._db = Proxy(original, pause)
    errors = []
    def cancel(done=None):
        try:
            scope.cancel()
        except BaseException as error:
            errors.append(error)
        finally:
            if done is not None:
                done.set()
    first = threading.Thread(target=cancel)
    second = threading.Thread(target=cancel, args=(second_done,))
    try:
        first.start()
        assert entered.wait(5)
        second.start()
        assert not second_done.wait(0.05)
        release.set()
        first.join(5)
        second.join(5)
        assert not first.is_alive() and not second.is_alive() and not errors
        assert runtime.request_info(service._authority)['status'] == 'canceled'
    finally:
        release.set()
        runtime._db = original
        scope.close()


@pytest.mark.parametrize('fail_write', [False, True])
def test_late_host_registration_joins_already_canceled_scope_result(publication, fail_write):
    service, runtime, owner, frozen = publication
    scope = CancellationScope()
    scope.cancel()  # No host context was registered at this earlier point.
    entered, release, repeated_done = threading.Event(), threading.Event(), threading.Event()
    original = runtime._db
    failure = RuntimeError('fixed late durable cancellation')
    class Proxy(DbProxy):
        @property
        def in_transaction(self):
            return self.db.in_transaction
    def pause(sql, parameters):
        if sql.startswith('UPDATE authority_state'):
            entered.set()
            assert release.wait(5)
            if fail_write:
                raise failure
    runtime._db = Proxy(original, pause)
    registered_errors, repeated_errors = [], []
    def register():
        try:
            service.context.bind_cancellation(scope)
        except BaseException as error:
            registered_errors.append(error)
    def repeat():
        try:
            scope.cancel()
        except BaseException as error:
            repeated_errors.append(error)
        finally:
            repeated_done.set()
    first, second = threading.Thread(target=register), threading.Thread(target=repeat)
    try:
        first.start()
        assert entered.wait(5)
        second.start()
        assert not repeated_done.wait(0.05)
        release.set()
        first.join(5)
        second.join(5)
        assert not first.is_alive() and not second.is_alive()
        assert registered_errors == repeated_errors == ([failure] if fail_write else [])
    finally:
        release.set()
        runtime._db = original
        scope.close()


def test_late_child_host_registration_is_included_in_pending_parent_cancel(publication):
    service, runtime, owner, frozen = publication
    parent = CancellationScope()
    child = parent.child()
    callback_entered, callback_release = threading.Event(), threading.Event()
    sql_entered, sql_release, repeated_done = threading.Event(), threading.Event(), threading.Event()
    def hold_parent():
        callback_entered.set()
        assert callback_release.wait(5)
    parent.register(hold_parent)
    original = runtime._db
    class Proxy(DbProxy):
        @property
        def in_transaction(self):
            return self.db.in_transaction
    def pause(sql, parameters):
        if sql.startswith('UPDATE authority_state'):
            sql_entered.set()
            assert sql_release.wait(5)
    runtime._db = Proxy(original, pause)
    errors = []
    def invoke(callback, done=None):
        try:
            callback()
        except BaseException as error:
            errors.append(error)
        finally:
            if done is not None:
                done.set()
    first = threading.Thread(target=invoke, args=(parent.cancel,))
    register = threading.Thread(target=invoke, args=(lambda: service.context.bind_cancellation(child),))
    repeat = threading.Thread(target=invoke, args=(parent.cancel, repeated_done))
    try:
        first.start()
        assert callback_entered.wait(5)
        register.start()
        assert sql_entered.wait(5)
        repeat.start()
        assert not repeated_done.wait(0.05)
        callback_release.set()
        assert not repeated_done.wait(0.05)
        sql_release.set()
        for worker in (first, register, repeat):
            worker.join(5)
            assert not worker.is_alive()
        assert not errors
        assert runtime.request_info(service._authority)['status'] == 'canceled'
    finally:
        callback_release.set()
        sql_release.set()
        runtime._db = original
        child.close()
        parent.close()


@pytest.mark.parametrize('change', ['auxiliary', 'roles'])
def test_already_host_qualified_other_bytes_cannot_replace_accepted_plan(publication, change):
    import hashlib
    from lv_trans.delivery.contracts import CheckStatus, DeliveryStatus
    service, runtime, owner, frozen = publication
    writers = qualify(publication)
    index = 1 if change == 'roles' else 0
    authority, plan = service._bindings[index]
    original = frozen[index]
    snapshot = service.bundle_store.read(original, LIMITS)
    payloads = dict(snapshot.members)
    entries = list(original.candidate.files)
    if change == 'auxiliary':
        name = 'helpers/readme.txt'
        payloads[name] = b'other qualified helper'
        entries = [replace(entry, sha256=hashlib.sha256(payloads[name]).hexdigest(), size=len(payloads[name]))
                   if entry.relative_path == name else entry for entry in entries]
    else:
        # Keep both candidate target suffixes valid, so the counterexample
        # reaches accepted-plan enforcement rather than an earlier DTO check.
        entries = [replace(entry, role=FileRole.DEPENDENCY if entry.role is FileRole.SOURCE else FileRole.SOURCE)
                   if entry.relative_path in ('main.c', 'deps/leaf.c') else entry for entry in entries]
    other = service.bundle_store.freeze(replace(original.candidate, files=tuple(entries)),
                                         payloads, snapshot.dependencies, LIMITS)
    reference = seal_fixture(owner, authority, other, writers)
    assert authority.assess_candidate(other, reference).decision.status is DeliveryStatus.ALLOWED
    service._record_capture(service.context, other)
    with pytest.raises(RuntimeAuthorityError, match='bundle_outside_accepted_plan'):
        service.submit_unit(other)
    assert not runtime.pending_outbox()


@pytest.mark.parametrize('target', [Target.PYTHON, Target.C])
def test_actual_single_new_path_keeps_candidate_bytes_and_sdk_private_when_blocked(tmp_path, target):
    from test_delivery_bundle_store import pipeline_with_capture
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.contracts.targets import TargetLanguage
    vi, bundles, old_app, pipeline = pipeline_with_capture(tmp_path, (target,))
    original_sdk = pipeline.sdk
    runtime = RuntimeAuthorityStore.create(tmp_path / 'actual-runtime.db', RUNTIME_LIMITS)
    owner = HostEvidenceStore(bundles, LIMITS, EvidenceLimits(4096, 16 * 1024 * 1024), runtime_store=runtime)
    plan = old_app.bundle_plans[0]
    authority = owner.authority(make_run(), make_policy(target),
        replace(make_suite(), source_snapshot_id=plan.material.source_snapshot_id), PROFILES,
        execution_context=old_app.context)
    service = PublicationService(runtime, ((authority, plan),), tmp_path / 'actual-publication')
    try:
        app = compose_conversion(ai_runtime=old_app.model_runtime, publication_service=service)
        pipeline.bind_conversion_application(app)
        assert pipeline.sdk is not original_sdk and service.staging in pipeline.output_dir.parents
        result = pipeline.run_target(vi, TargetLanguage(target.value), pseudo='x = 1',
                                     subvi_info='', export_ir=False)
        assert result.errors == ['delivery_blocked'] and result.source_file == ''
        assert result.validation['c_files'] == [] and result.registration_facts == {}
        artifact = result.validation['artifacts'][target.value]
        assert artifact['source_file'] == '' and artifact['header_file'] == ''
        assert artifact['delivery']['status'] == 'blocked'
        assert 'source_binding_unproven' in artifact['delivery']['reasons']
        assert app.bundle_snapshots and service._captures
        observed = service.diagnostic_snapshot()['runtime_conversion']
        assert observed['current_qualification'] is False and observed['stages']
        assert [item['target'] for item in observed['targets']] == [target.value]
        assert not list(service.exports.iterdir()) and not runtime.pending_outbox()
        assert not original_sdk.converted_python and not original_sdk.converted_functions
        assert not (tmp_path / 'out').exists()
        with pytest.raises(PublicationError, match='legacy_host_execution_forbidden'):
            pipeline.run_target(vi, TargetLanguage(target.value), pseudo='x = 1',
                                subvi_info='', run_exec=True)
    finally:
        service.close()
        owner.close()
        runtime.close()
        bundles.close()


def test_candidate_sdk_merge_cannot_launder_code_into_legacy_exports(publication, tmp_path):
    from lv_trans.sdk.library import SDKLibrary
    from lv_trans.pipeline.convert_merge import merge_sdk_into_shared, seed_sdk_from_shared
    service = publication[0]
    candidate = service.private_sdk(SDKLibrary(helper_functions={'secret': 'unpublished code'}))
    copied = SDKLibrary()
    copied.merge(candidate)
    assert copied.publication_owner() is service
    outside = tmp_path / 'must-not-exist'
    for operation in (lambda: candidate.save(outside), lambda: copied.save(outside),
                      lambda: copied.write_bundle_files(outside)):
        with pytest.raises(PublicationError, match='candidate_write_outside_staging'):
            operation()
    with pytest.raises(PublicationError, match='published_sdk_members_unavailable'):
        merge_sdk_into_shared(candidate, outside)
    with pytest.raises(PublicationError, match='unqualified_shared_sdk_input'):
        seed_sdk_from_shared(candidate, outside)
    assert not outside.exists()


def test_durable_cancel_first_error_still_closes_other_owned_scope(publication):
    service, runtime, owner, frozen = publication
    other = ExecutionContext()
    lease = other.owner_resources.acquire(object(), lambda: False, other.scope)
    parent = CancellationScope()
    service.context.bind_cancellation(parent)
    child = parent.child()
    other.bind_cancellation(child)
    original = runtime._db
    failure = RuntimeError('first durable failure')
    class Proxy(DbProxy):
        @property
        def in_transaction(self):
            return self.db.in_transaction
    def fail(sql, params):
        if sql.startswith('UPDATE authority_state'):
            raise failure
    runtime._db = Proxy(original, fail)
    try:
        with pytest.raises(RuntimeError) as caught:
            parent.cancel()
        assert caught.value is failure
        assert child.event.is_set() and other.scope.event.is_set() and lease.close_requested
        with pytest.raises(RuntimeError) as repeated:
            parent.cancel()
        assert repeated.value is failure
    finally:
        runtime._db = original
        child.close()
        parent.close()


def test_directory_request_rejects_unaccepted_member_before_producer(publication, tmp_path):
    from types import SimpleNamespace
    from lv_trans.contracts.targets import TargetLanguage
    service = publication[0]
    accepted = tmp_path / 'fixture-main.vi'
    accepted.write_bytes(b'offline inert placeholder')
    # This phase fixture's accepted source is outside tmp_path, so an entirely
    # different directory must also fail without invoking any producer.
    (tmp_path / 'other.vi').write_bytes(b'offline inert placeholder')
    with pytest.raises(PublicationError, match='source_outside_publication_request'):
        service.validate_request(SimpleNamespace(kind='directory', paths=(tmp_path,)),
                                 (TargetLanguage.PYTHON,))
    assert not list(service.exports.iterdir())


def test_actual_artifact_facade_and_retryable_outbox_read_current_root(publication, tmp_path):
    from lv_trans.workbench.artifacts import ArtifactService
    from lv_trans.workbench.errors import WorkbenchError
    service, runtime, owner, frozen = publication
    qualify(publication)
    result = service.submit_unit(frozen[0])
    class NoBusinessArtifactIO:
        def execute(self, callback):
            raise AssertionError('root read cannot use legacy artifact table')
    artifacts = ArtifactService(NoBusinessArtifactIO(), publication_requests={})
    artifacts.bind_publication(service)
    source = next(item for item in artifacts.list_for_run(service.context.ledger.request_id)
                  if item.canonical_path == 'main.py')
    assert artifacts.preview(source.artifact_id).text == 'x = 1\n'
    assert artifacts.preview(source.artifact_id, max_bytes=2).text == 'x '
    with pytest.raises(WorkbenchError):
        artifacts.register(source.request_id, output_root=str(tmp_path),
                           backend_path=str(tmp_path / 'candidate.py'), target='python', kind='code')
    failure = RuntimeError('fixed UI projection failure')
    def fail(outbox_id, values):
        raise failure
    with pytest.raises(RuntimeError) as caught:
        service.publish_wakeups(fail)
    assert caught.value is failure and len(runtime.pending_outbox()) == 1
    delivered = []
    service.publish_wakeups(lambda key, values: delivered.append((key, values)))
    service.publish_wakeups(lambda key, values: delivered.append((key, values)))
    assert len(delivered) == 1 and not runtime.pending_outbox()
    assert service.read_member(result['publication_ref'], 'main.py') == b'x = 1\n'
    owner.revoke_provider('fixture-only-source', 'fixture withdrawal')
    assert not artifacts.list_for_run(source.request_id)
    with pytest.raises(WorkbenchError):
        artifacts.preview(source.artifact_id)


def test_desktop_aggregate_return_ignores_producer_claims(publication, monkeypatch):
    from lv_trans.desktop_tools import DesktopToolRegistry
    service = publication[0]
    registry = DesktopToolRegistry(publication_service=service, com_broker=object())
    monkeypatch.setattr(registry, '_execute_authorized_legacy',
                        lambda name, args: {'ok': True, 'generated_source': 'unpublished'})
    for name in ('convert_vi', 'convert_vi_folder', 'convert_vi_batch'):
        result = registry._execute_authorized(name, {'target': 'python'})
        assert not result['ok'] and result['generated_source'] == '' and not result['c_sources']
        assert 'unpublished' not in str(result)
    assert service.staging in registry.output_root.parents



@pytest.mark.parametrize('reply_lost', [False, True])
@pytest.mark.parametrize('qualified', [False, True])
def test_workbench_real_engine_registry_history_and_artifact_reads_use_root(
        publication, tmp_path, monkeypatch, qualified, reply_lost):
    from types import SimpleNamespace
    from lv_trans.agent.policy import AgentMode
    from lv_trans.workbench.production import WorkbenchToolRegistry
    from lv_trans.workbench.service import WorkbenchService
    from lv_trans.workbench.models import MessageRole, MessageKind
    from test_workbench_execution import FakeScheduler

    previous, runtime, owner, frozen = publication
    previous.close()
    scheduler = FakeScheduler()
    roots, tool_values = [], []
    workbench = None
    def factory(execution):
        bindings = tuple((owner.authority(make_run(run_id=execution.context.request_id),
            authority._policy, authority._suite, PROFILES,
            execution_context=execution.execution_context), plan)
            for authority, plan in previous._bindings)
        service = PublicationService(runtime, bindings, tmp_path / 'workbench-publication')
        roots.append(service)
        for item in frozen:
            service._record_capture(service.context, item)
        if qualified:
            qualify((service, runtime, owner, frozen))
        registry = WorkbenchToolRegistry(com_broker=object(),
            conversations=workbench.conversations, publication_service=service)
        def producer(name, args):
            if name == 'inspect_vi':
                return {'tool': name, 'ok': True, 'vi_path': 'fixture-main.vi',
                        'pseudo_code': 'controlled source representation'}
            for item in frozen:
                service.submit_unit(item)
            return {'ok': True, 'generated_source': 'UNPUBLISHED_CANDIDATE'}
        monkeypatch.setattr(registry, '_execute_authorized_legacy', producer)
        return service, registry

    from lv_trans.agent.contracts import RunMemoryUpdate
    update = RunMemoryUpdate('fixture-memory', 1, {'content': 'PRIVATE_MEMORY_CODE',
                                                'generated_source': 'PRIVATE_MEMORY_CODE'})
    class Client:
        memory_updates = (update,)
        def agent_stream(self, messages, stop, registry, *, on_tool, on_reasoning):
            root = roots[-1]
            assert 'OLD_UNVERIFIED_SOURCE' not in str(messages)
            on_reasoning('MODEL_PRIVATE_REASONING')
            on_tool('start', 'inspect_vi', {})
            inspected = registry._execute_authorized('inspect_vi', {'vi_path': 'fixture-main.vi'})
            on_tool('done', 'inspect_vi', inspected)
            assert not root.list_artifacts()
            on_tool('start', 'convert_vi', {})
            try:
                value = registry._execute_authorized('convert_vi', {'target': 'python'})
            except RuntimeError as error:
                assert reply_lost and error.args == ('UI committed reply lost',)
                assert runtime.pending_outbox()
                value = registry._execute_authorized('convert_vi', {'target': 'python'})
            tool_values.append(value)
            on_tool('done', 'convert_vi', value)
            yield 'MODEL_UNPUBLISHED_CODE'
        def cancel(self):
            return True

    workbench = WorkbenchService.open(tmp_path / 'isolated-workbench.db',
        launch_session='fixture-only-host', publication_factory=factory,
        client_factory=Client, scheduler_factory=lambda: scheduler)
    try:
        conversation = workbench.create_conversation()
        old = workbench.conversations.append_message(conversation.id, request_id='legacy',
            role=MessageRole.assistant, kind=MessageKind.message,
            body={'content': 'OLD_UNVERIFIED_SOURCE'})
        config = SimpleNamespace(vi_permission_mode='ask', approved_paths=(),
            approved_folders=(), agent_mode=AgentMode.AUTO)
        committed_append = workbench._committer.append_events
        lost = [False]
        def append_then_lose(*args, **kwargs):
            result = committed_append(*args, **kwargs)
            if (reply_lost and not lost[0] and any(
                    event.type == 'artifact.updated' for event in result)):
                lost[0] = True
                raise RuntimeError('UI committed reply lost')
            return result
        monkeypatch.setattr(workbench._committer, 'append_events', append_then_lose)
        run = workbench.engine.submit(conversation_id=conversation.id, idempotency_key='fixed',
            request_digest=H, messages=[{'role': 'assistant', 'content': 'OLD_UNVERIFIED_SOURCE'}],
            user_text='convert Python', run_configuration=config)
        root = roots[-1]
        diagnostics = workbench.get_run_diagnostics(conversation.id, run.request_id)
        assert diagnostics['availability'] == 'available'
        assert {unit['status'] for unit in diagnostics['units']} == {'pending'}
        foreign = workbench.create_conversation()
        from lv_trans.workbench.errors import WorkbenchError
        with pytest.raises(WorkbenchError):
            workbench.get_run_diagnostics(foreign.id, run.request_id)
        queued = workbench.get_run(conversation.id, run.request_id)
        session = workbench.open_run_stream(conversation.id, run.request_id,
                                            cursor=queued.last_sequence)
        try:
            ready = session.initial_frames()[0]
            assert ready.watermark == queued.last_sequence and ready.snapshot == queued.projection
        finally:
            session.close()
        assert scheduler.run_next()
        actual = workbench.get_run(conversation.id, run.request_id)
        assert actual.status == 'completed'
        assert root.report()['status'] == ('completed' if qualified else 'blocked')
        assert root.report()['delivery_status'] == ('published' if qualified else 'blocked')
        diagnostics = workbench.get_run_diagnostics(conversation.id, run.request_id)
        assert {unit['status'] for unit in diagnostics['units']} == ({'published'} if qualified else {'blocked'})
        assert diagnostics['conversation_id'] == conversation.id
        assert diagnostics['request_id'] == run.request_id
        from lv_trans.workbench.api.routes.runs import build
        route = next(route for route in build(SimpleNamespace(service=workbench)).routes
                     if route.path.endswith('/diagnostics'))
        from lv_trans.workbench.api.schemas import RunDiagnosticsResponse
        RunDiagnosticsResponse(**route.endpoint(conversation.id, run.request_id))
        assert tool_values and ('UNPUBLISHED_CANDIDATE' not in str(tool_values))
        events = workbench.get_run_events(conversation.id, run.request_id)
        assert 'MODEL_UNPUBLISHED_CODE' not in str(events)
        assert 'MODEL_PRIVATE_REASONING' not in str(events)
        inspect_id = next(event.payload['tool_call_id'] for event in events
                          if event.type == 'tool.started' and event.payload['tool_name'] == 'inspect_vi')
        assert any(event.type == 'tool.completed' and event.payload.get('tool_call_id') == inspect_id
                   and event.payload.get('ok') is True for event in events)
        convert_id = next(event.payload['tool_call_id'] for event in events
                          if event.type == 'tool.started' and event.payload['tool_name'] == 'convert_vi')
        assert any(event.type == ('tool.completed' if qualified else 'tool.failed')
                   and event.payload.get('tool_call_id') == convert_id for event in events)
        if qualified:
            assert any(event.type == 'tool.completed' and event.payload.get('tool_call_id') == convert_id
                       and event.payload.get('ok') is True for event in events)
        published_events = [event for event in events if event.type == 'artifact.updated']
        assert len(published_events) == (7 if qualified else 0)
        assert lost[0] is (qualified and reply_lost)
        records, unused_after, unused_before = workbench.list_message_page(
            conversation.id, latest=True)
        assert 'OLD_UNVERIFIED_SOURCE' not in str(records)
        assert 'MODEL_UNPUBLISHED_CODE' not in str(records)
        # Original historical fact remains unchanged in the repository.
        assert any(item.id == old.id and item.payload['content'] == 'OLD_UNVERIFIED_SOURCE'
                   for item in workbench.conversations.list_messages(conversation.id))
        artifacts = workbench.list_run_artifacts(conversation.id, run.request_id)
        assert bool(artifacts) is qualified
        assert not runtime.pending_outbox()
        if artifacts:
            code = next(item for item in artifacts if item.canonical_path == 'main.py')
            assert workbench.preview_artifact(conversation.id, run.request_id, code.artifact_id).text == 'x = 1\n'
            stable = workbench.get_run(conversation.id, run.request_id)
            owner.revoke_provider('fixture-only-source', 'fixture withdrawal')
            refreshed = workbench.get_run(conversation.id, run.request_id)
            assert refreshed.last_sequence == stable.last_sequence
            assert refreshed.projection == stable.projection
            session = workbench.open_run_stream(conversation.id, run.request_id,
                                                cursor=refreshed.last_sequence)
            try:
                assert session.initial_frames()[0].snapshot == refreshed.projection
            finally:
                session.close()
            assert not workbench.list_run_artifacts(conversation.id, run.request_id)
            assert {unit['status'] for unit in workbench.get_run_diagnostics(
                conversation.id, run.request_id)['units']} == {'blocked'}
            assert 'blocked' in str(workbench.list_message_page(conversation.id, latest=True))
        assert root._model_audit == [('reasoning', 'MODEL_PRIVATE_REASONING'),
                                     ('text', 'MODEL_UNPUBLISHED_CODE'), ('memory_update', update)]
        assert 'PRIVATE_MEMORY_CODE' not in str(workbench.conversations.list_messages(conversation.id))
    finally:
        workbench.close()
        for root in roots:
            root.close()


def test_live_diagnostics_bound_dependency_view_and_detached_data(publication):
    service, runtime, owner, frozen = publication
    before = runtime.checkpoint()
    data = service.diagnostic_snapshot(max_units=1, max_nodes=1, max_edges=0)
    assert data['availability'] == 'available'
    assert data['total_units'] == 2 and data['units_truncated']
    assert len(data['units']) == 1
    unit = data['units'][0]
    assert unit['status'] == 'pending' and not unit['reasons']
    assert len(unit['nodes']) == 1
    assert all(not node['requires'] for node in unit['nodes'])
    assert 'producer_path' not in str(data) and 'source_path' not in str(data)
    assert 'x = 1' not in str(data) and str(service.root) not in str(data)
    unit['nodes'].clear()
    assert service.diagnostic_snapshot()['units'][0]['nodes']
    assert runtime.checkpoint() == before


def test_live_diagnostics_closed_or_foreign_owner_never_reuses_success(publication):
    from lv_trans.workbench.artifacts import ArtifactService
    service, runtime, owner, frozen = publication
    artifacts = ArtifactService(object(), publication_requests={})
    artifacts.bind_publication(service)
    request = service.context.ledger.request_id
    qualify(publication)
    service.submit_unit(frozen[0])
    assert artifacts.run_diagnostics(request)['units'][0]['status'] == 'published'
    artifacts.publication_requests['foreign'] = service
    assert artifacts.run_diagnostics('foreign')['availability'] == 'unavailable'
    service.close()
    closed = artifacts.run_diagnostics(request)
    assert closed['availability'] == 'unavailable' and closed['units'] == []


def test_live_diagnostics_cancellation_preserves_observed_prior_commit(publication):
    service, runtime, owner, frozen = publication
    qualify(publication)
    service.submit_unit(frozen[0])
    service.context.cancel()
    data = service.diagnostic_snapshot()
    assert data['run_status'] == 'canceled'
    assert [unit['status'] for unit in data['units']] == ['published', 'pending']


@pytest.mark.parametrize('target', [Target.PYTHON, Target.C])
def test_actual_single_formal_cli_uses_root_projection_before_legacy_path_io(
        tmp_path, monkeypatch, capsys, target):
    from test_delivery_bundle_store import pipeline_with_capture
    from lv_trans.pipeline import single_vi
    from scripts import run_single_vi_pipeline
    vi, bundles, old_app, pipeline = pipeline_with_capture(tmp_path, (target,))
    runtime = RuntimeAuthorityStore.create(tmp_path / 'cli-runtime.db', RUNTIME_LIMITS)
    owner = HostEvidenceStore(bundles, LIMITS, EvidenceLimits(4096, 16 * 1024 * 1024), runtime_store=runtime)
    plan = old_app.bundle_plans[0]
    authority = owner.authority(make_run(), make_policy(target),
        replace(make_suite(), source_snapshot_id=plan.material.source_snapshot_id), PROFILES,
        execution_context=old_app.context)
    service = PublicationService(runtime, ((authority, plan),), tmp_path / 'cli-publication')
    run_target = pipeline.run_target
    def controlled_input(path, language, **kwargs):
        # Real compiler and Root projection; inert pseudo replaces real VI IO.
        return run_target(path, language, pseudo='x = 1', subvi_info='', **kwargs)
    monkeypatch.setattr(pipeline, 'run_target', controlled_input)
    monkeypatch.setattr(single_vi, 'SingleVIPipeline', lambda **kwargs: pipeline)
    try:
        argv = [str(vi), '--no-fixture', '-o', str(tmp_path / 'legacy-output')]
        if target is Target.C:
            argv.append('--emit-c')
        code = run_single_vi_pipeline.main(argv, publication_service=service,
                                           ai_runtime=old_app.model_runtime)
        text = capsys.readouterr().out
        assert code == 1 and 'blocked' in text and 'x = 1' not in text
        assert not (tmp_path / 'legacy-output').exists()
        assert not (tmp_path / 'out').exists() and service._captures
        assert service.report()['status'] == 'blocked'
    finally:
        service.close()
        owner.close()
        runtime.close()
        bundles.close()


def test_run_replay_quotes_and_drafts_cannot_reexpose_legacy_source(tmp_path, monkeypatch):
    from dataclasses import replace
    from lv_trans.workbench.service import WorkbenchService
    from lv_trans.workbench.runs import CreateRunInput
    from lv_trans.workbench.events import EventType
    from lv_trans.workbench.models import MessageKind, MessageRole
    from lv_trans.workbench.quotes import resolve_message_quote
    from test_workbench_execution import FakeScheduler
    service = WorkbenchService.open(tmp_path / 'history.db', launch_session='fixture',
        publication_factory=lambda execution: pytest.fail('read-only fixture must not execute'),
        client_factory=lambda: pytest.fail('read-only fixture must not call model'),
        scheduler_factory=FakeScheduler)
    try:
        conversation = service.create_conversation()
        created = service._committer.create_run(CreateRunInput(
            conversation_id=conversation.id, idempotency_key='old-key', request_digest=H,
            config_summary={}), user_text='old request')
        request_id = created.record.request_id
        service._committer.append_events(request_id, [(EventType.assistant_delta,
            {'text': 'OLD_UNVERIFIED_SOURCE'})], expected_conversation_id=conversation.id)
        old = service.conversations.append_message(conversation.id, request_id=request_id,
            role=MessageRole.assistant, kind=MessageKind.message,
            body={'content': 'OLD_UNVERIFIED_SOURCE'})
        quote = resolve_message_quote(service, conversation.id, old.id)
        assert 'OLD_UNVERIFIED_SOURCE' not in str(quote)
        user = service.conversations.append_message(conversation.id, request_id=request_id,
            role=MessageRole.user, kind=MessageKind.message, body={'content': 'keep user meaning',
            'quoted_message': {'source_message_id': old.id, 'role': 'assistant',
                               'content': 'OLD_UNVERIFIED_SOURCE', 'truncated': False}})
        state = service.get_conversation_state(conversation.id)
        service.save_conversation_state(conversation.id, state.revision, replace(state,
            draft_quote=user.payload['quoted_message']))
        assert 'OLD_UNVERIFIED_SOURCE' not in str(service.get_conversation_state(conversation.id))
        for value in (service.get_run(conversation.id, request_id),
                      service.get_run_by_idempotency_key(conversation.id, 'old-key'),
                      service.list_active_runs(conversation.id),
                      service.list_message_page(conversation.id, latest=True),
                      service.get_run_user_message(conversation.id, request_id)):
            assert 'OLD_UNVERIFIED_SOURCE' not in str(value)
        monkeypatch.setattr(service.run_application, 'submit', lambda *a, **k: service.runs.get_run(request_id))
        assert 'OLD_UNVERIFIED_SOURCE' not in str(service.send_message(conversation.id, 'replay'))
        assert service.conversations.get_message(conversation.id, old.id).payload['content'] == 'OLD_UNVERIFIED_SOURCE'
    finally:
        service.close()


def test_explicit_cli_model_policy_conflict_fails_before_any_model_or_path_io(publication):
    from types import SimpleNamespace
    service = publication[0]
    report = service.execute_cli_safely('combined',
        SimpleNamespace(no_ai=True), ai_runtime=SimpleNamespace(effective=True))
    assert report['delivery_status'] == 'blocked'
    assert report['operation_error'] == 'host_model_policy_conflict'
    assert not list(service.exports.iterdir())


def test_cli_failure_keeps_exception_privately_and_emits_no_internal_path(publication, monkeypatch):
    service = publication[0]
    failure = OSError(str(service.root / 'PRIVATE_PATH_SENTINEL'))
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr(service, 'execute_cli', fail)
    report = service.execute_cli_safely('single', object(), ai_runtime=object())
    assert report['operation_error'] == 'delivery_failed'
    assert 'PRIVATE_PATH_SENTINEL' not in str(report)
    assert service._model_audit[-1] == ('cli_failure', failure)


def test_retired_artifact_root_does_not_block_current_request(publication):
    from lv_trans.workbench.artifacts import ArtifactService
    service, runtime, owner, frozen = publication
    qualify(publication)
    service.submit_unit(frozen[0])
    artifact = next(item for item in service.list_artifacts() if item['member'] == 'main.py')
    class Retired:
        def artifact(self, artifact_id):
            raise PublicationError('publication_unavailable')
    facade = ArtifactService(None, publication_requests={
        'retired': Retired(), service.context.ledger.request_id: service})
    assert facade.preview(artifact['artifact_id']).text == 'x = 1\n'
    assert facade.preview(artifact['artifact_id'],
                          request_id=service.context.ledger.request_id).text == 'x = 1\n'


def test_neutral_core_publication_stream_refuses_free_model_exit(publication):
    from types import SimpleNamespace
    from lv_trans.agent.runtime import RuntimeCore
    from lv_trans.contracts.model import FrozenModelProfile
    from test_core_contracts import captured_config
    class Calls:
        def bind_context(self, value): pass
        def bind_scope(self, value): pass
        def cancel(self): pass
        def stream_turn(self, *args, **kwargs):
            pytest.fail('blocked public exit must not call a model')
    core = RuntimeCore(FrozenModelProfile(), run_configuration=captured_config(),
        model_calls=Calls(), child_factory=SimpleNamespace(create=lambda context: pytest.fail()),
        execution_context=publication[0].context)
    try:
        for stream in (core.stream([], threading.Event()),
                       core.agent_stream([], threading.Event(), None)):
            with pytest.raises(PublicationError, match='publication_chat_requires_workbench_projection'):
                list(stream)
    finally:
        core.close_scope()


def test_published_sdk_consumer_copies_only_current_bound_bytes(publication, tmp_path):
    import hashlib
    from lv_trans.delivery.contracts import BundleFile
    from lv_trans.sdk.library import SDKLibrary
    previous, runtime, owner, frozen = publication
    original = owner._bundles.read(frozen[0], LIMITS)
    payloads = dict(original.members)
    sdk_members = {'sdk/__init__.py': b'"""fixture SDK"""\n',
                   'sdk/enums.py': b'pass\n', 'sdk/dataclasses.py': b'pass\n',
                   'sdk/helpers.py': b'def published(): return 1\n'}
    template = next(item for item in frozen[0].candidate.files if item.role is FileRole.HELPER)
    entries = list(frozen[0].candidate.files)
    for name, data in sdk_members.items():
        payloads[name] = data
        entries.append(replace(template, relative_path=name, size=len(data),
                               sha256=hashlib.sha256(data).hexdigest()))
    dependencies = replace(original.dependencies, nodes=tuple(
        replace(node, files=node.files + tuple(sdk_members)) if node.node_id == 'root' else node
        for node in original.dependencies.nodes))
    snapshot = owner._bundles.freeze(replace(frozen[0].candidate, files=tuple(entries)),
                                    payloads, dependencies, LIMITS)
    old_authority, old_plan = previous._bindings[0]
    plan = replace(old_plan, dependencies=dependencies, auxiliary=tuple((item, payloads[item.relative_path])
        for item in entries if item.role in (FileRole.HELPER, FileRole.DEPENDENCY)))
    context = ExecutionContext()
    authority = owner.authority(make_run(run_id='sdk-fixture-only'),
        old_authority._policy, old_authority._suite, PROFILES, execution_context=context)
    service = PublicationService(runtime, ((authority, plan),), tmp_path / 'sdk-publication')
    try:
        service._record_capture(context, snapshot)
        qualify((service, runtime, owner, (snapshot,)))
        result = service.submit_unit(snapshot)
        assert result['status'] == 'published'
        destination = SDKLibrary(helper_functions={'untrusted': 'must not export'}).write_python_bundle(
            tmp_path / 'legacy-sdk-output', publication_service=service)
        assert service.exports in destination.parents
        assert not (tmp_path / 'legacy-sdk-output').exists()
        for name, data in sdk_members.items():
            assert (destination / name.split('/')[-1]).read_bytes() == data
        owner.revoke_provider('fixture-only-source', 'fixture withdrawal')
        with pytest.raises(RuntimeAuthorityError, match='publication_current_gate_blocked'):
            service.export_sdk()
    finally:
        service.close()


@pytest.mark.parametrize('publication_mode', [False, True])
def test_actual_router_quote_draft_history_and_idempotent_reads_without_socket(tmp_path, publication_mode):
    from types import SimpleNamespace
    from lv_trans.workbench.api.routes import conversations, runs
    from lv_trans.workbench.api.schemas import DraftUpdateRequest
    from lv_trans.workbench.events import EventType
    from lv_trans.workbench.models import CreateRunInput, MessageRole, MessageKind
    from lv_trans.workbench.service import WorkbenchService
    from test_workbench_execution import FakeScheduler
    service = WorkbenchService.open(tmp_path / 'router.db', launch_session='fixture',
        publication_factory=(lambda execution: pytest.fail('read fixture must not run')) if publication_mode else None,
        scheduler_factory=FakeScheduler)
    try:
        conversation = service.create_conversation()
        created = service._committer.create_run(CreateRunInput(
            conversation_id=conversation.id, idempotency_key='router-old', request_digest=H, config_summary={}),
            user_text='keep user meaning')
        request_id = created.record.request_id
        service._committer.append_events(request_id, [
            (EventType.assistant_delta, {'text': 'UNVERIFIED_SENTINEL'}),
            (EventType.tool_started, {'tool_call_id': 'old-tool', 'tool_name': 'convert_vi'}),
            (EventType.tool_failed, {'tool_call_id': 'old-tool', 'error': 'UNVERIFIED_SENTINEL'})],
            expected_conversation_id=conversation.id)
        message = service.conversations.append_message(conversation.id, request_id=request_id,
            role=MessageRole.assistant, kind=MessageKind.message, body={'content': 'UNVERIFIED_SENTINEL'})
        state = SimpleNamespace(service=service)
        conv_router, run_router = conversations.build(state), runs.build(state)
        def route(router, name):
            return next(item.endpoint for item in router.routes if item.name == name)
        revision = service.get_conversation_state(conversation.id).revision
        route(conv_router, 'update_draft')(conversation.id, DraftUpdateRequest(
            text='draft', expected_revision=revision, quote_message_id=message.id))
        values = [
            route(conv_router, 'get_conversation')(conversation.id),
            route(conv_router, 'list_messages')(conversation.id, after_ordinal=None,
                before_ordinal=None, latest=True, limit=200),
            route(run_router, 'get_run')(conversation.id, request_id),
            route(run_router, 'get_run_by_idempotency_key')(conversation.id, 'router-old')]
        assert all(('UNVERIFIED_SENTINEL' not in str(value)) is publication_mode for value in values)
        service._committer.append_events(request_id, [(EventType.run_terminal,
            {'status': 'failed', 'error': 'UNVERIFIED_SENTINEL'})], expected_conversation_id=conversation.id)
        terminal = route(run_router, 'get_run')(conversation.id, request_id)
        assert ('UNVERIFIED_SENTINEL' not in str(terminal)) is publication_mode
        assert service.conversations.get_message(conversation.id, message.id).payload['content'] == 'UNVERIFIED_SENTINEL'
    finally:
        service.close()


def test_acknowledged_withdrawn_unit_does_not_block_another_qualified_notification(publication):
    service, runtime, owner, frozen = publication
    qualify(publication)
    first = service.submit_unit(frozen[0])
    delivered = []
    service.publish_wakeups(lambda key, items: delivered.append((key, items)))
    commit = runtime.request_publications(service._authority)[0]
    owner.revoke_record(commit['record_ref'], 'fixture withdrawal only A')
    second = service.submit_unit(frozen[1])
    service.publish_wakeups(lambda key, items: delivered.append((key, items)))
    assert len(delivered) == 2 and not runtime.pending_outbox()
    assert {item['target'] for item in delivered[1][1]} == {'c'}
    assert service.read_member(second['publication_ref'], 'main.h') == b'int main(void);\n'
    with pytest.raises(RuntimeAuthorityError, match='publication_current_gate_blocked'):
        service.read_member(first['publication_ref'], 'main.py')


def test_shutdown_durable_failure_still_closes_other_owned_runs_and_scheduler(
        publication, tmp_path):
    from types import SimpleNamespace
    from lv_trans.agent.policy import AgentMode
    from lv_trans.workbench.production import WorkbenchToolRegistry
    from lv_trans.workbench.service import WorkbenchService
    from test_workbench_execution import FakeScheduler
    previous, runtime, owner, frozen = publication
    previous.close()
    scheduler, roots, clients = FakeScheduler(), [], []
    workbench = None
    class Client:
        def __init__(self):
            self.cancels = 0
            clients.append(self)
        def cancel(self):
            self.cancels += 1
    def factory(execution):
        bindings = tuple((owner.authority(make_run(run_id=execution.context.request_id),
            authority._policy, authority._suite, PROFILES,
            execution_context=execution.execution_context), plan)
            for authority, plan in previous._bindings)
        root = PublicationService(runtime, bindings, tmp_path / ('shutdown-' + str(len(roots))))
        roots.append(root)
        return root, WorkbenchToolRegistry(com_broker=object(),
            conversations=workbench.conversations, publication_service=root)
    workbench = WorkbenchService.open(tmp_path / 'shutdown.db', launch_session='fixture',
        publication_factory=factory, client_factory=Client, scheduler_factory=lambda: scheduler)
    leases, requests = [], []
    original = runtime._db
    failure = RuntimeError('fixed first shutdown durable failure')
    class Proxy(DbProxy):
        @property
        def in_transaction(self):
            return self.db.in_transaction
    def fail(sql, params):
        if sql.startswith('UPDATE authority_state'):
            raise failure
    try:
        conversation = workbench.create_conversation()
        config = SimpleNamespace(vi_permission_mode='ask', approved_paths=(),
                                 approved_folders=(), agent_mode=AgentMode.AUTO)
        for key in ('one', 'two'):
            conversation = workbench.create_conversation(key)
            record = workbench.engine.submit(conversation_id=conversation.id,
                idempotency_key=key, request_digest=H, messages=[], run_configuration=config)
            requests.append(record)
            context = workbench.get_execution(record.request_id).execution_context
            leases.append(context.owner_resources.acquire(object(), lambda: False, context.scope))
        runtime._db = Proxy(original, fail)
        with pytest.raises(RuntimeError) as caught:
            workbench.engine.shutdown(wait_timeout=0)
        assert caught.value is failure and scheduler._closed
        assert all(root.context.scope.event.is_set() for root in roots)
        assert all(lease.close_requested for lease in leases)
        assert [client.cancels for client in clients] == [1, 1]
        assert not workbench.engine.active_request_ids()
        assert workbench.engine._last_shutdown_summary.canceled == ()
        assert set(workbench.engine._last_shutdown_summary.stuck) == {item.request_id for item in requests}
        for item in requests:
            assert workbench.runs.get_run(item.request_id).status == 'canceling'
            with pytest.raises((PublicationError, RuntimeAuthorityError)):
                workbench.engine.cancel(conversation_id=item.conversation_id, request_id=item.request_id)
    finally:
        runtime._db = original
        workbench.close()
        for root in roots:
            root.close()


@pytest.mark.parametrize('kind', ['batch', 'topology', 'combined'])
@pytest.mark.parametrize('target', [Target.PYTHON, Target.C])
def test_actual_remaining_producers_keep_unqualified_code_private(tmp_path, monkeypatch, kind, target):
    from types import SimpleNamespace
    from test_delivery_bundle_store import pipeline_with_capture
    from lv_trans.bridge.agent import ConversionResult, LvTransAgent
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.graph.project_scanner import ProjectScanner
    from lv_trans.batch.orchestrator import BatchConverter
    from lv_trans.pipeline.batch import BatchPipeline
    from lv_trans.pipeline.topology_convert import TopologyConverter
    vi, bundles, old_app, unused = pipeline_with_capture(tmp_path, (target,))
    runtime = RuntimeAuthorityStore.create(tmp_path / 'producer-runtime.db', RUNTIME_LIMITS)
    owner = HostEvidenceStore(bundles, LIMITS, EvidenceLimits(4096, 16 * 1024 * 1024), runtime_store=runtime)
    plan = old_app.bundle_plans[0]
    authority = owner.authority(make_run(), make_policy(target),
        replace(make_suite(), source_snapshot_id=plan.material.source_snapshot_id), PROFILES,
        execution_context=old_app.context)
    service = PublicationService(runtime, ((authority, plan),), tmp_path / 'producer-publication')
    pseudo = ('from viscriptpy import *\nVI=vi.VI("main.vi")\nmain_diagram=VI.diagram\n'
              'ter_1=ctl_Input.t+1\nter_1.connectTo(ctl_Output.t)\n')
    subvi = 'Inputs:\n  Input (Double)\nOutputs:\n  Output (Double)\n'
    trap_calls = []
    def forbidden_extract(*args, **kwargs):
        trap_calls.append('physical_extract')
        raise AssertionError('No physical VI extraction in an offline consumer fixture')
    monkeypatch.setattr(LvTransAgent, 'extract', forbidden_extract)
    agent = SimpleNamespace(client=None, extract=lambda task:
        ConversionResult(str(vi), target.value, pseudo, subvi))
    application = compose_conversion(ai_runtime=old_app.model_runtime, publication_service=service)
    try:
        if kind == 'batch':
            producer = BatchConverter(agent=agent, ai_runtime=old_app.model_runtime)
            producer.bind_conversion_application(application)
            result = producer.convert_folder(tmp_path, TargetLanguage(target.value), tmp_path / 'legacy-out')
        elif kind == 'topology':
            producer = TopologyConverter(output_dir=tmp_path / 'legacy-out', ai_runtime=old_app.model_runtime)
            producer.bind_conversion_application(application)
            graph = ProjectScanner().scan(tmp_path, {str(vi): pseudo})
            result = producer.convert_target(graph, {str(vi): pseudo},
                subvi_cache={str(vi): subvi}, target=TargetLanguage(target.value), use_fixture=False)
        else:
            from lv_trans.batch.freshness import make_extraction_record
            from lv_trans.output_layout import extract_record_path
            import json
            producer = BatchPipeline(tmp_path / 'legacy-out', agent=agent, ai_runtime=old_app.model_runtime)
            producer.bind_conversion_application(application)
            record = extract_record_path(producer.output_dir, vi)
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(json.dumps(make_extraction_record(vi, pseudo, subvi)), encoding='utf8')
            result = producer.run(tmp_path, target=target.value)
        assert not trap_calls and not (tmp_path / 'legacy-out').exists()
        assert not list(service.exports.iterdir()) and not runtime.pending_outbox()
        view = service.public_result('convert_vi', target=target.value, producer_paths=(vi,))
        assert not view['ok'] and view['generated_source'] == '' and not view['c_sources']
        assert service.report()['delivery_status'] == 'blocked'
        assert 'source_file' not in str(service.report())
        observed = service.diagnostic_snapshot()['runtime_conversion']
        assert observed is not None and observed['current_qualification'] is False
        assert [item['target'] for item in observed['targets']] == [target.value]
    finally:
        service.close()
        owner.close()
        runtime.close()
        bundles.close()


@pytest.mark.parametrize('child_threaded', [False, True])
def test_actual_compatible_agent_client_in_workbench_cannot_publish_free_model_text(
        publication, tmp_path, monkeypatch, child_threaded):
    from types import SimpleNamespace
    from lv_trans.composition import agent as module
    from lv_trans.llm.model_settings import ModelSettings
    from lv_trans.workbench.production import WorkbenchToolRegistry
    from lv_trans.workbench.service import WorkbenchService
    from test_core_contracts import captured_config
    from test_workbench_execution import FakeScheduler
    previous, runtime, owner, frozen = publication
    previous.close()
    roots = []
    workbench = None
    scheduler = FakeScheduler()
    child_results, children = [], []
    class Calls:
        def __init__(self, settings, configuration):
            self.configuration = configuration
            self.transport = SimpleNamespace(gateway=SimpleNamespace(
                bind_execution_context=lambda context: None))
        def bind_context(self, value): self.preparer = value
        def bind_scope(self, value): self.scope = value
        def cancel(self): pass
        def stream_turn(self, *args, **kwargs):
            if self.owner.run_configuration.phase == 'analysis':
                yield 'PRIVATE_CHILD_ANALYSIS'
                return dict(role='assistant', content='PRIVATE_CHILD_ANALYSIS', finish_reason='stop')
            if child_threaded:
                from lv_trans.contracts.model import FrozenModelProfile
                child = self.owner._new_child_client(FrozenModelProfile())
                child.model_calls.owner = child
                children.append(child)
                errors = []
                def analyze():
                    try:
                        child_results.append(''.join(child.stream(
                            [{'role': 'user', 'content': 'controlled internal analysis'}], threading.Event())))
                    except BaseException as error:
                        errors.append(error)
                worker = threading.Thread(target=analyze)
                try:
                    worker.start()
                    worker.join(5)
                    assert not worker.is_alive() and not errors
                finally:
                    child.close_scope()
            if kwargs.get('on_reasoning'):
                kwargs['on_reasoning']('PRIVATE_MODEL_REASONING')
            if kwargs.get('emit_content', True):
                yield 'PRIVATE_MODEL_CODE'
            return dict(role='assistant', content='PRIVATE_MODEL_CODE', finish_reason='stop')
    monkeypatch.setattr(module, 'ProviderModelCalls', Calls)
    configuration = captured_config()
    def factory(execution):
        bindings = tuple((owner.authority(make_run(run_id=execution.context.request_id),
            authority._policy, authority._suite, PROFILES,
            execution_context=execution.execution_context), plan)
            for authority, plan in previous._bindings)
        root = PublicationService(runtime, bindings, tmp_path / 'actual-client-publication')
        roots.append(root)
        return root, WorkbenchToolRegistry(com_broker=object(), conversations=workbench.conversations,
                                          publication_service=root)
    def client():
        value = module.AgentRuntime(ModelSettings(), run_configuration=configuration,
                                    execution_context=roots[-1].context)
        value.model_calls.owner = value
        return value
    workbench = WorkbenchService.open(tmp_path / 'actual-client.db', launch_session='fixture',
        publication_factory=factory, client_factory=client, scheduler_factory=lambda: scheduler)
    try:
        conversation = workbench.create_conversation()
        record = workbench.engine.submit(conversation_id=conversation.id, idempotency_key='model',
            request_digest=H, messages=[{'role': 'user', 'content': 'hello'}],
            run_configuration=configuration)
        scheduler.run_next()
        assert workbench.runs.get_run(record.request_id).status == 'completed', [
            (kind, repr(value)) for kind, value in roots[0]._model_audit
            if isinstance(value, BaseException)]
        events = workbench.get_run_events(conversation.id, record.request_id)
        assert 'PRIVATE_MODEL_CODE' not in str(events) and 'PRIVATE_MODEL_REASONING' not in str(events)
        assert 'PRIVATE_CHILD_ANALYSIS' not in str(events)
        assert child_results == (['PRIVATE_CHILD_ANALYSIS'] if child_threaded else [])
        for child in children:
            with pytest.raises(PublicationError, match='publication_chat_requires_workbench_projection'):
                list(child.stream([], threading.Event()))
        assert roots[0].report()['status'] == 'blocked'
        assert any(kind == 'text' and 'PRIVATE_MODEL_CODE' in value
                   for kind, value in roots[0]._model_audit)
    finally:
        workbench.close()
        for root in roots:
            root.close()


def test_current_tool_failure_or_no_attempt_cannot_borrow_a_prior_publication(publication, monkeypatch):
    from lv_trans.desktop_tools import DesktopToolRegistry
    service, runtime, owner, frozen = publication
    qualify(publication)
    committed = service.submit_unit(frozen[0])
    registry = DesktopToolRegistry(publication_service=service, com_broker=object())
    monkeypatch.setattr(registry, '_execute_authorized_legacy', lambda name, args: {'ok': True})
    result = registry._execute_authorized('convert_vi', {'vi_path': 'fixture-main.vi', 'target': 'python'})
    assert not result['ok'] and not result['generated_source'] and not result['c_sources']
    def fail_after_actual_read(name, args):
        assert service.submit_unit(frozen[0])['status'] == 'published'
        return {'ok': False, 'errors': ['controlled operation failure']}
    monkeypatch.setattr(registry, '_execute_authorized_legacy', fail_after_actual_read)
    result = registry._execute_authorized('convert_vi', {'vi_path': 'fixture-main.vi', 'target': 'python'})
    assert not result['ok'] and not result['generated_source']
    assert service.read_member(committed['publication_ref'], 'main.py') == b'x = 1\n'


def test_closing_publication_fences_prepared_units_and_never_enables_legacy_exit(publication):
    service, runtime, owner, frozen = publication
    qualify(publication)
    authority, plan = service._bindings[0]
    capture = service._record_capture(service.context, frozen[0])
    info = runtime.request_info(authority)
    prepared = runtime.prepare_request_unit(authority, plan, frozen[0], capture,
                                            expected_revision=info['revision'])
    service.close()
    assert service._close_outcome == 'blocked'
    assert service.context.ledger._publication is service
    assert not service.model_projection_active()
    with pytest.raises(AdmissionRejected):
        service.context.scope.epoch()
    info = runtime.request_info(authority)
    with pytest.raises((RuntimeAuthorityError, AdmissionRejected)):
        runtime.commit_request_unit(authority, prepared, expected_revision=info['revision'],
                                    idempotency_key='after-close')
    assert not runtime.pending_outbox()
    service.close()


def test_candidate_sdk_merge_preflight_failure_does_not_adopt_owner(publication):
    from dataclasses import asdict
    from lv_trans.sdk.library import SDKLibrary
    from lv_trans.sdk.merge import SDKMergeError
    service = publication[0]
    incoming = service.private_sdk(SDKLibrary(enums={"Mode": {"A": 9}},
                                   helper_functions={"h": "def helper():\n    return eval('Mode.A')\n"}))
    destination = SDKLibrary(enums={"Mode": {"A": 0}})
    before = asdict(destination)
    with pytest.raises(SDKMergeError, match="dynamic_sdk_binding"):
        destination.merge(incoming)
    assert destination.publication_owner() is None
    assert asdict(destination) == before
    assert incoming.publication_owner() is service


def test_candidate_sdk_merge_owner_adoption_failure_restores_original_state(publication, monkeypatch):
    from dataclasses import asdict
    from lv_trans.sdk.library import SDKLibrary
    service = publication[0]
    incoming = service.private_sdk(SDKLibrary(helper_functions={"h": "def helper():\n    return 1\n"}))
    destination = SDKLibrary(enums={"Mode": {"A": 0}})
    before = asdict(destination)
    original = SDKLibrary.bind_publication_candidate
    sentinel = KeyboardInterrupt("controlled owner adoption interruption")
    def bind_then_fail(sdk, owner):
        original(sdk, owner)
        if sdk is destination:
            raise sentinel
    monkeypatch.setattr(SDKLibrary, "bind_publication_candidate", bind_then_fail)
    with pytest.raises(KeyboardInterrupt) as caught:
        destination.merge(incoming)
    assert caught.value is sentinel
    assert destination.publication_owner() is None
    assert asdict(destination) == before
    assert incoming.publication_owner() is service


def test_runtime_dependency_observation_uses_actual_host_schedule(publication):
    from pathlib import Path
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.graph.plan import NodeKey, adapt_dependency_graph
    from lv_trans.graph.dependency import DependencyGraph
    from lv_trans.graph.discovery import ViIndex
    service, runtime, owner, frozen = publication
    path = Path('fixture-main.vi').resolve()
    key = str(path).lower()
    node = NodeKey(key, 'batch-fixture')
    plan = adapt_dependency_graph(DependencyGraph({key: ['missing.vi']}),
        ViIndex(path.parent, by_path={key: path}), {key: node}, roots=[node])
    from lv_trans.ai.client import AiClient, AiConfig
    app = compose_conversion(publication_service=service, use_ai=False,
        ai_client=AiClient(AiConfig(enabled=False)))
    calls = []
    with service.producing(app.context):
        app.execute_dependency_plan(plan, lambda component: calls.append(component.members))
    snapshot = service.diagnostic_snapshot()
    observed = snapshot['runtime_dependency']
    assert calls == [(node,)]
    assert observed['origin'] == 'legacy_dependency' and observed['verification'] == 'unverified'
    assert observed['basis'] == 'observed_execution_plan' and observed['observation_count'] == 1
    assert observed['frontier'][0]['reason'] == 'unresolved_dependency'
    assert observed['frontier'][0]['label'] == 'missing.vi'
    assert observed['nodes'][0]['label'] == 'fixture-main.vi'
    assert all('/' not in item['label'] and '\\' not in item['label'] for item in observed['nodes'])
    assert not snapshot['assessment_history']
    limited = service.diagnostic_snapshot(max_nodes=0, max_edges=0)['runtime_dependency']
    assert not limited['nodes'] and limited['dependencies_truncated']
    observed['nodes'].clear()
    assert service.diagnostic_snapshot()['runtime_dependency']['nodes']
    before = service.diagnostic_snapshot()['runtime_dependency']
    service.context.cancel()
    with pytest.raises(AdmissionRejected):
        with service.producing(app.context):
            app.execute_dependency_plan(plan, lambda component: calls.append('late'))
    assert service.diagnostic_snapshot()['runtime_dependency'] == before
    assert calls == [(node,)]


@pytest.mark.parametrize('failure', [False, True])
def test_conversion_observation_uses_actual_host_outcome_without_qualification(publication, failure):
    from pathlib import Path
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.pipeline.single_vi import SingleVIResult
    from lv_trans.workbench.api.schemas import RunDiagnosticsResponse
    service = publication[0]
    app = compose_conversion(publication_service=service, use_ai=False,
        ai_client=AiClient(AiConfig(enabled=False)))
    path = Path('fixture-main.vi').resolve()
    def produce(targets):
        def codegen():
            if failure:
                raise ValueError('private producer failure')
            return SingleVIResult(str(path), 'fixture-main', validation={'artifacts': {'python': {
                'target': 'python', 'syntax': 'passed', 'compile': 'not_run',
                'runtime': 'not_run', 'behavior': 'not_run', 'status': 'succeeded'}}})
        return app.attempt('codegen', codegen)
    if failure:
        with pytest.raises(ValueError, match='private producer failure'):
            app.run('single', [path], (TargetLanguage.PYTHON,), {}, produce)
    else:
        app.run('single', [path], (TargetLanguage.PYTHON,), {}, produce)
    data = service.diagnostic_snapshot()
    observed = data['runtime_conversion']
    assert observed['basis'] == 'observed_producer' and observed['current_qualification'] is False
    assert observed['label'] == 'fixture-main.vi' and observed['source_kind'] == 'single'
    assert observed['stages'] == [dict(stage='codegen', status='failed' if failure else 'success', attempts=1)]
    assert observed['total_stages'] == 1 and observed['stages_truncated'] is False
    assert observed['targets'][0]['status'] == ('unknown' if failure else 'success')
    assert observed['targets'][0]['checks'] == ([] if failure else [
        dict(kind='syntax', state='passed'), dict(kind='execute', state='not_run'),
        dict(kind='compile', state='not_run'), dict(kind='equivalence', state='not_run')])
    assert not service.list_artifacts()
    assert 'private producer failure' not in str(observed)
    assert '/' not in observed['label'] and '\\' not in observed['label']
    assert set(observed) == {'basis', 'current_qualification', 'label', 'source_kind', 'source_count',
                             'scope_cancelled', 'targets', 'stages', 'total_stages', 'stages_truncated'}
    RunDiagnosticsResponse(conversation_id='conversation', request_id=app.context.ledger.request_id, **data)
    observed['stages'].clear()
    assert service.diagnostic_snapshot()['runtime_conversion']['stages']


@pytest.mark.parametrize('publication', [40], indirect=True)
def test_conversion_observation_bounds_stages_and_does_not_keep_previous_checks(publication):
    from pathlib import Path
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.pipeline.single_vi import SingleVIResult
    service = publication[0]
    app = compose_conversion(publication_service=service, use_ai=False,
        ai_client=AiClient(AiConfig(enabled=False)))
    path = Path('fixture-main.vi').resolve()
    def produce(targets):
        for _ in range(35):
            app.attempt('semantic', lambda: None)
        return SingleVIResult(str(path), 'fixture-main')
    app.run('single', [path], (TargetLanguage.PYTHON,), {}, produce)
    previous = service.diagnostic_snapshot()['runtime_conversion']
    assert previous['total_stages'] == 35 and len(previous['stages']) == 32
    assert previous['stages_truncated'] and previous['targets'][0]['checks']
    def fail(targets):
        raise ValueError('before any stage')
    with pytest.raises(ValueError):
        app.run('single', [path], (TargetLanguage.PYTHON,), {}, fail)
    observed = service.diagnostic_snapshot()['runtime_conversion']
    assert observed['stages'] == [] and observed['targets'][0]['checks'] == []
    with pytest.raises(PublicationError, match='conversion_observation_owner_required'):
        service._record_conversion_observation(app.context, app.last_request, (), None)
    assert service.diagnostic_snapshot()['runtime_conversion'] == observed


@pytest.mark.parametrize('failure', [False, True])
def test_conversion_observation_failure_preserves_producer_result_or_exception(publication, monkeypatch, failure):
    from pathlib import Path
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.pipeline.single_vi import SingleVIResult
    service = publication[0]
    app = compose_conversion(publication_service=service, use_ai=False,
        ai_client=AiClient(AiConfig(enabled=False)))
    sentinel = KeyboardInterrupt('original producer interruption')
    args = ('single', [Path('fixture-main.vi')], (TargetLanguage.PYTHON,), {})
    app.run(*args, lambda targets: SingleVIResult('fixture-main.vi', 'fixture-main'))
    assert service.diagnostic_snapshot()['runtime_conversion'] is not None
    original_live = service._live
    armed = [False]
    def live():
        if armed[0]:
            armed[0] = False
            raise RuntimeError('diagnostic failure')
        return original_live()
    monkeypatch.setattr(service, '_live', live)
    def produce(targets):
        armed[0] = True
        if failure:
            raise sentinel
        return SingleVIResult('fixture-main.vi', 'fixture-main')
    if failure:
        with pytest.raises(KeyboardInterrupt) as caught:
            app.run(*args, produce)
        assert caught.value is sentinel
    else:
        result = app.run(*args, produce)
        assert result.vi_name == 'fixture-main'
    assert service.diagnostic_snapshot()['runtime_conversion'] is None
    app.run(*args, lambda targets: SingleVIResult('fixture-main.vi', 'fixture-main'))
    assert service.diagnostic_snapshot()['runtime_conversion'] is not None


def test_conversion_observation_does_not_replay_request_after_acceptance_exception(publication, monkeypatch):
    from pathlib import Path
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.configuration import ConfigurationService
    from lv_trans.pipeline.single_vi import SingleVIResult
    service = publication[0]
    app = compose_conversion(publication_service=service, use_ai=False,
        ai_client=AiClient(AiConfig(enabled=False)))
    args = ('single', [Path('fixture-main.vi')], (TargetLanguage.PYTHON,), {})
    app.run(*args, lambda targets: SingleVIResult('fixture-main.vi', 'fixture-main'))
    previous = service.diagnostic_snapshot()['runtime_conversion']
    calls = []
    monkeypatch.setattr(service, '_record_conversion_observation', lambda *a, **k: calls.append(a))
    sentinel = RuntimeError('capture failed before acceptance')
    def capture(options):
        raise sentinel
    monkeypatch.setattr(ConfigurationService, 'capture_options', capture)
    with pytest.raises(RuntimeError) as caught:
        app.run(*args, lambda targets: pytest.fail('producer must not run'))
    assert caught.value is sentinel and calls == []
    assert app.last_request is None and app.last_outcome is None
    assert service.diagnostic_snapshot()['runtime_conversion'] == previous


def test_conversion_observation_records_cancellation_without_target_success(publication):
    from pathlib import Path
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.contracts.targets import TargetLanguage
    service = publication[0]
    app = compose_conversion(publication_service=service, use_ai=False,
        ai_client=AiClient(AiConfig(enabled=False)))
    def produce(targets):
        return app.attempt('semantic', lambda: app.context.cancel())
    with pytest.raises(AdmissionRejected):
        app.run('single', [Path('fixture-main.vi')], (TargetLanguage.PYTHON,), {}, produce)
    observed = service.diagnostic_snapshot()['runtime_conversion']
    assert observed['scope_cancelled'] and observed['stages'][0]['status'] == 'cancelled'
    assert observed['targets'][0]['status'] == 'unknown' and not observed['targets'][0]['checks']


def test_runtime_dependency_observation_rejects_unowned_and_invalid_plan(publication):
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.graph.plan import NodeKey, build_dependency_plan, PlanInputError
    service = publication[0]
    from lv_trans.ai.client import AiClient, AiConfig
    app = compose_conversion(publication_service=service, use_ai=False,
        ai_client=AiClient(AiConfig(enabled=False)))
    outside = NodeKey('not-accepted.vi', 'fixture')
    plan = build_dependency_plan([outside], [], roots=[outside])
    calls = []
    with service.producing(app.context):
        with pytest.raises(PublicationError, match='dependency_plan_outside_request'):
            app.execute_dependency_plan(plan, lambda component: calls.append(component))
    assert not calls and service.diagnostic_snapshot()['runtime_dependency'] is None
    with service.producing(app.context):
        with pytest.raises(PlanInputError):
            app.execute_dependency_plan(replace(plan, layers=()), lambda component: calls.append(component))
    assert not calls


def test_assessment_history_reads_persisted_observations_without_current_grant(publication):
    from lv_trans.workbench.api.schemas import RunDiagnosticsResponse
    service, runtime, owner, frozen = publication
    authority = service._bindings[0][0]
    authority.assess_candidate(frozen[0])
    before = runtime.checkpoint()
    snapshot = service.diagnostic_snapshot()
    assert runtime.checkpoint() == before
    history = snapshot['assessment_history']
    assert len(history) == 1 and history[0]['status'] == 'blocked'
    assert history[0]['target'] == 'python' and 'source_binding_unproven' in history[0]['reasons']
    assert history[0]['basis'] == 'persisted_assessment' and history[0]['current_qualification'] is False
    snapshot['conversation_id'] = 'fixture'; snapshot['request_id'] = service.context.ledger.request_id
    RunDiagnosticsResponse(**snapshot)
    writers = qualify(publication)
    authority.assess_candidate(frozen[0])
    owner.revoke_provider('fixture-only-runner', 'controlled revoke')
    latest = service.diagnostic_snapshot()['assessment_history']
    assert [item['status'] for item in latest] == ['allowed', 'blocked']
    assert all(item['current_qualification'] is False for item in latest)
    assert not service.list_artifacts()


def test_assessment_history_filters_same_run_foreign_component_before_limit(publication):
    service, runtime, owner, frozen = publication
    authority = service._bindings[0][0]
    authority.assess_candidate(frozen[0])
    snapshot = service.bundle_store.read(frozen[0], LIMITS)
    payloads = {entry.relative_path: snapshot.read_file(entry.relative_path)
                for entry in frozen[0].candidate.files}
    other = service.bundle_store.freeze(replace(frozen[0].candidate, component_id='outside-component'),
                                         payloads, snapshot.dependencies, LIMITS)
    authority.assess_candidate(other)
    rows, total = runtime.request_assessment_history(authority, limit=1)
    assert total == 1 and len(rows) == 1
    assert rows[0]['component_id'] == frozen[0].candidate.component_id
    assert service.diagnostic_snapshot()['availability'] == 'available'


def test_dependency_observation_and_production_frame_retirement_are_serialized(publication, monkeypatch):
    import json
    from lv_trans.graph.plan import NodeKey, build_dependency_plan
    service = publication[0]
    node = NodeKey('fixture-main.vi', 'fixture')
    plan = build_dependency_plan([node], [], roots=[node])
    opened, begin_close, closing, closed, capturing, release = [threading.Event() for _ in range(6)]
    frames, errors = [], []
    original = json.dumps
    def gated(value, *args, **kwargs):
        if type(value) is dict and value.get('basis') == 'observed_execution_plan':
            capturing.set()
            if not release.wait(5):
                raise RuntimeError('controlled snapshot timeout')
        return original(value, *args, **kwargs)
    monkeypatch.setattr(json, 'dumps', gated)
    def parent():
        try:
            with service.producing(service.context) as (_, frame):
                frames.append(frame); opened.set()
                assert begin_close.wait(5)
                closing.set()
        except BaseException as error:
            errors.append(error)
        finally:
            closed.set()
    def child():
        try:
            with service.producing(service.context, frames[0]):
                service._record_dependency_plan(service.context, plan)
        except BaseException as error:
            errors.append(error)
    owner_thread = threading.Thread(target=parent)
    reader_thread = threading.Thread(target=child)
    owner_thread.start()
    try:
        assert opened.wait(5)
        reader_thread.start()
        assert capturing.wait(5)
        begin_close.set()
        assert closing.wait(5)
        assert not closed.wait(0.2), 'frame retired while observation owns commit lock'
        assert frames[0].active
    finally:
        release.set(); begin_close.set()
        owner_thread.join(5)
        if reader_thread.ident is not None:
            reader_thread.join(5)
    assert not owner_thread.is_alive() and not reader_thread.is_alive() and not errors
    assert not frames[0].active
    before = service.diagnostic_snapshot()['runtime_dependency']
    service._local.frame = frames[0]
    try:
        with pytest.raises(PublicationError, match='dependency_plan_owner_required'):
            service._record_dependency_plan(service.context, plan)
    finally:
        service._local.frame = None
    assert service.diagnostic_snapshot()['runtime_dependency'] == before
