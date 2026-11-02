"""Explicit host publication and consumer boundary; references never grant rights."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import fields
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import uuid
from datetime import datetime, timezone

from .authority import EvidenceAuthority
from .bundle_store import BundleCapturePlan, BundleStore
from .contracts import DeliveryStatus, FrozenBundle
from .runtime_store import RuntimeAuthorityError, RuntimeAuthorityStore, _hash, _plan_key


class PublicationError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _require(condition, code):
    if not condition:
        raise PublicationError(code)


def _clone_candidate(value):
    """Copy only known inert SDK records; do not invoke extension serializers."""
    from ..sdk.library import SDKLibrary, SubVISignature, ParamSignature
    kind = type(value)
    if value is None or kind in (str, int, bool, float):
        return value
    if kind in (list, tuple):
        copied = [_clone_candidate(item) for item in value]
        return tuple(copied) if kind is tuple else copied
    if kind is dict:
        _require(all(type(key) is str for key in value), 'candidate_sdk_key')
        return {key: _clone_candidate(item) for key, item in value.items()}
    if kind in (SDKLibrary, SubVISignature, ParamSignature):
        names = {field.name for field in fields(kind)}
        _require(set(vars(value)) == names, 'candidate_sdk_fields')
        return kind(**{name: _clone_candidate(vars(value)[name]) for name in names})
    raise PublicationError('candidate_sdk_type')


class _ProductionFrame:
    def __init__(self, service):
        self.service, self.active = service, True


class _ToolAttempt:
    def __init__(self, service, name):
        self.service, self.name, self.active = service, name, True
        self.status, self.references, self.consumed = "failed", (), False


class _StageOwnerBinding:
    """Live producing-frame admission, never a restored publication grant."""

    def __init__(self, service, context, paths):
        self.service, self.context = service, context
        self.frame, self.thread = service.current_frame(), threading.get_ident()
        self.epoch = context.scope.epoch()
        self.paths = frozenset(str(Path(path).resolve()).casefold() for path in paths)
        self.plans = self._plans()
        owner = service._authority._owner
        self.revocations = (frozenset(owner._revoked_providers), frozenset(owner._revoked_records))
        self.check()

    def _plans(self):
        from .runtime_store import _accepted_plan
        return {_plan_key(plan.target.value, plan.component_id): _accepted_plan(authority, plan)
                for authority, plan in self.service._bindings}

    @contextmanager
    def guard(self):
        service, store = self.service, self.service._store
        with service._lock, service._authority._owner._lock, store._binding._lock, store._lock:
            self.check()
            yield

    def check(self):
        service, context = self.service, self.context
        with service._lock:
            service._live()
            _require(threading.get_ident() == self.thread and type(self.frame) is _ProductionFrame
                     and self.frame.service is service and self.frame.active
                     and service.current_frame() is self.frame and service.uses_context(context)
                     and context.ledger._publication is service and context.scope.accepts(self.epoch),
                     'retry_production_frame_changed')
            info = service._store.request_info(service._authority)
            owner = service._authority._owner
            _require(info['status'] == 'running' and not info['cancel_requested']
                     and not set(service.scope_path(context.scope)) & set(info['scope_cancellations'])
                     and _hash(info['plans']) == _hash(self.plans) == _hash(self._plans())
                     and self.paths and self.paths <= {
                         str(Path(row['producer_path']).resolve()).casefold() for row in info['plans'].values()}
                     and self.revocations == (frozenset(owner._revoked_providers), frozenset(owner._revoked_records)),
                     'retry_accepted_production_material_changed')


class PublicationService:
    """One root-held request, with actual runtime custody and current reads.

    Explicit injection alone does not qualify providers or bundles. Ordinary
    legacy callers keep their existing contracts. This service never enrolls
    a provider, starts a runner, migrates a business DB or restores execution.
    """

    def __init__(self, runtime_store, bindings, root_directory):
        _require(type(runtime_store) is RuntimeAuthorityStore
                 and type(bindings) is tuple and bool(bindings)
                 and all(type(row) is tuple and len(row) == 2
                         and type(row[0]) is EvidenceAuthority
                         and type(row[1]) is BundleCapturePlan for row in bindings),
                 'invalid_host_publication_plan')
        authority = bindings[0][0]
        _require(authority._context is not None, 'publication_context_required')
        self._store, self._bindings = runtime_store, bindings
        self._authority, self.context = authority, authority._context
        self.bundle_store, self.bundle_limits = authority._owner._bundles, authority._owner._bundle_limits
        self.plans = tuple(plan for authority, plan in bindings)
        self._by_plan = {_plan_key(plan.target.value, plan.component_id): (authority, plan)
                         for authority, plan in bindings}
        _require(len(self._by_plan) == len(bindings), 'duplicate_publication_plan')
        self._lock = threading.RLock()
        self._local = threading.local()
        self._production_gate = threading.RLock()
        self._model_owners = []
        self._closed, self._fenced = False, False
        self._candidate_sdks, self._candidate_units, self._exports = {}, {}, {}
        self._unit_reports = {}
        self._runtime_dependency = None
        self._runtime_conversion = None
        self._dependency_observation_count = 0
        self._model_audit = []
        self._tool_attempts, self._report_attempts = [], {}
        self._stage_directories = {}
        self._captures, self._current_capture = [], {}
        root = Path(root_directory)
        _require(root.is_absolute() and root.parent.resolve(strict=True) == root.parent
                 and not root.exists(), 'new_exclusive_publication_root_required')
        root.mkdir()
        self.root = root
        self._root_identity = self._directory_identity(root)
        self.staging, self.exports, self.diagnostics = (root / name for name in
                                                       ('s', 'e', 'd'))
        for directory in (self.staging, self.exports, self.diagnostics):
            directory.mkdir()
        self._store.accept_request(bindings)
        self.context.ledger.bind_publication(self)

    @staticmethod
    def _directory_identity(path):
        stat = path.lstat()
        _require(path.is_dir() and not path.is_symlink()
                 and not getattr(stat, 'st_file_attributes', 0) & 0x400,
                 'publication_directory_changed')
        return stat.st_dev, stat.st_ino

    def _live(self):
        _require(not self._closed and not self._fenced, 'publication_unavailable')
        _require(self._directory_identity(self.root) == self._root_identity,
                 'publication_directory_changed')

    def uses_context(self, context):
        from ..application.context import ExecutionContext
        return (type(context) is ExecutionContext and context.ledger is self.context.ledger
                and context.scope.is_descendant_of(self.context.scope))

    def stage_directory(self, producer, kind):
        with self._lock:
            self._live()
            key = _hash([str(producer), kind])
            if key not in self._stage_directories:
                # Keep the full identity in the map, not in every Windows path.
                self._stage_directories[key] = self.staging / str(len(self._stage_directories))
            directory = self._stage_directories[key]
            if not directory.exists():
                directory.mkdir()
            _require(directory.parent.resolve() == self.staging
                     and not directory.is_symlink(), 'publication_directory_changed')
            return directory

    def require_staging(self, path):
        self._live()
        path = Path(path)
        _require(path.is_absolute() and self.staging in path.resolve().parents,
                 'candidate_write_outside_staging')
        return path

    def private_sdk(self, sdk):
        with self._lock:
            self._live()
            for original, cloned in self._candidate_sdks.values():
                if sdk is original or sdk is cloned:
                    return cloned
            cloned = _clone_candidate(sdk)
            cloned.bind_publication_candidate(self)
            self._candidate_sdks[id(sdk)] = (sdk, cloned)
            return cloned

    @contextmanager
    def producing(self, context, parent_frame=None):
        _require(self.uses_context(context), 'publication_context_mismatch')
        nested = (type(parent_frame) is _ProductionFrame and parent_frame.service is self
                  and parent_frame.active)
        acquired = False
        if not nested:
            while not acquired:
                context.scope.epoch()
                acquired = self._production_gate.acquire(timeout=0.05)
        previous = getattr(self._local, 'frame', None)
        frame = parent_frame if nested else _ProductionFrame(self)
        try:
            self._live()
            context.scope.epoch()
            self._local.frame = frame
            yield not nested, frame
        finally:
            self._local.frame = previous
            if not nested:
                with self._lock:
                    frame.active = False
            if acquired:
                self._production_gate.release()

    def current_frame(self):
        return getattr(self._local, 'frame', None)

    def stage_recovery_binding(self, context, paths):
        return _StageOwnerBinding(self, context, paths)

    def scope_path(self, scope):
        _require(scope.ledger is self.context.ledger, 'publication_scope_mismatch')
        path = []
        current = scope
        while current is not None:
            path.append('scope:' + _hash([self._store.host_binding.store_id,
                                         self._authority._run.to_dict(), current.identity]))
            current = current.parent
        return tuple(reversed(path))

    def cancel_scope(self, scope):
        """Called before ledger state; no IO occurs while its account lock is held."""
        ledger = self.context.ledger
        _require(scope.ledger is ledger, 'publication_scope_mismatch')
        with self._lock:
            try:
                self._live()
                if self.context.scope.is_descendant_of(scope):
                    self._store.cancel_run(self._authority)
                else:
                    self._store.cancel_request_scope(self._authority, (self.scope_path(scope)[-1],))
            except BaseException as error:
                self._fenced = True
                self._authority._owner._fenced = True
                BaseException.__dict__['__dict__'].__get__(error)['_publication_cancel_failure'] = True
                raise
            finally:
                ledger._cancel_scope_state(scope)

    def finish(self):
        with self._lock:
            self._live()
            current = self._store.request_info(self._authority)
            if current['status'] != 'running':
                return current['status']
            committed = {item['plan_key'] for item in self._store.request_publications(self._authority)}
            outcome = ('completed' if committed == set(self._by_plan)
                       else 'partial' if committed else 'blocked')
            self._store.finish_request(self._authority, expected_revision=current['revision'], outcome=outcome)
            return outcome

    def seal_ledger(self):
        with self._lock:
            try:
                return self.finish()
            except BaseException:
                self._fenced = True
                self._authority._owner._fenced = True
                raise
            finally:
                self.context.ledger._seal_state()

    def _record_capture(self, context, frozen):
        # Only actual host adapters call this with their concrete context. Wire
        # candidate references cannot choose a root scope after child cancellation.
        with self._lock:
            self._live()
            key = _plan_key(frozen.candidate.target.value, frozen.candidate.component_id)
            _require(key in self._by_plan, 'candidate_outside_accepted_request')
            authority, plan = self._by_plan[key]
            reference = self._store.capture_request_unit(authority, plan, frozen, context)
            record = (reference, frozen, context, context.scope.epoch())
            self._captures.append(record)
            self._current_capture[_hash(frozen.to_dict())] = record
            return reference

    def submit_unit(self, frozen):
        """Root orchestration submits actual capture, never a caller's verdict."""
        _require(type(frozen) is FrozenBundle, 'candidate_reference_required')
        with self._lock:
            self._live()
            captured = self._current_capture.get(_hash(frozen.to_dict()))
            _require(captured is not None, 'candidate_not_captured_by_host')
            capture_ref, captured_frozen, context, epoch = captured
            _require(context.scope.accepts(epoch), 'captured_scope_canceled')

            key = _plan_key(frozen.candidate.target.value, frozen.candidate.component_id)
            _require(key in self._by_plan, 'candidate_outside_accepted_request')
            authority, plan = self._by_plan[key]
            identity = 'published:' + _hash([self._authority._run.to_dict(),
                                           frozen.to_dict(), authority._policy.policy_hash])
            existing = {value['key']: value for value in self._store.request_publications(self._authority)}
            if identity in existing:
                value, snapshot = self._store.read_publication(authority, identity)
                report = self._publication_report(value)
                self._remember_report(key, report)
                return report
            current = self._store.request_info(authority)
            reference = self._candidate_units.get(identity)
            if reference is None:
                reference = self._store.prepare_request_unit(
                    authority, plan, frozen, capture_ref, expected_revision=current['revision'])
                self._candidate_units[identity] = reference
            current = self._store.request_info(authority)
            try:
                value = self._store.commit_request_unit(
                    authority, reference, expected_revision=current['revision'], idempotency_key=identity)
            except RuntimeAuthorityError as error:
                if error.code != 'delivery_gate_blocked':
                    raise
                assessment = authority.assess_candidate(frozen)
                report = dict(status='blocked', target=plan.target.value, component_id=plan.component_id,
                              reasons=list(assessment.decision.reasons), publication_ref='', artifact_ids=[])
                self._remember_report(key, report)
                return report
            report = self._publication_report(value)
            self._remember_report(key, report)
            return report

    @staticmethod
    def _publication_report(value):
        return dict(status='published', target=value['bundle']['candidate']['target'],
                    component_id=value['bundle']['candidate']['component_id'], reasons=[],
                    publication_ref=value['key'],
                    artifact_ids=[item['artifact_id'] for item in value['artifacts']])

    def _read(self, reference):
        self._live()
        _require(type(reference) is str, 'publication_reference_required')
        values = self._store.request_publications(self._authority)
        value = next((item for item in values if item['key'] == reference), None)
        _require(value is not None and value['plan_key'] in self._by_plan, 'publication_not_owned')
        authority, plan = self._by_plan[value['plan_key']]
        return self._store.read_publication(authority, reference)

    def read_member(self, reference, member):
        with self._lock:
            value, snapshot = self._read(reference)
            _require(type(member) is str and any(item['member'] == member for item in value['artifacts']),
                     'publication_member_missing')
            return snapshot.read_file(member)

    def list_artifacts(self):
        with self._lock:
            self._live()
            result = []
            for commit in self._store.request_publications(self._authority):
                try:
                    value, snapshot = self._read(commit['key'])
                except RuntimeAuthorityError as error:
                    if error.code == 'publication_current_gate_blocked':
                        continue
                    raise
                result.extend(dict(item, publication_ref=value['key'],
                                   request_id=self.context.ledger.request_id,
                                   revision=value['commit_revision'], published_at=value['published_at'])
                              for item in value['artifacts'])
            return tuple(result)

    def artifact(self, artifact_id):
        _require(type(artifact_id) is str, 'artifact_reference_required')
        value = next((item for item in self.list_artifacts() if item['artifact_id'] == artifact_id), None)
        _require(value is not None, 'artifact_not_published')
        return value

    def read_artifact(self, artifact_id):
        with self._lock:
            value = self.artifact(artifact_id)
            return value, self.read_member(value['publication_ref'], value['member'])

    def export_bundle(self, reference):
        """New owned export only; failure leaves the durable publication intact."""
        with self._lock:
            value, snapshot = self._read(reference)
            old = self._exports.get(reference)
            if old is not None:
                destination, identity = old
                _require(self._directory_identity(destination) == identity, 'export_changed')
                self._verify_export(destination, snapshot)
                return destination
            destination = self.exports / uuid.uuid4().hex
            destination.mkdir()
            identity = self._directory_identity(destination)
            try:
                for member, data in snapshot.members:
                    path = destination / member
                    path.parent.mkdir(parents=True, exist_ok=True)
                    _require(path.parent.resolve() == path.parent, 'export_changed')
                    with path.open('xb') as stream:
                        stream.write(data)
                self._verify_export(destination, snapshot)
                self._read(reference)
                _require(self._directory_identity(destination) == identity, 'export_changed')
            except BaseException as error:
                raise PublicationError('export_failed') from error
            self._exports[reference] = (destination, identity)
            return destination

    @staticmethod
    def _verify_export(destination, snapshot):
        expected = dict(snapshot.members)
        actual = {path.relative_to(destination).as_posix(): path
                  for path in destination.rglob('*') if path.is_file()}
        _require(set(actual) == set(expected), 'export_changed')
        for member, path in actual.items():
            stat = path.lstat()
            _require(not path.is_symlink() and not getattr(stat, 'st_file_attributes', 0) & 0x400
                     and stat.st_nlink == 1 and path.read_bytes() == expected[member], 'export_changed')

    def reveal_artifact(self, artifact_id, adapter):
        with self._lock:
            item = self.artifact(artifact_id)
            directory = self.export_bundle(item['publication_ref'])
            self._read(item['publication_ref'])
            adapter(str(directory))
            return str(directory)

    def report(self):
        with self._lock:
            self._live()
            info = self._store.request_info(self._authority)
            units = []
            for report in self._unit_reports.values():
                current = dict(report)
                if current['publication_ref']:
                    try:
                        self._read(current['publication_ref'])
                    except RuntimeAuthorityError as error:
                        if error.code != 'publication_current_gate_blocked':
                            raise
                        current.update(status='blocked', reasons=['publication_current_gate_blocked'],
                                       artifact_ids=[])
                units.append(current)
            delivery = ('published' if len(units) == len(self.plans) and all(
                unit['status'] == 'published' for unit in units) else
                'partial' if any(unit['status'] == 'published' for unit in units) else 'blocked')
            return dict(status=info['status'], delivery_status=delivery, units=units,
                        artifact_ids=[artifact for item in units for artifact in item['artifact_ids']],
                        schema='published-delivery-report-v1')

    def _record_dependency_plan(self, context, plan):
        """Observe the validated scheduler input; not source or closure evidence.

        Keep only the latest bounded display, not raw source topology history.
        Actual Batch/Topology scheduling calls this after structural validation.
        """
        from ..graph.plan import DependencyPlan
        with self._lock:
            self._live()
            frame = self.current_frame()
            _require(self.uses_context(context) and type(frame) is _ProductionFrame
                     and frame.service is self and frame.active, 'dependency_plan_owner_required')
            epoch = context.scope.epoch()
            _require(type(plan) is DependencyPlan and plan.origin in
                     ('declared', 'legacy_dependency', 'legacy_guide'), 'invalid_dependency_observation')
            accepted = {str(Path(item.producer_path).resolve()).casefold() for _, item in self._bindings}
            _require(all(str(Path(node.locator).resolve()).casefold() in accepted for node in plan.nodes),
                     'dependency_plan_outside_request')
            def identity(node):
                return _hash([self.context.ledger.request_id, node.locator, node.context])
            def label(value):
                return ''.join(c for c in value.replace('\\', '/').rsplit('/', 1)[-1]
                               if ord(c) >= 32)[:80] or 'unnamed'
            selected = plan.nodes[:200]
            adjacency = {node: [] for node in selected}
            shown = 0
            for edge in plan.edges:
                if edge.caller in adjacency and shown < 400:
                    adjacency[edge.caller].append(identity(edge.callee))
                    shown += 1
            snapshot = dict(basis='observed_execution_plan', origin=plan.origin,
                verification='unverified', observation_count=self._dependency_observation_count + 1,
                nodes=[dict(id=identity(node), label=label(node.locator), root=node in plan.roots,
                            requires=adjacency[node]) for node in selected],
                total_nodes=len(plan.nodes), total_edges=len(plan.edges),
                dependencies_truncated=len(selected) != len(plan.nodes) or shown != len(plan.edges),
                frontier=[dict(node_id=identity(issue.node), label=label(issue.reference),
                    reason=issue.reason if re.fullmatch(r'[a-z][a-z0-9_]{0,79}', issue.reason)
                    else 'unclassified_blocker') for issue in plan.frontier[:20]],
                total_frontier=len(plan.frontier), frontier_truncated=len(plan.frontier) > 20,
                cyclic=not plan.is_acyclic)
            encoded = json.dumps(snapshot, ensure_ascii=False)
            _require(context.scope.accepts(epoch), 'dependency_observation_canceled')
            _require(self.current_frame() is frame and frame.active, 'dependency_plan_owner_required')
            self._runtime_dependency = encoded
            self._dependency_observation_count += 1

    def _record_conversion_observation(self, context, request, stages, outcome, *, total_stages=None):
        """Latest producer observations, separate from authority and unit proof.

        Aggregate target checks cannot be attributed to individual components.
        Capture before public result redaction; never retain paths or candidates.
        """
        from ..contracts.conversion import ConversionRequest, ConversionOutcome, StageResult
        with self._lock:
            frame = self.current_frame()
            _require(self.uses_context(context) and type(frame) is _ProductionFrame
                     and frame.service is self and frame.active, 'conversion_observation_owner_required')
            # Clear and replace under the same lock, only for a current owner.
            # A later observer must not be cleared by this caller's error path.
            self._runtime_conversion = None
            self._live()
            _require(type(request) is ConversionRequest and request.request_id == context.ledger.request_id,
                     'conversion_observation_request_mismatch')
            total = len(stages) if total_stages is None else total_stages
            _require(type(total) is int and total >= 0 and len(stages) == min(total, 32)
                     and all(type(item) is StageResult for item in stages), 'invalid_conversion_observation')
            _require(outcome is None or type(outcome) is ConversionOutcome
                     and outcome.request_id == request.request_id
                     and tuple(item.target for item in outcome.targets) == request.targets,
                     'conversion_observation_outcome_mismatch')
            targets = ([dict(target=item.target.value, status=item.status,
                            checks=[dict(kind=check.kind, state=check.state) for check in item.checks])
                        for item in outcome.targets] if outcome is not None else
                       [dict(target=target.value, status='unknown', checks=[]) for target in request.targets])
            label = request.source.paths[0].replace('\\', '/').rsplit('/', 1)[-1]
            self._runtime_conversion = json.dumps(dict(basis='observed_producer', current_qualification=False,
                label=''.join(char for char in label if ord(char) >= 32)[:80] or 'unnamed',
                source_kind=request.source.kind, source_count=len(request.source.paths),
                scope_cancelled=context.scope.event.is_set(), targets=targets,
                stages=[dict(stage=item.stage, status=item.status, attempts=item.attempts) for item in stages],
                total_stages=total, stages_truncated=total > 32), ensure_ascii=False)

    def diagnostic_snapshot(self, *, max_units=25, max_nodes=200, max_edges=400):
        """Bounded current observations and declared dependencies, never a grant.

        Node identities are request-local opaque references. Paths, code, policy,
        receipts and provider exception text do not cross this presentation port.
        Limits bound the projection; they are not conversion/retention budgets.
        """
        for value, ceiling in ((max_units, 25), (max_nodes, 200), (max_edges, 400)):
            _require(type(value) is int and 0 <= value <= ceiling, 'invalid_diagnostic_limit')
        def label(value):
            name = value.replace('\\', '/').rsplit('/', 1)[-1]
            return ''.join(char for char in name if ord(char) >= 32)[:80] or 'unnamed'
        with self._lock:
            self._live()
            info = self._store.request_info(self._authority)
            units, nodes_left, edges_left = [], max_nodes, max_edges
            for authority, plan in self._bindings[:max_units]:
                key = _plan_key(plan.target.value, plan.component_id)
                current = self._unit_reports.get(key)
                status, reasons = ('pending', []) if current is None else (current['status'], list(current['reasons']))
                if current is not None and current['publication_ref']:
                    try:
                        self._read(current['publication_ref'])
                    except RuntimeAuthorityError as error:
                        if error.code != 'publication_current_gate_blocked':
                            raise
                        status, reasons = 'blocked', ['publication_current_gate_blocked']
                def identity(node):
                    return _hash([self.context.ledger.request_id, key, node])
                nodes, edges_shown = [], 0
                selected = plan.dependencies.nodes[:nodes_left]
                for node in selected:
                    requires = node.requires[:edges_left]
                    edges_left -= len(requires)
                    edges_shown += len(requires)
                    nodes.append(dict(id=identity(node.node_id), label=label(node.node_id),
                        root=node.node_id in plan.dependencies.roots,
                        requires=[identity(value) for value in requires]))
                nodes_left -= len(nodes)
                total_edges = sum(len(node.requires) for node in plan.dependencies.nodes)
                codes = [reason if type(reason) is str and re.fullmatch(r'[a-z][a-z0-9_]{0,79}', reason)
                         else 'unclassified_blocker' for reason in reasons[:20]]
                units.append(dict(id=identity('component'), label=label(plan.producer_path),
                    target=plan.target.value, status=status, reasons=codes, reasons_truncated=len(reasons) > 20,
                    nodes=nodes, total_nodes=len(plan.dependencies.nodes), total_edges=total_edges,
                    dependencies_truncated=len(nodes) != len(plan.dependencies.nodes) or edges_shown != total_edges))
            observed = None if self._runtime_dependency is None else json.loads(self._runtime_dependency)
            if observed is not None:
                observed['nodes'] = observed['nodes'][:nodes_left]
                observed_edges = 0
                for node in observed['nodes']:
                    node['requires'] = node['requires'][:edges_left]
                    edges_left -= len(node['requires'])
                    observed_edges += len(node['requires'])
                observed['dependencies_truncated'] = (len(observed['nodes']) != observed['total_nodes']
                                                      or observed_edges != observed['total_edges'])
            history, history_total = self._store.request_assessment_history(self._authority)
            projected_history = []
            for item in history:
                key = _plan_key(item['target'], item['component_id'])
                _require(key in self._by_plan, 'history_outside_publication_request')
                _, accepted_plan = self._by_plan[key]
                reasons = item['reasons']
                projected_history.append(dict(basis='persisted_assessment', current_qualification=False,
                    revision=item['revision'], target=item['target'], label=label(accepted_plan.producer_path),
                    status=item['status'], reasons=[reason if type(reason) is str and
                        re.fullmatch(r'[a-z][a-z0-9_]{0,79}', reason) else 'unclassified_blocker'
                        for reason in reasons[:20]], reasons_truncated=len(reasons) > 20))
            _require(self._store.request_info(self._authority)['revision'] == info['revision'], 'diagnostics_changed')
            self._live()
            return dict(availability='available', observed_at=datetime.now(timezone.utc).isoformat(),
                run_status=info['status'], dependency_basis='declared_bundle_manifest', units=units,
                total_units=len(self._bindings), units_truncated=len(units) != len(self._bindings),
                runtime_dependency=observed,
                runtime_conversion=None if self._runtime_conversion is None else json.loads(self._runtime_conversion),
                assessment_history=projected_history, total_assessments=history_total,
                assessment_history_truncated=len(history) != history_total)


    def candidate_directory(self, path, kind):
        path = Path(path).resolve()
        if self.staging in path.parents:
            return self.require_staging(path)
        return self.stage_directory(path, kind)

    def validate_request(self, source, targets, *, recursive=True):
        self._live()
        requested = {target.value for target in targets}
        _require(requested and requested <= {plan.target.value for plan in self.plans},
                 'target_outside_publication_request')
        _require(source.kind in ('single', 'list', 'directory'), 'unsupported_publication_producer')
        planned = {str(Path(plan.producer_path).resolve()).casefold() for plan in self.plans}
        if source.kind != 'directory':
            _require(all(str(Path(path).resolve()).casefold() in planned for path in source.paths),
                     'source_outside_publication_request')
        else:
            _require(len(source.paths) == 1, 'source_outside_publication_request')
            directory = Path(source.paths[0]).resolve(strict=True)
            _require(directory.is_dir() and any(directory in Path(plan.producer_path).resolve().parents
                     for plan in self.plans), 'source_outside_publication_request')
            accepted = {str(Path(plan.producer_path).resolve()).casefold() for plan in self.plans
                        if plan.target.value in requested}
            discovered = {str(path.resolve()).casefold() for path in (directory.rglob('*') if recursive else directory.iterdir())
                          if path.is_file() and path.suffix.lower() == '.vi'}
            _require(bool(discovered) and discovered <= accepted,
                     'directory_contains_unaccepted_vi')

    def _selected_plans(self, request):
        wanted = {target.value for target in request.targets}
        paths = {str(Path(path).resolve()).casefold() for path in request.source.paths}
        return [(key, authority, plan) for key, (authority, plan) in self._by_plan.items()
                if plan.target.value in wanted and (request.source.kind == 'directory'
                    or str(Path(plan.producer_path).resolve()).casefold() in paths)]

    def _report_for_path(self, path, target):
        identity = str(Path(path).resolve()).casefold()
        for key, (authority, plan) in self._by_plan.items():
            if plan.target.value == target and str(Path(plan.producer_path).resolve()).casefold() == identity:
                return self._unit_reports.get(key), plan
        return None, None

    def _projected_artifact(self, path, target):
        report, plan = self._report_for_path(path, target)
        artifact = dict(target=target, generated=False, source_file='', header_file='',
                        status='not_verified', syntax='not_run', compile='not_run',
                        runtime='not_run', behavior='not_verified')
        if report is None:
            artifact['delivery'] = dict(status='blocked', reasons=['candidate_unavailable'])
            return artifact
        artifact['delivery'] = dict(report)
        if report['status'] != 'published':
            return artifact
        directory = self.export_bundle(report['publication_ref'])
        artifact.update(generated=True, source_file=str(directory / plan.source_path),
                        header_file=str(directory / plan.header_path) if plan.header_path else '')
        # These are legacy stage observations, not invented from an allowed
        # verdict. The separately recorded delivery decision grants publication.
        return artifact

    def _project_single(self, value, target_values):
        from ..pipeline.single_vi import SingleVIResult
        artifacts = {target: self._projected_artifact(value.vi_path, target) for target in target_values}
        ok = all(item.get('delivery', {}).get('status') == 'published' for item in artifacts.values())
        python = artifacts.get('python', {})
        c = artifacts.get('c', {})
        c_files = [c[name] for name in ('source_file', 'header_file') if c.get(name)]
        return SingleVIResult(
            vi_path=value.vi_path, vi_name=value.vi_name, ast_ops=value.ast_ops,
            source_file=python.get('source_file', ''), validation=dict(
                artifacts=artifacts, c_files=c_files, delivery=self.report()),
            steps=['delivery:published' if ok else 'delivery:blocked'],
            errors=[] if ok else ['delivery_blocked'], warnings=[],
            registration_facts={})

    def _project_batch(self, value):
        from ..batch.orchestrator import BatchResult, BatchItemResult
        items = []
        for original in value.items:
            artifact = self._projected_artifact(original.vi_path, value.target)
            ok = artifact.get('delivery', {}).get('status') == 'published'
            items.append(BatchItemResult(
                vi_path=original.vi_path, status='success' if ok else 'failed',
                vi_name=original.vi_name, function_name=original.function_name,
                source_file=artifact['source_file'], header_file=artifact['header_file'],
                message='published' if ok else 'delivery_blocked',
                error_kind='' if ok else 'delivery', attempts=original.attempts,
                artifact=artifact, producer='published' if ok else 'blocked'))
        success = sum(item.status == 'success' for item in items)
        return BatchResult(root=value.root, target=value.target, total=len(items), success=success,
                           converted=success, failed=len(items) - success, items=items,
                           failure_reasons={'delivery_blocked': len(items) - success} if len(items) != success else {},
                           validation_preflight=dict(delivery=self.report()))

    def project_result(self, request, value, snapshots):
        """Actual host facade projection; no original source/report text escapes."""
        from ..batch.orchestrator import BatchResult
        from ..pipeline.single_vi import SingleVIResult
        from ..pipeline.topology_convert import TopologyConvertResult
        from ..pipeline.batch import BatchPipelineResult
        from ..contracts.targets import TargetLanguage
        with self._lock, self._authority._owner._lock:
            self._live()
            _require(type(value) in (SingleVIResult, BatchResult, TopologyConvertResult, BatchPipelineResult),
                     'unsupported_publication_result')
            captured = {_plan_key(snapshot.frozen.candidate.target.value,
                                  snapshot.frozen.candidate.component_id): snapshot.frozen
                        for snapshot in snapshots}
            for key, authority, plan in self._selected_plans(request):
                frozen = captured.get(key)
                if frozen is None:
                    self._remember_report(key, dict(status='blocked', target=plan.target.value,
                        component_id=plan.component_id, reasons=['candidate_unavailable'],
                        publication_ref='', artifact_ids=[]))
                    continue
                report = self.submit_unit(frozen)
                if report['status'] == 'published':
                    try:
                        self.export_bundle(report['publication_ref'])
                    except PublicationError as error:
                        report = dict(report, status='export_failed', reasons=[error.code])
                        self._remember_report(key, report)
            targets = tuple(target.value for target in request.targets)
            if type(value) is SingleVIResult:
                return self._project_single(value, targets)
            if type(value) is BatchResult:
                return self._project_batch(value)
            if type(value) is TopologyConvertResult:
                converted, failed, artifacts = [], {}, {}
                for original in value.converted:
                    item = self._project_single(original, (value.target,))
                    artifact = item.validation['artifacts'][value.target]
                    artifacts[item.vi_path] = artifact
                    if item.errors:
                        failed[item.vi_path] = 'delivery_blocked'
                    else:
                        converted.append(item)
                for path in value.failed:
                    failed[path] = 'generation_failed'
                return TopologyConvertResult(converted=converted, failed=failed,
                    skipped=list(value.skipped), artifacts=artifacts, target=value.target, mode=value.mode,
                    producer_outcomes={path: 'blocked' for path in failed})
            if type(value) is BatchPipelineResult:
                batch = self._project_batch(value.batch) if type(value.batch) is BatchResult else None
                sdk_path = None
                try:
                    from ..sdk.library import SDKLibrary
                    sdk_path = str(SDKLibrary().write_python_bundle(
                        self.exports, publication_service=self))
                except PublicationError as error:
                    if error.code != 'published_sdk_members_unavailable':
                        raise
                return BatchPipelineResult(
                    guide_steps=['delivery'], batch=batch, dependency_graph=dict(delivery=self.report()),
                    topology=dict(delivery=self.report()), integration=dict(status='not_verified', delivery=self.report()),
                    merge_stats=dict(delivery=self.report(), sdk_status=
                        "published" if sdk_path else "blocked_missing_published_sdk_members"),
                    shared_sdk=dict(dir=sdk_path, status="published") if sdk_path else None)
            raise PublicationError('unsupported_publication_result')

    @contextmanager
    def tool_attempt(self, name):
        self._live()
        frame = _ToolAttempt(self, name)
        previous = getattr(self._local, 'tool_attempt', None)
        self._tool_attempts.append(frame)
        self._local.tool_attempt = frame
        try:
            yield frame
        finally:
            frame.active = False
            self._local.tool_attempt = previous
            self._local.completed_tool_attempt = frame

    def reject_tool_attempt(self, attempt):
        self.tool_attempt_paths(attempt)
        attempt.status = 'failed'

    def take_tool_status(self, name):
        with self._lock:
            attempt = getattr(self._local, 'completed_tool_attempt', None)
            if (type(attempt) is not _ToolAttempt or attempt.service is not self
                    or attempt.name != name or attempt.active or attempt.consumed):
                return 'failed'
            attempt.consumed = True
            self._local.completed_tool_attempt = None
            if attempt.status == 'succeeded':
                try:
                    for reference in attempt.references:
                        self._read(reference)
                except RuntimeAuthorityError as error:
                    if error.code != 'publication_current_gate_blocked':
                        raise
                    return 'failed'
            return attempt.status

    def _remember_report(self, key, report):
        self._unit_reports[key] = report
        self._report_attempts[key] = getattr(self._local, 'tool_attempt', None)

    def tool_attempt_paths(self, attempt):
        _require(type(attempt) is _ToolAttempt and attempt.service is self and attempt.active,
                 'invalid_tool_attempt')
        return tuple(plan.producer_path for key, (authority, plan) in self._by_plan.items()
                     if self._report_attempts.get(key) is attempt)

    def public_result(self, tool_name, *, target=None, producer_paths=None, attempt=None):
        """Render from current root records, never from a producer's result dict."""
        with self._lock:
            if attempt is not None:
                self.tool_attempt_paths(attempt)
            report = self.report()
            wanted = None if producer_paths is None else {
                str(Path(path).resolve()).casefold() for path in producer_paths}
            units, sources, c_sources = [], [], {}
            for plan in self.plans:
                if target and plan.target.value != target:
                    continue
                if wanted is not None and str(Path(plan.producer_path).resolve()).casefold() not in wanted:
                    continue
                unit, unused = self._report_for_path(plan.producer_path, plan.target.value)
                current = next((item for item in report['units'] if item['component_id'] == plan.component_id
                                and item['target'] == plan.target.value), None)
                if (attempt is not None and
                        self._report_attempts.get(_plan_key(plan.target.value, plan.component_id)) is not attempt):
                    current = None
                if current is None:
                    current = dict(status='blocked', target=plan.target.value,
                                   component_id=plan.component_id, reasons=['candidate_unavailable'],
                                   publication_ref='', artifact_ids=[])
                units.append(current)
                if current['status'] != 'published':
                    continue
                reference = current['publication_ref']
                code = self.read_member(reference, plan.source_path).decode('utf-8')
                if plan.target.value == 'python':
                    sources.append(code)
                else:
                    c_sources[plan.component_id + '/' + plan.source_path] = code
                    if plan.header_path:
                        c_sources[plan.component_id + '/' + plan.header_path] = self.read_member(
                            reference, plan.header_path).decode('utf-8')
            ok = bool(units) and all(unit['status'] == 'published' for unit in units)
            if attempt is not None:
                attempt.status = 'succeeded' if ok else 'failed'
                attempt.references = tuple(unit['publication_ref'] for unit in units
                                           if unit['status'] == 'published')
            return dict(tool=tool_name, target=target or '', ok=ok, degraded=False,
                        requested_target_status='published' if ok else 'not_verified',
                        generated_source='\n\n'.join(sources), c_sources=c_sources,
                        source_file='', output_dir='', errors=[] if ok else ['delivery_blocked'],
                        warnings=[], delivery=dict(report, units=units,
                            delivery_status='published' if ok else
                                'partial' if any(unit['status'] == 'published' for unit in units) else 'blocked',
                            artifact_ids=[item for unit in units for item in unit['artifact_ids']]))

    def publish_wakeups(self, append):
        # A rebuildable UI notification, not a second publication authority.
        # The caller serializes its terminal/cancel boundary; commit facts remain
        # if its own event transaction fails. Retry uses stable outbox/IDs.
        with self._lock:
            pending = {item['id']: item for item in self._store.pending_outbox()}
            for commit in self._store.request_publications(self._authority):
                item = pending.get(commit['outbox']['id'])
                if item is None:
                    continue
                try:
                    value, snapshot = self._read(commit['key'])
                except RuntimeAuthorityError as error:
                    if error.code == 'publication_current_gate_blocked':
                        continue
                    raise
                artifacts = [dict(entry, revision=value['commit_revision'])
                             for entry in value['artifacts']]
                if append(item['id'], artifacts) is False:
                    continue
                self._store.acknowledge(self._authority._owner, item['id'], item['payload_hash'])

    def summary_text(self):
        report = self.report()
        return 'Recorded delivery decision: {}. Artifact references require a current access check: {}'.format(
            report['delivery_status'], ', '.join(report['artifact_ids']) or '(none)')

    def model_stream(self, source, *, owner=None):
        # Only the host consumer that performs the structured output projection
        # enters this scope. Nested analysis remains internal to that same run.
        from ..agent.runtime import RuntimeCore
        previous = getattr(self._local, 'model_projection', False)
        self._local.model_projection = True
        registered = isinstance(owner, RuntimeCore) and owner.execution_context is self.context
        if registered:
            with self._lock:
                self._model_owners.append(owner)
        try:
            yield from source
        finally:
            try:
                close = getattr(source, 'close', None)
                if callable(close):
                    close()
            finally:
                if registered:
                    with self._lock:
                        self._model_owners.remove(owner)
                self._local.model_projection = previous

    def model_projection_active(self, context=None, parent_scope=None):
        if self._closed or self._fenced:
            return False
        if getattr(self._local, 'model_projection', False):
            return True
        from ..agent.cancellation import CancellationScope
        if (not self.uses_context(context) or context.scope is self.context.scope
                or type(parent_scope) is not CancellationScope):
            return False
        with self._lock:
            owners = tuple(self._model_owners)
        # An internal child on another thread must retain both actual task
        # ancestry and the live host runtime's cancellation ancestry.
        with CancellationScope._callback_graph_lock:
            if parent_scope._closed or parent_scope._cancelled:
                return False
            node, seen = parent_scope, set()
            while node is not None and node not in seen:
                seen.add(node)
                if any(node is owner.scope and not node._closed and not node._cancelled
                       for owner in owners):
                    return True
                registration = node._parent_registration
                node = registration[0] if registration is not None else None
        return False

    def retain_model_output(self, kind, value):
        # Complete in-memory diagnostic history; never a publication or an
        # implicit truncation/eviction policy. It ends with this host service.
        with self._lock:
            self._model_audit.append((kind, value))

    def export_sdk(self):
        """Export only SDK bytes already covered by a current whole-bundle gate."""
        with self._lock:
            required = {'sdk/__init__.py', 'sdk/enums.py', 'sdk/dataclasses.py', 'sdk/helpers.py'}
            for commit in self._store.request_publications(self._authority):
                if commit['bundle']['candidate']['target'] != 'python':
                    continue
                value, snapshot = self._read(commit['key'])
                if required <= set(dict(snapshot.members)):
                    return self.export_bundle(commit['key']) / 'sdk'
            raise PublicationError('published_sdk_members_unavailable')

    def execute_cli_safely(self, kind, args, *, ai_runtime, config=None):
        try:
            return self.execute_cli(kind, args, ai_runtime=ai_runtime, config=config)
        except Exception as error:
            self.retain_model_output('cli_failure', error)
            try:
                self.finish()
                report = self.report()
            except Exception as terminal_error:
                self.retain_model_output('cli_terminal_failure', terminal_error)
                report = dict(status='failed', units=[], artifact_ids=[],
                              schema='published-delivery-report-v1')
            code = error.code if type(error) in (PublicationError, RuntimeAuthorityError) else 'delivery_failed'
            return dict(report, delivery_status='blocked', operation_error=code)

    def execute_cli(self, kind, args, *, ai_runtime, config=None):
        """Host-only injection into the real CLI paths; no credential bootstrap."""
        from ..composition.conversion import compose_conversion
        from ..contracts.targets import TargetLanguage
        _require(ai_runtime is not None, 'host_model_runtime_required')
        if getattr(args, 'no_ai', False) or config is not None and config.use_ai is False:
            _require(not ai_runtime.effective, 'host_model_policy_conflict')
        _require(config is None or not getattr(config, 'deps_first', False),
                 'unprojected_deps_first_cli_unsupported')
        for name in ('sdk_dir', 'sdk_cache', 'shared_sdk'):
            _require(getattr(args, name, None) is None, 'unqualified_shared_sdk_input')
        _require(not getattr(args, 'exec', False), 'legacy_host_execution_forbidden')
        application = compose_conversion(publication_service=self, ai_runtime=ai_runtime)
        target = getattr(args, 'target', None)
        if target is None and kind == 'topology':
            targets = {plan.target.value for plan in self.plans}
            _require(len(targets) == 1, 'explicit_topology_target_required')
            target = next(iter(targets))
        target = TargetLanguage(target or ('c' if getattr(args, 'emit_c', False) else 'python'))
        output = self.stage_directory('cli', kind)
        if kind == 'single':
            from ..pipeline.single_vi import SingleVIPipeline
            pipeline = SingleVIPipeline(output_dir=output, ai_runtime=ai_runtime)
            pipeline.bind_conversion_application(application)
            pipeline.run_target(Path(getattr(args, 'vi_path', getattr(args, 'path', ''))).resolve(),
                target, use_fixture=not getattr(args, 'no_fixture', True),
                export_ir=not getattr(args, 'no_ir', False))
        elif kind == 'combined':
            from ..pipeline.batch import BatchPipeline
            pipeline = BatchPipeline(output_dir=output, ai_runtime=ai_runtime)
            pipeline.bind_conversion_application(application)
            pipeline.run(Path(args.root).resolve(), target=target.value,
                         mode=getattr(args, 'mode', 'dev'), run_exec=False)
        elif kind == 'folder':
            from ..batch.orchestrator import BatchConverter
            pipeline = BatchConverter(config=config, ai_runtime=ai_runtime)
            pipeline.bind_conversion_application(application)
            pipeline.convert_folder(Path(args.path).resolve(), target, output,
                                    recursive=True if config is None else config.recursive)
        elif kind == 'topology':
            from ..graph.deps_first import load_pseudo_records
            from ..graph.project_scanner import ProjectScanner
            from ..output_layout import pseudo_dir
            from ..pipeline.topology_convert import TopologyConverter
            # The previous output is only an explicit input cache. It cannot
            # become an export or a qualification and is never modified here.
            pseudo, subvi = {}, {}
            for path, record in load_pseudo_records(pseudo_dir(Path(args.output).resolve())).items():
                if record.get('pseudo'):
                    pseudo[path] = record['pseudo']
                if record.get('subvi_info'):
                    subvi[path] = record['subvi_info']
            graph = ProjectScanner().scan(Path(args.root).resolve(), pseudocode_cache=pseudo or None)
            pipeline = TopologyConverter(output_dir=output, ai_runtime=ai_runtime)
            pipeline.bind_conversion_application(application)
            pipeline.convert_target(graph, pseudo, target=target, subvi_cache=subvi,
                                    use_fixture=False, run_exec=False,
                                    skip_converted=getattr(args, 'resume', False))
        else:
            raise PublicationError('unsupported_publication_cli')
        self.finish()
        return self.report()

    def safe_report_file(self):
        with self._lock:
            report = self.report()
            path = self.diagnostics / ('delivery-' + uuid.uuid4().hex + '.json')
            with path.open('x', encoding='utf-8') as stream:
                json.dump(report, stream, ensure_ascii=False, sort_keys=True)
            return path

    def close(self):
        with self._lock:
            if self._closed:
                return
            failure = None
            try:
                if self._fenced or self._authority._owner._fenced:
                    self._close_outcome = 'pending'
                else:
                    self._close_outcome = self.finish()
            except BaseException as error:
                failure = error
                self._close_outcome = 'pending'
                self._fenced = self._authority._owner._fenced = True
                self.retain_model_output('close_failure', error)
            finally:
                self.context.ledger._seal_state()
                try:
                    self.context.owner_resources.request_close_for(self.context.scope)
                finally:
                    # Keep the closed binding as a tombstone. Disposing a
                    # publication boundary must never activate a legacy exit.
                    self._closed = True
            if failure is not None:
                raise failure
