"""Host-owned process-local evidence custody, never a publication authority.

The composition root alone registers already qualified host providers and keeps
their writers. Producer code receives an EvidenceAuthority, not this owner.
Registration is a host trust decision, not a qualification inferred from a name,
type, UUID or hash. No production source/runner provider is installed here.
Guest code must remain outside this trusted host process; Python privacy is not
an OS security boundary. Records and revocations do not survive process loss.
"""
from __future__ import annotations

from dataclasses import dataclass, fields, replace
import hashlib
import json
import threading
from typing import Tuple
import uuid

from .bundle_store import BundleSnapshot, BundleStorageLimits, BundleStore
from .contracts import (
    CheckStatus, DeliveryDecision, DeliveryPolicy, DeliveryRequest,
    DeliveryStatus, FrozenBundle, RunIdentity, Target, TestSpec, ValidationEvidence,
)
from .gate import GateChecks, evaluate_delivery


_CHECKS = tuple(f.name for f in fields(GateChecks) if f.name != 'schema_version')
_DERIVED = frozenset(('bundle_current', 'evidence_trust'))
_CURRENT = frozenset(('source_current', 'dependencies_current', 'policy_current',
                      'authorization', 'run_current'))
_DOMAINS = frozenset(_CHECKS) - _DERIVED | {'execution'}
_RUNNER_DOMAINS = frozenset(('execution', 'target_build', 'entrypoints', 'assertions'))


class AuthorityError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _require(condition, code):
    if not condition:
        raise AuthorityError(code)


def _text(value):
    return (type(value) is str and 0 < len(value) <= 512
            and value == value.strip() and not any(ord(c) < 32 for c in value))


def _digest(value):
    return (type(value) is str and len(value) == 64
            and all(c in '0123456789abcdef' for c in value))


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def _hash(value):
    return hashlib.sha256(_json(value)).hexdigest()


def _names(values):
    return (type(values) is tuple and bool(values) and all(_text(x) for x in values)
            and len(set(values)) == len(values))


def _identities(values, width):
    _require(type(values) is tuple and all(
        type(x) is tuple and len(x) == width and all(_text(v) for v in x)
        and _digest(x[-1]) for x in values), 'invalid_input_identities')
    _require(len({x[0] for x in values}) == len(values), 'duplicate_input_identity')
    return tuple(sorted(values))


@dataclass(frozen=True)
class EvidenceLimits:
    max_records: int
    max_bytes: int

    def __post_init__(self):
        _require(all(type(x) is int and x > 0 for x in (
            self.max_records, self.max_bytes)), 'invalid_evidence_limits')


@dataclass(frozen=True)
class ExecutionObservation:
    started_at: str
    ended_at: str
    duration_seconds: float
    completed_case_ids: Tuple[str, ...]
    invoked_entrypoints: Tuple[str, ...]
    assertion_count: int
    comparison: CheckStatus
    cleanup: CheckStatus
    build: CheckStatus
    exit_code: int
    timed_out: bool
    canceled: bool

    def to_dict(self):
        return {f.name: (getattr(self, f.name).value
                        if type(getattr(self, f.name)) is CheckStatus
                        else getattr(self, f.name)) for f in fields(self)}


@dataclass(frozen=True)
class _Provider:
    name: str
    version: str
    implementation_hash: str
    qualification_ref: str
    qualification_hash: str
    domains: Tuple[str, ...]
    profiles: Tuple[str, ...]
    targets: Tuple[Target, ...]
    environments: Tuple[str, ...]

    def to_dict(self):
        return {f.name: ([target.value for target in self.targets] if f.name == 'targets'
                         else getattr(self, f.name)) for f in fields(self)}


def _allows(provider, policy, check):
    return (check in provider.domains and policy.support_profile in provider.profiles
            and policy.target in provider.targets
            and (check not in _RUNNER_DOMAINS
                 or (provider.qualification_hash == policy.runner_qualification_hash
                     and policy.environment_hash in provider.environments)))


@dataclass(frozen=True)
class _Fact:
    provider: str
    check: str
    status: CheckStatus

    def to_dict(self):
        return dict(provider=self.provider, check=self.check, status=self.status.value)


@dataclass(frozen=True)
class _Binding:
    frozen: FrozenBundle
    dependency_digest: str
    validation_key: str
    inputs: bytes


@dataclass(frozen=True)
class _Record:
    reference: str
    binding: _Binding
    run: RunIdentity
    facts: Tuple[_Fact, ...]
    execution: object
    execution_provider: str
    evidence: object
    core: bytes
    host_attempt_id: str = ''


@dataclass(frozen=True)
class EvidenceAssessment:
    snapshot: BundleSnapshot
    decision: DeliveryDecision
    authority_revision: int
    record_reference: str = ''


def _make_evidence(run, policy, suite, binding, observation, reference, core_hash):
    candidate = binding.frozen.candidate
    return ValidationEvidence(
        run, candidate.target, candidate.scope, candidate.component_id,
        candidate.material, candidate.bundle_hash, policy.policy_hash,
        binding.validation_key, suite, policy.runner_qualification_hash,
        policy.environment_hash, reference, core_hash,
        **{f.name: getattr(observation, f.name) for f in fields(observation)})


class _Writer:
    """Host capability with a root-approved check domain; never serialized."""

    def __init__(self, owner, provider):
        self._owner, self._provider = owner, provider

    def observe(self, attempt, check, status):
        return self._owner._observe(self, attempt, check, status)

    def execution(self, attempt, observation):
        return self._owner._execution(self, attempt, observation)

    def observe_current(self, authority, frozen, check, status):
        return self._owner._observe_current(self, authority, frozen, check, status)

    def set_current_run(self, run):
        return self._owner._set_current_run(self, run)


class HostEvidenceStore:
    """Explicit, bounded, append-only host observations with revocation views.

    Only the trusted root keeps this owner and its writers. A registered provider
    must already have been qualified outside this component. Production roots
    currently register none; fixture registrations prove only this mechanism.
    Limits count canonical event bytes/entries, not Python or native peak memory.
    Capacity failure fences the owner; it never evicts old facts or grants rights.
    """

    def __init__(self, bundle_store, bundle_limits, limits, *, runtime_store=None):
        _require(type(bundle_store) is BundleStore
                 and type(bundle_limits) is BundleStorageLimits
                 and type(limits) is EvidenceLimits, 'invalid_host_store')
        self._bundles, self._bundle_limits, self._limits = bundle_store, bundle_limits, limits
        self._lock = threading.RLock()
        self._providers, self._writers, self._attempts = {}, {}, {}
        self._active_providers = set()
        self._records, self._keys, self._current, self._runs = {}, {}, {}, {}
        self._run_contexts = {}
        self._revoked_providers, self._revoked_records, self._canceled = set(), set(), set()
        self._events, self._bytes, self._revision = [], 0, 0
        self._closed, self._fenced = False, False
        self._journal = runtime_store
        if runtime_store is not None:
            from .runtime_store import RuntimeAuthorityStore
            _require(type(runtime_store) is RuntimeAuthorityStore, 'invalid_runtime_store')
            runtime_store.attach(self)

    def _live(self):
        _require(not self._closed and not self._fenced, 'authority_unavailable')
        if self._journal is not None:
            self._journal.ensure_current(self)

    def _append(self, kind, value):
        payload = self._prepare_event(kind, value)
        if self._journal is not None:
            self._journal.append_host_event(self, payload)
        self._accept_event(payload)

    def _prepare_event(self, kind, value):
        self._live()
        payload = _json(dict(revision=self._revision + 1, kind=kind, value=value))
        if (len(self._events) >= self._limits.max_records
                or self._bytes + len(payload) > self._limits.max_bytes):
            self._fenced = True
            raise AuthorityError('evidence_capacity_fenced')
        return payload

    def _accept_event(self, payload):
        self._events.append(payload)
        self._bytes += len(payload)
        self._revision += 1

    def _restore_runtime(self, state, events):
        """Archive restoration is not provider/context enrollment."""
        _require(len(events) <= self._limits.max_records
                 and sum(map(len, events)) <= self._limits.max_bytes, 'evidence_capacity_fenced')
        self._events = list(events)
        self._bytes, self._revision = sum(map(len, events)), len(events)
        for name, raw in state['providers'].items():
            value = dict(raw)
            value['domains'], value['profiles'] = tuple(value['domains']), tuple(value['profiles'])
            value['targets'] = tuple(Target(target) for target in value['targets'])
            value['environments'] = tuple(value['environments'])
            self._providers[name] = _Provider(**value)
        self._revoked_providers = set(state['revoked_providers'])
        self._revoked_records = set(state['revoked_records'])
        self._canceled = {RunIdentity.from_dict(value) for value in state['canceled'].values()}
        retired = object()
        for value in state['contexts'].values():
            self._run_contexts[RunIdentity.from_dict(value['run'])] = (retired, value['request_id'])
        for reference, core in state['records'].items():
            _require(core['schema'] == 'host-evidence-core-v2', 'unknown_host_record_schema')
            inputs = core['inputs']
            binding = _Binding(FrozenBundle.from_dict(inputs['bundle']), inputs['dependency_digest'],
                               _hash(inputs), _json(inputs))
            run = RunIdentity.from_dict(core['original_run'])
            facts = tuple(_Fact(value['provider'], value['check'], CheckStatus(value['status']))
                          for value in core['checks'])
            raw = core['execution']
            observation = None
            if raw is not None:
                raw = dict(raw)
                for name in ('comparison', 'cleanup', 'build'):
                    raw[name] = CheckStatus(raw[name])
                for name in ('completed_case_ids', 'invoked_entrypoints'):
                    raw[name] = tuple(raw[name])
                observation = ExecutionObservation(**raw)
            wire = _json(core)
            policy, suite = DeliveryPolicy.from_dict(inputs['policy']), TestSpec.from_dict(inputs['suite'])
            evidence = (_make_evidence(run, policy, suite, binding, observation, reference,
                                       hashlib.sha256(wire).hexdigest()) if observation is not None else None)
            record = _Record(reference, binding, run, facts, observation, core['execution_provider'],
                             evidence, wire, core['host_attempt_id'])
            self._records[reference] = record
            self._keys.setdefault(binding.validation_key, []).append(reference)

    def _runtime_projection(self):
        """Compare the active mirror with the committed journal, not just a seq."""
        epoch = self._journal._binding._epoch
        attempts = {}
        for attempt in self._attempts.values():
            execution = attempt['execution']
            observed = (dict(key=attempt['binding'].validation_key,
                             provider=attempt['execution_provider'], observation=execution.to_dict(),
                             attempt_ref=attempt['reference']) if execution is not None else None)
            attempts[attempt['reference']] = dict(
                run=attempt['authority']._run.to_dict(), inputs=json.loads(attempt['binding'].inputs),
                checks=[fact.to_dict() for fact in attempt['facts'].values()], execution=observed,
                state='collecting', epoch=epoch)
        current = {}
        for (run, key, check), fact in self._current.items():
            current[_hash([run.to_dict(), key, check])] = dict(
                run=run.to_dict(), key=key, fact=fact.to_dict(), epoch=epoch)
        return dict(providers={name: provider.to_dict() for name, provider in self._providers.items()},
                    records={reference: json.loads(record.core) for reference, record in self._records.items()},
                    active=sorted(self._active_providers),
                    revoked_providers=sorted(self._revoked_providers),
                    revoked_records=sorted(self._revoked_records),
                    canceled={_hash(run.to_dict()): run.to_dict() for run in self._canceled},
                    contexts={_hash(run.to_dict()): dict(run=run.to_dict(), request_id=value[1])
                              for run, value in self._run_contexts.items()},
                    current_facts=current,
                    current_runs={key: dict(run=run.to_dict(), epoch=epoch) for key, run in self._runs.items()},
                    attempts=attempts)

    def register_provider(self, name, version, implementation_hash, qualification_ref,
                          qualification_hash, domains, profiles, *, targets, environments=()):
        """Root-only deployment operation, not a request or proof-import API."""
        _require(all(_text(x) for x in (name, version, qualification_ref))
                 and _digest(implementation_hash) and _digest(qualification_hash)
                 and _names(domains) and set(domains) <= _DOMAINS
                 and _names(profiles) and type(targets) is tuple and bool(targets)
                 and all(type(target) is Target for target in targets)
                 and len(set(targets)) == len(targets)
                 and type(environments) is tuple and all(_digest(x) for x in environments)
                 and len(set(environments)) == len(environments)
                 and (not set(domains) & _RUNNER_DOMAINS or bool(environments)),
                 'invalid_host_provider')
        provider = _Provider(name, version, implementation_hash, qualification_ref, qualification_hash,
                             tuple(sorted(domains)), tuple(sorted(profiles)),
                             tuple(sorted(targets, key=lambda target: target.value)), tuple(sorted(environments)))
        with self._lock:
            self._live()
            _require(name not in self._active_providers, 'provider_already_registered')
            old = self._providers.get(name)
            _require(old is None or old == provider and name not in self._revoked_providers,
                     'archived_provider_mismatch_or_revoked')
            self._append('host_provider_revalidated' if old is not None else 'host_provider', provider.to_dict())
            writer = _Writer(self, name)
            self._providers[name], self._writers[writer] = provider, name
            self._active_providers.add(name)
            return writer

    def authority(self, run, policy, suite, profiles, dependency_keys=(), *, execution_context=None):
        _require(type(run) is RunIdentity and type(policy) is DeliveryPolicy
                 and type(suite) is TestSpec, 'invalid_authority_plan')
        profiles = _identities(profiles, 3)
        dependency_keys = _identities(dependency_keys, 2)
        _require(bool(profiles), 'profiles_required')
        with self._lock:
            self._live()
            return EvidenceAuthority(self, run, policy, suite, profiles, dependency_keys,
                                     execution_context=execution_context)

    def _provider(self, writer, check):
        self._live()
        _require(type(writer) is _Writer and writer in self._writers
                 and writer._owner is self, 'unknown_host_writer')
        name = self._writers[writer]
        provider = self._providers[name]
        _require(name in self._active_providers and name not in self._revoked_providers
                 and check in provider.domains, 'provider_domain_or_revocation')
        return provider

    def _bind_context(self, run, context, request_id):
        with self._lock:
            self._live()
            old = self._run_contexts.get(run)
            _require(old is None or (old[0] is context and old[1] == request_id),
                     'run_context_already_bound')
            if old is None:
                self._append('run_context', dict(run=run.to_dict(), request_id=request_id))
                self._run_contexts[run] = (context, request_id)

    def _start(self, profile, target):
        with self._lock:
            self._live()
            providers = tuple(p for name, p in sorted(self._providers.items())
                              if name in self._active_providers and name not in self._revoked_providers and profile in p.profiles
                              and target in p.targets)
            return self._revision, providers

    def begin(self, authority, frozen):
        _require(type(authority) is EvidenceAuthority and authority._owner is self,
                 'foreign_authority')
        revision, providers = self._start(authority._policy.support_profile, authority.target)
        snapshot = self._bundles.read(frozen, self._bundle_limits)
        binding = authority._binding(snapshot, providers)
        with self._lock:
            self._live()
            _require(revision == self._revision, 'authority_state_changed')
            reference = uuid.uuid4().hex
            self._append('begin', dict(run=authority._run.to_dict(), inputs=json.loads(binding.inputs),
                                       attempt_ref=reference))
            token = object()
            self._attempts[token] = dict(authority=authority, binding=binding, reference=reference,
                                         facts={}, execution=None, execution_provider='')
            return token

    def _attempt(self, token):
        self._live()
        _require(token in self._attempts, 'unknown_host_attempt')
        return self._attempts[token]

    def _observe(self, writer, token, check, status):
        _require(type(check) is str and type(status) is CheckStatus, 'invalid_observation')
        with self._lock:
            provider = self._provider(writer, check)
            attempt = self._attempt(token)
            _require(_allows(provider, attempt['authority']._policy, check),
                     'provider_policy_scope_mismatch')
            fact = _Fact(provider.name, check, status)
            old = attempt['facts'].get(check)
            if old is not None:
                _require(old == fact, 'observation_already_recorded')
                return
            self._append('check', dict(key=attempt['binding'].validation_key, fact=fact.to_dict(),
                                       attempt_ref=attempt['reference']))
            attempt['facts'][check] = fact

    def _execution(self, writer, token, observation):
        _require(type(observation) is ExecutionObservation, 'invalid_execution_observation')
        with self._lock:
            provider = self._provider(writer, 'execution')
            attempt = self._attempt(token)
            _require(_allows(provider, attempt['authority']._policy, 'execution'),
                     'provider_policy_scope_mismatch')
            _require(attempt['execution'] is None, 'execution_already_recorded')
            # Existing exact contract performs timestamp/count/status/tuple validation.
            attempt['authority']._evidence(attempt['binding'], observation, 'validation', 'a' * 64)
            self._append('execution', dict(key=attempt['binding'].validation_key,
                                           provider=provider.name, observation=observation.to_dict(),
                                           attempt_ref=attempt['reference']))
            attempt['execution'], attempt['execution_provider'] = observation, provider.name

    def finish(self, token):
        with self._lock:
            attempt = self._attempt(token)
            authority, binding = attempt['authority'], attempt['binding']
            facts = tuple(attempt['facts'][name] for name in sorted(attempt['facts']))
            core = authority._core(binding, authority._run, facts, attempt['execution'],
                                   attempt['execution_provider'], attempt['reference'])
            reference = 'host-evidence:' + uuid.uuid4().hex
            evidence = (authority._evidence(binding, attempt['execution'], reference,
                                           hashlib.sha256(core).hexdigest())
                        if attempt['execution'] is not None else None)
            record = _Record(reference, binding, authority._run, facts, attempt['execution'],
                             attempt['execution_provider'], evidence, core, attempt['reference'])
            self._append('sealed_record', dict(reference=reference, core=json.loads(core)))
            self._records[reference] = record
            self._keys.setdefault(binding.validation_key, []).append(reference)
            del self._attempts[token]
            return reference

    def _observe_current(self, writer, authority, frozen, check, status):
        _require(check in _CURRENT and type(status) is CheckStatus, 'invalid_current_check')
        _require(type(authority) is EvidenceAuthority and authority._owner is self,
                 'foreign_authority')
        revision, providers = self._start(authority._policy.support_profile, authority.target)
        binding = authority._binding(self._bundles.read(frozen, self._bundle_limits), providers)
        with self._lock:
            provider = self._provider(writer, check)
            _require(revision == self._revision, 'authority_state_changed')
            _require(_allows(provider, authority._policy, check), 'provider_policy_scope_mismatch')
            fact = _Fact(provider.name, check, status)
            self._append('current_check', dict(run=authority._run.to_dict(),
                                              key=binding.validation_key, fact=fact.to_dict()))
            self._current[(authority._run, binding.validation_key, check)] = fact

    def _set_current_run(self, writer, run):
        _require(type(run) is RunIdentity, 'invalid_current_run')
        with self._lock:
            self._provider(writer, 'run_current')
            old = self._runs.get(run.run_id)
            _require(old is None or (run.generation >= old.generation
                                     and run.cancel_epoch >= old.cancel_epoch), 'run_regression')
            self._append('current_run', run.to_dict())
            self._runs[run.run_id] = run

    def cancel_run(self, run):
        _require(type(run) is RunIdentity, 'invalid_current_run')
        with self._lock:
            self._append('cancel', run.to_dict())
            self._canceled.add(run)

    def revoke_provider(self, name, reason):
        _require(_text(name) and _text(reason), 'invalid_revocation')
        with self._lock:
            self._live()
            _require(name in self._providers, 'unknown_host_provider')
            if name not in self._revoked_providers:
                self._append('revoke_provider', dict(provider=name, reason=reason))
                self._revoked_providers.add(name)

    def revoke_record(self, reference, reason):
        _require(_text(reference) and _text(reason), 'invalid_revocation')
        with self._lock:
            self._live()
            _require(reference in self._records, 'unknown_host_record')
            if reference not in self._revoked_records:
                self._append('revoke_record', dict(reference=reference, reason=reason))
                self._revoked_records.add(reference)

    def _view(self, authority, key, reference, revision):
        with self._lock:
            self._live()
            if reference is None:
                references = self._keys.get(key, ())
                reference = references[-1] if references else ''
            _require(type(reference) is str, 'invalid_record_reference')
            record = self._records.get(reference)
            return dict(revision=self._revision, unchanged=revision == self._revision,
                        record=record, revoked=reference in self._revoked_records,
                        current=tuple(self._current.get((authority._run, key, name)) for name in sorted(_CURRENT)),
                        run=self._runs.get(authority._run.run_id), canceled=authority._run in self._canceled)

    def _finish_view(self, revision, run):
        with self._lock:
            self._live()
            return revision == self._revision, run in self._canceled

    @property
    def audit_events(self):
        with self._lock:
            return tuple(self._events)

    def close(self):
        with self._lock:
            self._closed = True


class EvidenceAuthority:
    """Producer read port. Its owner/plan are selected by the trusted root.

    assess_candidate accepts only a frozen candidate and an optional lookup ID.
    It never imports producer checks, ValidationEvidence or a passed callback.
    Allowed is a current assessment, never an issued publication capability.
    """

    def __init__(self, owner, run, policy, suite, profiles, dependency_keys, *, execution_context=None):
        _require(type(owner) is HostEvidenceStore and type(run) is RunIdentity
                 and type(policy) is DeliveryPolicy and type(suite) is TestSpec,
                 'invalid_authority_plan')
        profiles = _identities(profiles, 3)
        dependency_keys = _identities(dependency_keys, 2)
        _require(bool(profiles), 'profiles_required')
        if execution_context is not None:
            from ..application.context import ExecutionContext
            _require(type(execution_context) is ExecutionContext, 'invalid_execution_context')
        self._owner, self._run, self._policy, self._suite = owner, run, policy, suite
        self._profiles, self._dependency_keys = profiles, dependency_keys
        self._context = execution_context
        self._request_id = execution_context.ledger.request_id if execution_context is not None else None
        owner._bind_context(run, execution_context, self._request_id)

    @property
    def target(self):
        return self._policy.target

    def uses_store(self, store):
        return self._owner._bundles is store

    def uses_context(self, context):
        return (self._context is not None and self._context is context
                and self._request_id == context.ledger.request_id)

    def _binding(self, snapshot, providers):
        candidate = snapshot.frozen.candidate
        _require(candidate.target is self._policy.target and candidate.scope is self._policy.scope,
                 'authority_target_scope_mismatch')
        value = dict(schema='host-validation-inputs-v1', bundle=snapshot.frozen.to_dict(),
                     dependency_digest=snapshot.dependency_digest,
                     dependency_keys=self._dependency_keys, policy=self._policy.to_dict(),
                     suite=self._suite.to_dict(), profiles=self._profiles,
                     providers=[p.to_dict() for p in providers])
        return _Binding(snapshot.frozen, snapshot.dependency_digest, _hash(value), _json(value))

    @staticmethod
    def _core(binding, run, facts, execution, provider, host_attempt_id):
        return _json(dict(schema='host-evidence-core-v2', inputs=json.loads(binding.inputs),
                          original_run=run.to_dict(), checks=[f.to_dict() for f in facts],
                          execution=execution.to_dict() if execution is not None else None,
                          execution_provider=provider, host_attempt_id=host_attempt_id))

    def _evidence(self, binding, observation, reference, core_hash, run=None):
        return _make_evidence(self._run if run is None else run, self._policy, self._suite,
                              binding, observation, reference, core_hash)

    def assess_candidate(self, frozen, receipt_ref=None):
        if self._owner._journal is not None:
            return self._owner._journal.observe_candidate(self, frozen, receipt_ref)
        return self._assess_candidate(frozen, receipt_ref)

    def _assess_candidate(self, frozen, receipt_ref=None, *, published_read=None):
        _require(type(frozen) is FrozenBundle
                 and (receipt_ref is None or _text(receipt_ref)), 'invalid_producer_reference')
        if self._context is not None:
            _require(self.uses_context(self._context), 'authority_context_changed')
        committed = False
        if published_read is not None:
            from .runtime_store import _PublicationRead
            _require(type(published_read) is _PublicationRead
                     and published_read.matches(self, frozen, receipt_ref), 'invalid_publication_access')
            committed = True
        epoch = self._context.scope.epoch() if self._context is not None and not committed else None
        revision, providers = self._owner._start(self._policy.support_profile, self.target)
        snapshot = self._owner._bundles.read(frozen, self._owner._bundle_limits)
        binding = self._binding(snapshot, providers)
        view = self._owner._view(self, binding.validation_key, receipt_ref, revision)
        candidate = frozen.candidate
        request = DeliveryRequest(self._run, candidate.target, candidate.scope,
                                  candidate.component_id, candidate.material,
                                  candidate.bundle_hash, self._policy.policy_hash,
                                  binding.validation_key, True, view['canceled'] and not committed)
        known = {p.name: p for p in providers}

        def qualified(fact, check):
            return (fact is not None and fact.check == check and fact.provider in known
                    and _allows(known[fact.provider], self._policy, check))

        checks = {name: CheckStatus.NOT_VERIFIED for name in _CHECKS}
        checks['bundle_current'] = CheckStatus.PASSED
        evidence, reference, extra = None, '', []
        record = view['record']
        if record is not None:
            valid = (not view['revoked'] and record.binding == binding
                     and record.core == self._core(record.binding, record.run, record.facts,
                                                   record.execution, record.execution_provider,
                                                   record.host_attempt_id))
            if valid:
                facts = {fact.check: fact for fact in record.facts}
                for name in set(_CHECKS) - _CURRENT - _DERIVED:
                    if qualified(facts.get(name), name):
                        checks[name] = facts[name].status
                evidence = record.evidence
                expected = (self._evidence(binding, record.execution, record.reference,
                                          hashlib.sha256(record.core).hexdigest(), record.run)
                            if record.execution is not None else None)
                if (evidence is not None and evidence == expected
                        and record.execution_provider in known
                        and _allows(known[record.execution_provider], self._policy, 'execution')):
                    checks['evidence_trust'] = CheckStatus.PASSED
                reference = record.reference
            else:
                extra.append('host_record_revoked_or_binding_changed')
        elif receipt_ref is not None:
            extra.append('host_record_unknown')
        for fact in view['current']:
            if fact is not None and qualified(fact, fact.check):
                checks[fact.check] = fact.status
        if view['run'] != self._run:
            checks['run_current'] = CheckStatus.NOT_VERIFIED
        decision = evaluate_delivery(request, candidate, self._policy, GateChecks(**checks), evidence)
        unchanged, canceled = self._owner._finish_view(view['revision'], self._run)
        if committed:
            canceled = False
        elif self._context is not None:
            _require(self.uses_context(self._context), 'authority_context_changed')
            canceled = canceled or not self._context.scope.accepts(epoch)
        if not view['unchanged'] or not unchanged:
            extra.append('authority_state_changed')
        if canceled:
            request = replace(request, canceled=True)
            decision = DeliveryDecision(request, DeliveryStatus.CANCELED, ('canceled',))
        elif extra:
            decision = DeliveryDecision(request, DeliveryStatus.BLOCKED,
                                        tuple(dict.fromkeys(decision.reasons + tuple(extra))))
        return EvidenceAssessment(snapshot, decision, view['revision'], reference)
