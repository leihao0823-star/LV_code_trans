"""Shared task accounting with scoped cancellation and actual resource release."""
from __future__ import annotations

import hashlib
import json
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Optional, Tuple

from lv_trans.contracts.budgets import (
    ACCOUNT_KINDS, BudgetPolicy, FiniteBudgetProfile, HTTP_ATTEMPT, RESOURCE,
    CONTEXT_ESTIMATOR, CONTEXT_OUTPUT_RESERVE_CHARS, default_finite_budget_profile,
)
from lv_trans.contracts.errors import require_count, require_text


class AdmissionRejected(InterruptedError):
    """No backend work started for this reservation."""


class ResourcePendingError(AdmissionRejected):
    """A physical owner has not completed; this is not a user cancellation."""


class TaskEndedError(AdmissionRejected):
    """Logical completion closes admission without proving resource exit."""


class BudgetExceeded(RuntimeError):
    def __init__(self, message, *, account=None):
        super().__init__(message)
        self.account = account


@dataclass(frozen=True, eq=False)
class Reservation:
    ledger: object = field(repr=False)
    scope: object = field(repr=False)
    kind: str
    amount: int
    epoch: Tuple[int, ...]

    @property
    def state(self):
        with self.ledger._lock:
            entry = self.ledger._reservations.get(self)
            return entry[4] if entry is not None else 'unknown'


class TaskLedger:
    """One lock linearizes reserve/begin/cancel; no IO occurs under it."""

    def __init__(self, request_id, *, generation=1, policy=None, finite_profile=None):
        require_text(request_id, 'request_id')
        require_count(generation, 'generation')
        self._request_id = request_id
        self._generation = generation
        if finite_profile is not None:
            if type(finite_profile) is not FiniteBudgetProfile:
                raise TypeError('Expected a FiniteBudgetProfile')
            if policy is not None and policy != finite_profile.accounts:
                raise ValueError('Finite profile must match the task account policy')
            policy = finite_profile.accounts
        self._finite_profile = finite_profile
        self._context_char_limit = finite_profile.context_chars if finite_profile is not None else None
        self._policy = policy if policy is not None else BudgetPolicy()
        self._lock = threading.RLock()
        self._counts = dict.fromkeys(ACCOUNT_KINDS, 0)
        self._reserved = dict.fromkeys(ACCOUNT_KINDS, 0)
        self._measures = dict.fromkeys(('request_bytes', 'response_bytes', 'context_chars',
                                       'output_chars', 'prompt_tokens', 'completion_tokens', 'total_tokens'))
        self._scopes = {}
        self._reservations = {}
        self._next_scope = 0
        self._terminal = False
        self._publication = None
        self._root = self._new_scope(None)

    @property
    def request_id(self):
        return self._request_id

    @property
    def generation(self):
        return self._generation

    @property
    def policy(self):
        return self._policy

    @property
    def root(self):
        return self._root

    @property
    def finite_profile(self):
        return self._finite_profile

    @property
    def budget_identity(self):
        if self.finite_profile is None:
            return self.policy.identity
        raw = json.dumps(dict(profile=self.finite_profile.to_dict(), estimator=CONTEXT_ESTIMATOR,
                              output_reserve_chars=CONTEXT_OUTPUT_RESERVE_CHARS), sort_keys=True,
                         ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
        return self.finite_profile.identity + ':' + hashlib.sha256(raw).hexdigest()

    def _new_scope(self, parent):
        with self._lock:
            self._next_scope += 1
            scope = LedgerScope(self, self._next_scope, parent)
            if parent is not None and parent not in self._scopes:
                raise ValueError('Unknown parent scope')
            self._scopes[scope] = [0, False, parent]
            return scope

    def _epoch(self, scope):
        if self._terminal:
            raise TaskEndedError('Task has logically ended')
        chain = []
        while scope is not None:
            if scope not in self._scopes:
                raise ValueError('Unknown task scope')
            epoch, cancelled, parent = self._scopes[scope]
            if cancelled:
                raise AdmissionRejected('Task scope cancelled')
            chain.append(epoch)
            scope = parent
        return tuple(chain)

    def reserve(self, kind, scope, amount=1):
        require_count(amount, 'amount')
        if scope.ledger is not self:
            raise ValueError('Scope belongs to another task')
        limit = self.policy.limit(kind)
        with self._lock:
            epoch = self._epoch(scope)
            if limit is not None and self._counts[kind] + self._reserved[kind] + amount > limit:
                raise BudgetExceeded('Task {} budget exhausted'.format(kind), account=kind)
            self._reserved[kind] += amount
            reservation = Reservation(self, scope, kind, amount, epoch)
            self._reservations[reservation] = [scope, kind, amount, epoch, 'reserved']
            return reservation

    def begin(self, reservation, expected_cancel_epoch=None):
        with self._lock:
            entry = self._reservations.get(reservation)
            if entry is not None and entry[4] == 'cancelled':
                entry[4] = 'rejected'
                raise AdmissionRejected('Task scope cancelled')
            if entry is not None and entry[4] == 'ended':
                raise TaskEndedError('Task has logically ended')
            if entry is None or entry[4] != 'reserved':
                raise ValueError('Reservation is not available')
            scope, kind, amount, reserved_epoch, state = entry
            try:
                epoch = self._epoch(scope)
                expected = reserved_epoch if expected_cancel_epoch is None else expected_cancel_epoch
                if epoch != expected:
                    raise AdmissionRejected('Cancellation epoch changed')
            except AdmissionRejected:
                self._reserved[kind] -= amount
                entry[4] = 'rejected'
                raise
            self._reserved[kind] -= amount
            self._counts[kind] += amount
            entry[4] = 'begun'
            return reservation

    def finish(self, reservation):
        with self._lock:
            entry = self._reservations.get(reservation)
            if entry is None:
                raise ValueError('Reservation belongs to another task')
            scope, kind, amount, epoch, state = entry
            if state == 'reserved':
                self._reserved[kind] -= amount
                entry[4] = 'aborted'
            elif state == 'begun':
                if kind == RESOURCE:
                    self._counts[RESOURCE] -= amount
                entry[4] = 'finished'

    def bind_publication(self, service):
        from ..delivery.publication import PublicationService
        if (type(service) is not PublicationService or service.context.ledger is not self
                or service.context.scope is not self.root
                or self._publication is not None and self._publication is not service):
            raise ValueError('Publication boundary must own this root task')
        with self._lock:
            self._epoch(self.root)
            if self._publication is not None and self._publication is not service:
                raise ValueError('Publication boundary must own this root task')
            if any(self._counts.values()) or any(self._reserved.values()):
                raise ValueError('Publication boundary must be accepted before task work')
            self._publication = service

    def cancel(self, scope=None):
        scope = self.root if scope is None else scope
        if self._publication is not None:
            return self._publication.cancel_scope(scope)
        return self._cancel_scope_state(scope)

    def _cancel_scope_state(self, scope=None):
        scope = self.root if scope is None else scope
        if scope.ledger is not self:
            raise ValueError('Scope belongs to another task')
        with self._lock:
            if scope not in self._scopes:
                raise ValueError('Unknown task scope')
            state = self._scopes[scope]
            if not state[1]:
                state[0] += 1
                state[1] = True
                for entry in self._reservations.values():
                    node = entry[0]
                    while node is not None and node is not scope:
                        node = self._scopes[node][2]
                    if node is scope and entry[4] == 'reserved':
                        self._reserved[entry[1]] -= entry[2]
                        entry[4] = 'cancelled'

    def seal(self):
        if self._publication is not None:
            return self._publication.seal_ledger()
        return self._seal_state()

    def _seal_state(self):
        with self._lock:
            self._terminal = True
            for entry in self._reservations.values():
                if entry[4] == 'reserved':
                    self._reserved[entry[1]] -= entry[2]
                    entry[4] = 'ended'

    def remaining(self, kind):
        """Available admissions after outstanding reservations across all scopes."""
        with self._lock:
            limit = self.policy.limit(kind)
            return None if limit is None else limit - self._counts[kind] - self._reserved[kind]

    def observation(self):
        with self._lock:
            return dict(self._counts)

    def measure(self, name, amount, scope=None, epoch=None):
        require_count(amount, name)
        if name not in self._measures:
            raise ValueError('Unknown task observation')
        with self._lock:
            if scope is not None:
                try:
                    if self._epoch(scope) != epoch:
                        return False
                except AdmissionRejected:
                    return False
            if (name == 'context_chars' and self._context_char_limit is not None
                    and (self._measures[name] or 0) + amount > self._context_char_limit):
                raise BudgetExceeded('Task context_chars budget exhausted', account='context_chars')
            self._measures[name] = (self._measures[name] or 0) + amount
            return True

    def measurements(self):
        with self._lock:
            return dict(self._measures)


@dataclass(frozen=True, eq=False)
class LedgerScope:
    ledger: TaskLedger = field(repr=False)
    identity: int
    parent: Optional[LedgerScope] = field(repr=False)

    @property
    def event(self):
        return _ScopeEvent(self)

    def child(self):
        return self.ledger._new_scope(self)

    def cancel(self):
        self.ledger.cancel(self)

    def epoch(self):
        with self.ledger._lock:
            return self.ledger._epoch(self)

    def accepts(self, epoch):
        try:
            return self.epoch() == epoch
        except AdmissionRejected:
            return False

    def begin(self, kind):
        return self.ledger.begin(self.ledger.reserve(kind, self))

    def record_model_attempt(self):
        return self.begin(HTTP_ATTEMPT)

    def is_descendant_of(self, ancestor):
        if self.ledger is not ancestor.ledger:
            return False
        with self.ledger._lock:
            node = self
            while node is not None:
                if node is ancestor:
                    return True
                node = self.ledger._scopes[node][2]
        return False


class _ScopeEvent:
    def __init__(self, scope):
        self.scope = scope

    def is_set(self):
        with self.scope.ledger._lock:
            node = self.scope
            while node is not None:
                state = self.scope.ledger._scopes[node]
                if state[1]:
                    return True
                node = state[2]
        return False


@dataclass(frozen=True)
class ResourceState:
    active: int
    pending: int
    unsupported: int


@dataclass(frozen=True, eq=False)
class ResourceLease:
    owner: ResourceLedger = field(repr=False)
    identity: int
    key: object = field(repr=False)
    probe: Callable = field(repr=False)
    reservation: Optional[Reservation] = field(repr=False)
    cancel_callback: Optional[Callable] = field(default=None, repr=False)

    @property
    def close_requested(self):
        with self.owner._lock:
            return self in self.owner._closing

    def request_close(self):
        with self.owner._lock:
            if self.owner._leases.get(self.identity) is self:
                self.owner._closing.add(self)

    def request_stop(self):
        with self.owner._lock:
            if self.owner._leases.get(self.identity) is not self or self in self.owner._stop_requested:
                return False
            self.owner._stop_requested.add(self)
            return True


class ResourceLedger:
    """Host-owned leases survive logical task completion and client recreation."""

    def __init__(self):
        self._lock = threading.RLock()
        self._leases = {}
        self._next = 0
        self._unsupported = set()
        self._closing = set()
        self._related = set()
        self._related_users = {}
        self._related_revision = 0
        self._persistent_related = set()
        self._stop_requested = set()
        self._calling_threads = {}
        self._borrowers = {}

    def track_owner_ledger(self, ledger):
        if ledger is not self:
            with self._lock:
                self._related.add(ledger)
                self._persistent_related.add(ledger)

    def register_owner_ledger(self, ledger):
        if ledger is not self:
            with self._lock:
                count, revision = self._related_users.get(ledger, (0, 0))
                self._related_revision += 1
                self._related_users[ledger] = (count + 1, self._related_revision)
                self._related.add(ledger)

    def release_owner_ledger(self, ledger):
        if ledger is not self:
            with self._lock:
                count, revision = self._related_users[ledger]
                self._related_revision += 1
                self._related_users[ledger] = (count - 1, self._related_revision)
            self.reap()

    def record_unsupported(self, owner):
        with self._lock:
            self._unsupported.add(owner)

    def reap(self, _seen=None):
        seen = set() if _seen is None else _seen
        if id(self) in seen:
            return
        seen.add(id(self))
        with self._lock:
            entries = tuple(self._leases.values())
        # Completion probes may acquire their owner's locks. Never nest them.
        released = []
        for lease in entries:
            try:
                if lease.close_requested and lease.probe() is True:
                    released.append(lease)
            except Exception:
                continue
        with self._lock:
            for lease in released:
                if (self._leases.get(lease.identity) is lease
                        and not any(entry[0] is lease for entry in self._borrowers.values())):
                    self._leases.pop(lease.identity)
                    self._closing.discard(lease)
                    self._stop_requested.discard(lease)
                    self._calling_threads.pop(lease, None)
                    if lease.reservation is not None:
                        lease.reservation.ledger.finish(lease.reservation)
            related = tuple(self._related)
        for ledger in related:
            ledger.reap(seen)
            with self._lock:
                registration = self._related_users.get(ledger)
                persistent = ledger in self._persistent_related
            if persistent or registration is None or registration[0] != 0:
                continue
            # No nested bank locks. A new registration changes the revision before
            # acquiring its lease, so an empty observation cannot prune that user.
            with ledger._lock:
                empty = not (ledger._leases or ledger._borrowers or ledger._related or ledger._unsupported)
            if empty:
                with self._lock:
                    if (ledger not in self._persistent_related
                            and self._related_users.get(ledger) == registration):
                        self._related.discard(ledger)
                        self._related_users.pop(ledger, None)

    def acquire(self, key, probe, scope=None, *, allow_borrow=False, cancel_callback=None):
        self.reap()
        with self._lock:
            if any(lease.key is key and lease.close_requested for lease in self._leases.values()):
                raise ResourcePendingError('Resource owner still pending')
            for lease in self._leases.values():
                if (allow_borrow and lease.key is key and lease.reservation is not None and scope is not None
                        and self._calling_threads.get(lease) == threading.get_ident()
                        and scope.is_descendant_of(lease.reservation.scope) and not lease.close_requested):
                    reservation = scope.ledger.begin(scope.ledger.reserve(RESOURCE, scope, 0))
                    borrowed = _BorrowedResourceLease(self, lease)
                    self._borrowers[borrowed] = (lease, reservation, cancel_callback)
                    return borrowed
            if allow_borrow and any(lease.key is key for lease in self._leases.values()):
                raise ResourcePendingError('Independent calls cannot borrow an active physical owner')
            limit = scope.ledger.policy.resource if scope is not None else None
            if limit is not None and len(self._leases) >= limit:
                raise BudgetExceeded('Owner resource capacity exhausted')
            reservation = scope.begin(RESOURCE) if scope is not None else None
            self._next += 1
            lease = ResourceLease(self, self._next, key, probe, reservation, cancel_callback)
            self._leases[lease.identity] = lease
            if allow_borrow:
                self._calling_threads[lease] = threading.get_ident()
            return lease

    def request_close_for(self, scope, _seen=None):
        seen = set() if _seen is None else _seen
        if id(self) in seen:
            return
        seen.add(id(self))
        with self._lock:
            entries = tuple(self._leases.values())
            related = tuple(self._related)
            borrowers = tuple(self._borrowers.items())
        for lease in entries:
            if lease.reservation is not None and lease.reservation.scope.is_descendant_of(scope):
                lease.request_close()
                if lease.request_stop() and lease.cancel_callback is not None:
                    try:
                        lease.cancel_callback()
                    except Exception:
                        pass  # Failed stop does not release an owner.
        for borrowed, (lease, reservation, callback) in borrowers:
            if reservation.scope.is_descendant_of(scope):
                with self._lock:
                    should_stop = borrowed in self._borrowers and borrowed not in self._stop_requested
                    if should_stop:
                        self._stop_requested.add(borrowed)
                if should_stop and callback is not None:
                    try:
                        callback()
                    except Exception:
                        pass
        for ledger in related:
            ledger.request_close_for(scope, seen)

    def observation(self, _seen=None):
        seen = set() if _seen is None else _seen
        if id(self) in seen:
            return ResourceState(0, 0, 0)
        seen.add(id(self))
        self.reap()
        with self._lock:
            entries = tuple(self._leases.values())
            unsupported = len(self._unsupported)
            related = tuple(self._related)
        states = [ledger.observation(seen) for ledger in related]
        return ResourceState(len(entries) + sum(state.active for state in states),
                             sum(lease.close_requested for lease in entries) + sum(state.pending for state in states),
                             unsupported + sum(state.unsupported for state in states))


@dataclass(frozen=True, eq=False)
class _BorrowedResourceLease:
    owner: ResourceLedger = field(repr=False)
    lease: ResourceLease = field(repr=False)

    def request_close(self):
        with self.owner._lock:
            entry = self.owner._borrowers.pop(self, None)
            self.owner._stop_requested.discard(self)
        if entry is not None:
            entry[1].ledger.finish(entry[1])


class ExecutionContext:
    def __init__(self, ledger=None, *, scope=None, owner_resources=None):
        self._ledger = ledger if ledger is not None else TaskLedger(uuid.uuid4().hex, finite_profile=default_finite_budget_profile())
        self._scope = scope if scope is not None else self.ledger.root
        if self.scope.ledger is not self.ledger:
            raise ValueError('Context scope belongs to another task')
        self._owner_resources = owner_resources if owner_resources is not None else ResourceLedger()
        self.snapshot = None
        self.snapshot_status = 'unsupported_internal_projection'
        self.authority_bound = False
        self._context_preparation = threading.local()

    @property
    def ledger(self):
        return self._ledger

    @property
    def scope(self):
        return self._scope

    @property
    def owner_resources(self):
        return self._owner_resources

    @contextmanager
    def preparing_context(self):
        previous = getattr(self._context_preparation, 'current', None)
        current = [0]
        self._context_preparation.current = current
        try:
            yield
        finally:
            self._context_preparation.current = previous

    def measure_context(self, amount, *, epoch=None):
        require_count(amount, 'context_chars')
        if epoch is None:
            try:
                epoch = self.scope.epoch()
            except AdmissionRejected:
                return False
        current = getattr(self._context_preparation, 'current', None)
        charged = current[0] if current is not None else 0
        accepted = self.ledger.measure('context_chars', max(0, amount - charged), self.scope, epoch)
        if accepted and current is not None:
            current[0] = max(charged, amount)
        return accepted

    def child(self):
        child = ExecutionContext(self.ledger, scope=self.scope.child(), owner_resources=self.owner_resources)
        child.snapshot = self.snapshot
        child.snapshot_status = self.snapshot_status
        return child

    def bind_cancellation(self, cancellation_scope):
        return cancellation_scope.register(self.cancel)

    def cancel(self):
        try:
            self.scope.cancel()
        finally:
            self.owner_resources.request_close_for(self.scope)
