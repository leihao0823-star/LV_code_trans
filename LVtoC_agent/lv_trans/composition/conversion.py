"""One model capture and internal use case for the existing conversion producers."""
from __future__ import annotations

from dataclasses import replace
import threading
from types import MappingProxyType

from lv_trans.ai.client import AiClient
from lv_trans.ai.service import resolve_ai_runtime
from lv_trans.application.context import AdmissionRejected, ExecutionContext, TaskLedger
from lv_trans.application.conversion import ConversionUseCase
from lv_trans.application.stages import DependencyExecutor, StageExecutor
from lv_trans.application.materials import RequestFactsPool
from lv_trans.application.target_materials import RequestGeneratedMaterials
from lv_trans.application.ports import ResourceOwner
from lv_trans.contracts.budgets import default_finite_budget_profile
from lv_trans.contracts.conversion import (
    CandidateArtifactRef, CheckObservation, ConversionOptions, ConversionOutcome,
    ConversionRequest, INTERNAL_SCHEMA, PolicyRef, SourceSelection, StageResult, TargetResult,
)
from lv_trans.contracts.errors import DomainDiagnostic, InternalContractError
from lv_trans.contracts.targets import TargetLanguage


def _diagnostic(code, stage='codegen'):
    return DomainDiagnostic(code, stage, 'conversion', 'unknown', 'unknown', code)


def _check(kind, value):
    state = value if value in ('passed', 'failed', 'not_run', 'not_implemented') else 'not_run'
    return CheckObservation(kind, state, None)


def _artifact_result(target, artifacts, failed, degraded):
    candidates = []
    checks = []
    for artifact in artifacts:
        for key in ('source_file', 'header_file'):
            path = artifact.get(key)
            if isinstance(path, str) and path.strip():
                candidates.append(CandidateArtifactRef(path, 'candidate', target, 'codegen', None))
        checks.append(tuple(_check(kind, artifact.get(field)) for kind, field in (
            ('syntax', 'syntax'), ('execute', 'runtime'), ('compile', 'compile'), ('equivalence', 'behavior'))))
    combined = []
    for index, kind in enumerate(('syntax', 'execute', 'compile', 'equivalence')):
        states = [items[index].state for items in checks]
        state = ('failed' if 'failed' in states else 'passed' if states and all(item == 'passed' for item in states)
                 else 'not_implemented' if 'not_implemented' in states else 'not_run')
        combined.append(CheckObservation(kind, state, None))
    proof_states = [artifact.get('status') for artifact in artifacts]
    failed = failed or 'failed' in proof_states or any(check.state == 'failed' for check in combined)
    degraded = degraded or any(state not in ('succeeded',) for state in proof_states)
    status = ('failed' if failed else 'cancelled' if 'cancelled' in proof_states else
              'degraded' if degraded else 'success' if artifacts else 'not_implemented')
    return TargetResult(target, status, tuple(combined)), tuple(candidates)


def tracked_owner_call(context, owner, callback):
    """Bind existing physical owners; unknown legacy capabilities stay explicit."""
    epoch = context.scope.epoch()
    lease = None
    finished = threading.Event()
    bank = None
    registered = False
    try:
        if isinstance(owner, ResourceOwner):
            bank = owner.resource_ledger()
            context.owner_resources.register_owner_ledger(bank)
            registered = True
            cancel_callback = owner.capture_resource_cancel()
            if cancel_callback is None:
                context.owner_resources.record_unsupported(('unscoped-owner-cancellation', id(owner)))
            def call_completed():
                if not finished.is_set():
                    return False
                observation = owner.resource_observation()
                return observation.supported and not observation.pending
            lease = bank.acquire(owner.resource_identity(), call_completed,
                context.scope, allow_borrow=True, cancel_callback=cancel_callback)
        else:
            context.owner_resources.record_unsupported(('unobservable-owner', id(owner)))
        value = callback()
    finally:
        finished.set()
        try:
            if lease is not None:
                lease.request_close()
                bank.reap()
        finally:
            if registered:
                context.owner_resources.release_owner_ledger(bank)
    if not context.scope.accepts(epoch):
        raise AdmissionRejected('Late owner result rejected')
    return value


def project_outcome(request, value, stage_results, descendants=()):
    """Retain the generic adapter for unmigrated legacy consumers."""
    return _project_outcome(request, value, stage_results, descendants)


def _require_artifact_targets(artifacts, target):
    if any('target' in artifact and artifact['target'] != target.value for artifact in artifacts):
        raise InternalContractError('Artifact observation target mismatch')


def _single_result_facts(value, target):
    artifact = value.validation.get('artifacts', {}).get(target.value, {})
    artifacts = [artifact] if artifact else []
    _require_artifact_targets(artifacts, target)
    return artifacts, bool(value.errors), bool(value.warnings or value.validation.get('degraded'))


def _batch_result_facts(value, target):
    artifacts = [item.artifact for item in value.items if item.artifact]
    _require_artifact_targets(artifacts, target)
    return artifacts, bool(value.failed), bool(value.degraded or value.partial_success or value.skipped)


def _topology_result_facts(value, target):
    artifacts = [item.validation.get('artifacts', {}).get(target.value, {}) for item in value.converted]
    _require_artifact_targets(artifacts, target)
    return artifacts, bool(value.failed), bool(value.degraded or value.skipped)


def project_topology_outcome(request, value, stage_results, descendants=()):
    """Observe Topology's declared Single slots and existing global flags."""
    target = request.options.target
    expected = ((TargetLanguage.PYTHON, TargetLanguage.C) if target == TargetLanguage.C
                else (TargetLanguage.PYTHON,))
    if (request.operation != 'generate' or request.targets != expected
            or value.target != target.value):
        raise InternalContractError('Topology result target mismatch')
    return _project_outcome(request, value, stage_results, descendants, _topology_result_facts)


def project_single_target_topology_outcome(request, value, stage_results, descendants=()):
    """Observe the explicit one-target Topology path, retaining legacy dual C."""
    if (request.operation != 'generate' or request.targets != (request.options.target,)
            or value.target != request.options.target.value):
        raise InternalContractError('Single-target topology result mismatch')
    return _project_outcome(request, value, stage_results, descendants, _topology_result_facts)


def _combined_result_facts(value, target):
    if value.batch is None:
        return [], False, True
    batch = value.batch
    artifacts = [item.artifact for item in batch.items
                 if item.artifact and batch.target == target.value]
    for artifact in (value.topology or {}).get('artifacts', {}).values():
        if target.value == (value.topology or {}).get('requested_target'):
            artifacts.append(artifact)
    _require_artifact_targets(artifacts, target)
    failed = bool(batch.failed or (value.topology or {}).get('failed'))
    if (value.integration or {}).get('passed') is False:
        failed = True
    degraded = bool(batch.degraded or batch.partial_success or batch.skipped
                    or (value.topology or {}).get('degraded') or (value.topology or {}).get('skipped')
                    or (value.integration or {}).get('passed') is not True)
    return artifacts, failed, degraded


def project_combined_outcome(request, value, stage_results, descendants=()):
    """Observe BatchPipeline's declared batch, topology and integration facts."""
    target = request.options.target
    expected = ((TargetLanguage.PYTHON, TargetLanguage.C) if target == TargetLanguage.C
                else (TargetLanguage.PYTHON,))
    if request.operation != 'generate' or request.targets != expected:
        raise InternalContractError('Combined request target mismatch')
    if value.batch is None:
        outcome = _project_outcome(request, value, stage_results, descendants, _combined_result_facts)
        return replace(outcome, diagnostics=tuple(dict.fromkeys(outcome.diagnostics + (_diagnostic('unsupported_internal_projection'),))))
    if value.batch.target != target.value:
        raise InternalContractError('Combined batch target mismatch')
    topology = value.topology or {}
    if 'requested_target' in topology and topology['requested_target'] != target.value:
        raise InternalContractError('Combined topology target mismatch')
    return _project_outcome(request, value, stage_results, descendants, _combined_result_facts)


def project_extract_outcome(request, value, stage_results, descendants=()):
    """Observe the extract tuple; legacy extract does not merge descendants."""
    record, extracted = value
    if (request.operation != 'extract' or len(request.targets) != 1
            or request.targets[0] != request.options.target
            or extracted.target != request.targets[0].value):
        raise InternalContractError('Extract result target mismatch')
    target = request.targets[0]
    failed = not bool(extracted.pseudo_code)
    degraded = bool(extracted.errors) and not failed
    result = TargetResult(target, 'failed' if failed else 'degraded' if degraded else 'success',
        tuple(CheckObservation(kind, 'not_run', None) for kind in ('syntax', 'execute', 'compile', 'equivalence')))
    candidates = ((CandidateArtifactRef(str(record), 'diagnostic', target, 'extract', None),) if record else ())
    return ConversionOutcome(INTERNAL_SCHEMA, request.request_id, (result,), tuple(stage_results), (), candidates)


def _validation_summary_facts(value, target):
    return [], False, True


def project_validation_summary_outcome(request, value, stage_results, descendants=()):
    """A legacy summary is not target evidence; preserve descendant facts."""
    expected = ((TargetLanguage.PYTHON,), (TargetLanguage.PYTHON, TargetLanguage.C))
    if request.operation != 'generate' or request.targets not in expected:
        raise InternalContractError('Validation summary request target mismatch')
    outcome = _project_outcome(request, value, stage_results, descendants, _validation_summary_facts)
    return replace(outcome, diagnostics=tuple(dict.fromkeys(outcome.diagnostics + (_diagnostic('unsupported_internal_projection'),))))


def project_single_outcome(request, value, stage_results, descendants=()):
    """Observe Single's declared target slots without guessing its result kind."""
    if request.operation != 'generate':
        raise InternalContractError('Single result requires generate operation')
    return _project_outcome(request, value, stage_results, descendants, _single_result_facts)


def project_batch_outcome(request, value, stage_results, descendants=()):
    """Observe Batch only for its one declared request target."""
    if (request.operation != 'generate' or len(request.targets) != 1
            or request.targets[0].value != value.target):
        raise InternalContractError('Batch result target mismatch')
    return _project_outcome(request, value, stage_results, descendants, _batch_result_facts)


def _project_outcome(request, value, stage_results, descendants=(), observe=None):
    """Observe existing result facts; generated candidates grant no publication status."""
    targets, candidates = [], []
    diagnostics = ()
    for target in request.targets:
        if request.operation == 'extract' and isinstance(value, tuple) and len(value) == 2:
            record, extracted = value
            failed = not bool(extracted.pseudo_code)
            degraded = bool(extracted.errors) and not failed
            targets.append(TargetResult(target, 'failed' if failed else 'degraded' if degraded else 'success',
                tuple(CheckObservation(kind, 'not_run', None) for kind in ('syntax', 'execute', 'compile', 'equivalence'))))
            if record:
                candidates.append(CandidateArtifactRef(str(record), 'diagnostic', target, 'extract', None))
            continue
        if observe is not None:
            artifacts, failed, degraded = observe(value, target)
        elif hasattr(value, 'validation'):
            artifact = value.validation.get('artifacts', {}).get(target.value, {})
            artifacts = [artifact] if artifact else []
            failed = bool(value.errors)
            degraded = bool(value.warnings or value.validation.get('degraded'))
        elif hasattr(value, 'items') and isinstance(value.items, (list, tuple)):
            artifacts = [item.artifact for item in value.items if item.artifact]
            failed = bool(value.failed)
            degraded = bool(value.degraded or value.partial_success or value.skipped)
        elif hasattr(value, 'converted'):
            artifacts = [item.validation.get('artifacts', {}).get(target.value, {}) for item in value.converted]
            failed = bool(value.failed)
            degraded = bool(value.degraded or value.skipped)
        elif hasattr(value, 'batch') and value.batch is not None:
            batch = value.batch
            artifacts = [item.artifact for item in batch.items
                         if item.artifact and batch.target == target.value]
            for artifact in (value.topology or {}).get('artifacts', {}).values():
                if target.value == (value.topology or {}).get('requested_target'):
                    artifacts.append(artifact)
            failed = bool(batch.failed or (value.topology or {}).get('failed'))
            if (value.integration or {}).get('passed') is False:
                failed = True
            degraded = bool(batch.degraded or batch.partial_success or batch.skipped
                            or (value.topology or {}).get('degraded') or (value.topology or {}).get('skipped')
                            or (value.integration or {}).get('passed') is not True)
        else:
            artifacts, failed, degraded = [], False, True
            diagnostics = (_diagnostic('unsupported_internal_projection'),)
        item, refs = _artifact_result(target, artifacts, failed, degraded)
        children = [child for outcome in descendants for child in outcome.targets if child.target == target]
        if children:
            statuses = [child.status for child in children] + ([item.status] if artifacts or failed or degraded else [])
            status = next((status for status in ('failed', 'cancelled', 'degraded', 'not_implemented', 'success')
                           if status in statuses), 'not_implemented')
            checks = []
            for index, kind in enumerate(('syntax', 'execute', 'compile', 'equivalence')):
                states = [next((check.state for check in child.checks if check.kind == kind),
                               'not_run') for child in children]
                if artifacts:
                    states.append(item.checks[index].state)
                state = ('failed' if 'failed' in states else
                         'passed' if states and all(value == 'passed' for value in states) else
                         'not_implemented' if 'not_implemented' in states else 'not_run')
                checks.append(CheckObservation(kind, state, None))
            item = TargetResult(target, status, tuple(checks))
        refs += tuple(candidate for outcome in descendants for candidate in outcome.candidates
                      if candidate.target == target)
        refs = tuple(dict.fromkeys(refs))
        targets.append(item)
        candidates.extend(refs)
    diagnostics = tuple(dict.fromkeys(diagnostics + tuple(
        diagnostic for outcome in descendants
        if any(child.target in request.targets for child in outcome.targets)
        for diagnostic in outcome.diagnostics)))
    return ConversionOutcome(INTERNAL_SCHEMA, request.request_id, tuple(targets),
                             tuple(stage_results), diagnostics, tuple(candidates))


class LegacyConversionProducer:
    def __init__(self, application, callback, *, projector=None):
        self.application = application
        self.callback = callback
        self.projector = projector if projector is not None else project_outcome

    def produce(self, request, context):
        before = len(self.application.stage_results)
        before_outcomes = len(self.application.outcomes)
        value = self.callback(request.targets)
        try:
            outcome = self.projector(request, value, self.application.stage_results[before:],
                                      self.application.outcomes[before_outcomes:])
        except Exception:
            # This observes an old return value after execution; never execute twice.
            outcome = ConversionOutcome(INTERNAL_SCHEMA, request.request_id,
                tuple(TargetResult(target, 'not_implemented', ()) for target in request.targets),
                tuple(self.application.stage_results[before:]),
                (_diagnostic('unsupported_internal_projection'),), ())
        return outcome, value


class ConversionApplication:
    def __init__(self, model_runtime, context, accepted_input=None, hosts=None, policy_ref=None, *,
                 bundle_store=None, bundle_plans=(), bundle_limits=None, bundle_authorities=(),
                 publication_service=None, source_text_profile=None):
        if bundle_store is not None:
            from ..delivery.bundle_store import BundleCapturePlan, BundleStorageLimits, BundleStore
            if (type(bundle_store) is not BundleStore or type(bundle_plans) is not tuple
                    or type(bundle_limits) is not BundleStorageLimits
                    or any(type(plan) is not BundleCapturePlan for plan in bundle_plans)
                    or len({(p.producer_path, p.target) for p in bundle_plans}) != len(bundle_plans)):
                raise InternalContractError('Invalid explicit bundle capture port')
        elif bundle_plans or bundle_limits is not None:
            raise InternalContractError('Bundle capture requires a concrete store')
        if bundle_authorities:
            from ..delivery.authority import EvidenceAuthority
            if (bundle_store is None or type(bundle_authorities) is not tuple
                    or any(type(a) is not EvidenceAuthority or not a.uses_store(bundle_store)
                           or not a.uses_context(context)
                           for a in bundle_authorities)
                    or len({a.target for a in bundle_authorities}) != len(bundle_authorities)):
                raise InternalContractError('Invalid explicit evidence authority port')
        elif type(bundle_authorities) is not tuple:
            raise InternalContractError('Evidence authorities must be an explicit tuple')
        if publication_service is not None:
            from ..delivery.publication import PublicationService
            if (type(publication_service) is not PublicationService
                    or not publication_service.uses_context(context)
                    or bundle_store is not publication_service.bundle_store
                    or bundle_plans != publication_service.plans
                    or bundle_limits != publication_service.bundle_limits):
                raise InternalContractError('Invalid bound publication service')
        from ..ir.source_ledger import SourceTextProfile
        if source_text_profile is not None and type(source_text_profile) is not SourceTextProfile:
            raise InternalContractError('Invalid explicit source text profile')
        self.source_text_profile = source_text_profile
        if source_text_profile is not None and model_runtime.effective:
            raise InternalContractError('Source text profile requires an explicitly disabled model runtime')
        self.publication_service = publication_service
        self._publication_parent_frame = None
        self.bundle_store = bundle_store
        self.bundle_plans = bundle_plans
        self.bundle_limits = bundle_limits
        self.bundle_snapshots = [] if bundle_store is not None else ()
        self.bundle_capture_unavailable = [] if bundle_store is not None else ()
        self.bundle_authorities = bundle_authorities
        self.bundle_assessments = [] if bundle_authorities else ()
        self.model_runtime = model_runtime
        self.context = context
        self.accepted_input = accepted_input
        self.hosts = MappingProxyType(dict(hosts or {}))
        self.policy_ref = (policy_ref if policy_ref is not None else
                           PolicyRef('legacy-cli', context.ledger.request_id, None))
        self.use_case = ConversionUseCase(context)
        self.last_request = None
        self.last_outcome = None
        self.projection_diagnostic = None
        self.projection_diagnostics = ()
        self.stage_results = []
        self.stage_attempts = []
        self.dependency_attempts = []
        self.facts_pool = RequestFactsPool()
        self.generated_materials = RequestGeneratedMaterials()
        self.last_stage_attempts = ()
        self.outcomes = []
        if isinstance(model_runtime.client, AiClient):
            model_runtime.client.gateway.bind_execution_context(context)

    def bind_context(self, context):
        if self.publication_service is not None and not self.publication_service.uses_context(context):
            raise InternalContractError('Publication service belongs to another task')
        if any(not authority.uses_context(context) for authority in self.bundle_authorities):
            raise InternalContractError('Evidence authority belongs to another execution context')
        self.context = context
        self.use_case = ConversionUseCase(context)
        if isinstance(self.model_runtime.client, AiClient):
            self.model_runtime.client.gateway.bind_execution_context(context)

    def child(self):
        child = ConversionApplication(self.model_runtime, self.context,
                                      self.last_request if self.last_request is not None else self.accepted_input,
                                      self.hosts, self.policy_ref, bundle_store=self.bundle_store,
                                      bundle_plans=self.bundle_plans, bundle_limits=self.bundle_limits,
                                      bundle_authorities=self.bundle_authorities,
                                      publication_service=self.publication_service,
                                      source_text_profile=self.source_text_profile)
        child.stage_results = self.stage_results
        child.stage_attempts = self.stage_attempts
        child.dependency_attempts = self.dependency_attempts
        child.facts_pool = self.facts_pool
        child.generated_materials = self.generated_materials
        child.outcomes = self.outcomes
        child.bundle_snapshots = self.bundle_snapshots
        child.bundle_capture_unavailable = self.bundle_capture_unavailable
        child.bundle_assessments = self.bundle_assessments
        if self.publication_service is not None:
            child._publication_parent_frame = (self.publication_service.current_frame()
                                                or self._publication_parent_frame)
        return child

    def capture_generated_bundle(self, producer_path, targets, source, c_source, c_header, failed):
        """Capture final in-memory bytes only under an explicit host declaration.

        No material identity or dependency closure is inferred from old paths.
        Storage failure propagates on this opt-in path without rerunning codegen.
        """
        if self.bundle_store is None:
            return ()
        if any(not authority.uses_context(self.context) for authority in self.bundle_authorities):
            raise InternalContractError('Evidence authority belongs to another execution context')
        plans = [p for p in self.bundle_plans if p.producer_path == str(producer_path)]
        if not plans:
            self.bundle_capture_unavailable.append((str(producer_path), 'plan_unavailable'))
            return ()
        epoch = self.context.scope.epoch()

        def checkpoint():
            if not self.context.scope.accepts(epoch):
                raise AdmissionRejected('Bundle capture canceled or late')

        captured = []
        for plan in plans:
            if failed or plan.target.value not in tuple(t.value for t in targets):
                self.bundle_capture_unavailable.append((str(producer_path), 'generation_unavailable'))
                continue
            text = source if plan.target.value == 'python' else c_source
            if type(text) is not str or (plan.target.value == 'c' and type(c_header) is not str):
                self.bundle_capture_unavailable.append((str(producer_path), 'generation_unavailable'))
                continue
            checkpoint()
            candidate, payloads = plan.capture(text, c_header)
            frozen = self.bundle_store.freeze(candidate, payloads, plan.dependencies,
                                               self.bundle_limits, checkpoint=checkpoint)
            snapshot = self.bundle_store.read(frozen, self.bundle_limits)
            checkpoint()
            assessment = None
            for authority in self.bundle_authorities:
                if authority.target.value == plan.target.value:
                    assessment = authority.assess_candidate(frozen)
                    checkpoint()
                    break
            if self.publication_service is not None:
                self.publication_service._record_capture(self.context, frozen)
                checkpoint()
            self.bundle_snapshots.append(snapshot)
            if assessment is not None:
                self.bundle_assessments.append(assessment)
            captured.append(snapshot)
        return tuple(captured)

    def host_call(self, name, callback):
        host = self.hosts[name]
        owner = getattr(host, 'client', None)
        return tracked_owner_call(self.context, owner, lambda: callback(host))

    def owner_call(self, owner, callback):
        return tracked_owner_call(self.context, owner, callback)

    def run(self, kind, paths, targets, option_values, callback, *, projector=None):
        try:
            source = SourceSelection(kind, tuple(str(path) for path in paths))
            options = ConversionOptions(**option_values)
        except (ValueError, TypeError):
            self.projection_diagnostic = _diagnostic('unsupported_internal_projection')
            self.last_request = self.last_outcome = None
            return self._execute_unprojected(callback, targets)
        return self.execute_legacy(source, targets, options, callback, projector=projector)

    def attempt(self, stage, callback, classify=None, *, identity=None, capture_identity=None):
        return StageExecutor(self.context, self.stage_results, self.stage_attempts).run(
            stage, callback, classify, identity=identity, capture_identity=capture_identity,
        )

    def execute_dependency_plan(self, plan, callback, *, order=None, limits=None):
        """Schedule callbacks with caller-supplied limits and the existing task."""
        service = self.publication_service
        observe = (None if service is None else
                   lambda current: service._record_dependency_plan(self.context, current))
        DependencyExecutor(self.context, self.dependency_attempts).run(
            plan, callback, order=order, limits=limits, observe=observe)

    @property
    def facts_access(self):
        return self.facts_pool.for_context(self.context)

    def execute_legacy(self, source, targets, options, callback, *, operation='generate', projector=None):
        from ..ir.source_ledger import source_text_support
        with source_text_support(self.source_text_profile), self.facts_pool.request(self.context), self.generated_materials.request(self.context):
            service = self.publication_service
            if service is None:
                return self._execute_legacy(source, targets, options, callback,
                                            operation=operation, projector=projector)
            service.validate_request(source, targets, recursive=
                options.get("recursive", True) if isinstance(options, dict) else options.recursive)
            with service.producing(self.context, self._publication_parent_frame) as (outer, frame):
                before = len(self.bundle_snapshots)
                stages_before = len(self.stage_results)
                completed = False
                try:
                    value = self._execute_legacy(source, targets, options, callback,
                                                 operation=operation, projector=projector)
                    completed = True
                finally:
                    if self.last_request is not None:
                        try:
                            total_stages = len(self.stage_results) - stages_before
                            service._record_conversion_observation(self.context, self.last_request,
                                self.stage_results[max(stages_before, len(self.stage_results) - 32):],
                                self.last_outcome if completed else None, total_stages=total_stages)
                        except BaseException as error:
                            # Presentation cannot replace the producer exception or
                            # turn an ordinary observation failure into conversion failure.
                            if completed and not isinstance(error, Exception):
                                raise
                if outer:
                    return service.project_result(self.last_request, value, tuple(self.bundle_snapshots[before:]))
                return value

    def _execute_legacy(self, source, targets, options, callback, *, operation='generate', projector=None):
        self.last_request = self.last_outcome = None
        self.projection_diagnostic = None
        self.last_stage_attempts = ()
        try:
            if type(options) is ConversionOptions:
                from ..configuration import ConfigurationService
                options = ConfigurationService.capture_options(options)
            request = ConversionRequest(INTERNAL_SCHEMA, self.context.ledger.request_id, source,
                                        targets, options, self.policy_ref,
                                        operation)
            if self.accepted_input is not None:
                if any(target not in self.accepted_input.targets for target in request.targets):
                    raise PermissionError('Producer cannot expand accepted targets')
                request = replace(request, policy_ref=self.accepted_input.policy_ref)
        except (InternalContractError, ValueError, TypeError) as exc:
            # Projection errors never replace an otherwise legal legacy operation.
            if isinstance(exc, PermissionError):
                raise
            self.projection_diagnostic = _diagnostic('unsupported_internal_projection')
            self.last_request = None
            self.last_outcome = None
            return self._execute_unprojected(callback, targets)
        self.last_request = request
        producer = LegacyConversionProducer(self, callback, projector=projector)
        before = len(self.stage_attempts)
        try:
            self.last_outcome, value = self.use_case.execute(request, producer)
        finally:
            self.last_stage_attempts = tuple(self.stage_attempts[before:])
        self.outcomes.append(self.last_outcome)
        return value

    def _execute_unprojected(self, callback, targets):
        if self.publication_service is not None:
            raise InternalContractError('Unprojected producer cannot use publication path')
        with self.facts_pool.request(self.context), self.generated_materials.request(self.context):
            return self._execute_unprojected_body(callback, targets)

    def _execute_unprojected_body(self, callback, targets):
        self.last_stage_attempts = ()
        before = len(self.stage_attempts)
        epoch = self.context.scope.epoch()
        try:
            value = callback(targets)
        finally:
            self.last_stage_attempts = tuple(self.stage_attempts[before:])
        self.projection_diagnostics = (self.projection_diagnostic,)
        if not self.context.scope.accepts(epoch):
            self.projection_diagnostics += (_diagnostic('task_cancelled'),)
        return value


def compose_conversion(accepted_input=None, host_factories=None, model_capture=None, *,
                       ai_runtime=None, ai_client=None, use_ai=None, context=None, policy_ref=None,
                       bundle_store=None, bundle_plans=(), bundle_limits=None, bundle_authorities=(),
                       publication_service=None, source_text_profile=None):
    """Host factories are supplied by callers; composition creates no host itself."""
    if publication_service is not None:
        from ..delivery.publication import PublicationService
        if type(publication_service) is not PublicationService:
            raise InternalContractError('Expected a concrete publication service')
        context = publication_service.context if context is None else context
        if bundle_store is None and not bundle_plans and bundle_limits is None:
            bundle_store = publication_service.bundle_store
            bundle_plans, bundle_limits = publication_service.plans, publication_service.bundle_limits
    runtime = ai_runtime if ai_runtime is not None else (
        model_capture() if model_capture is not None else resolve_ai_runtime(ai_client, use_ai=use_ai))
    context = context if context is not None else ExecutionContext(
        TaskLedger(accepted_input.request_id, finite_profile=default_finite_budget_profile()) if accepted_input is not None else None)
    hosts = {name: factory() for name, factory in (host_factories or {}).items()}
    return ConversionApplication(runtime, context, accepted_input, hosts, policy_ref,
                                 bundle_store=bundle_store, bundle_plans=bundle_plans,
                                 bundle_limits=bundle_limits, bundle_authorities=bundle_authorities,
                                 publication_service=publication_service,
                                 source_text_profile=source_text_profile)
