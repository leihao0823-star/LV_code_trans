"""Owned runtime authority journal and transactional materialized state.

This is independent of Workbench business migrations. The creator binding is a
host-held process capability, not a serialized credential. A checkpoint/hash
only checks integrity; it cannot authenticate a supplied database or issuer.
Serialized files alone cannot restore creator/provider/context capabilities.
No service, VM, database migration or sender starts here.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import datetime
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid

from .bundle_store import BundleStore
from .contracts import DeliveryStatus, FrozenBundle, RunIdentity


_APP_ID = 0x4C565452
_FORMAT = 'runtime-authority-v1'
_ZERO = '0' * 64
_BINDING_KEY = object()
_READ_KEY = object()
_HOST_KINDS = frozenset((
    'host_provider', 'host_provider_revalidated', 'run_context', 'begin', 'check',
    'execution', 'sealed_record', 'current_check', 'current_run', 'cancel',
    'revoke_provider', 'revoke_record',
))
_DDL = (
    'CREATE TABLE authority_meta (slot INTEGER PRIMARY KEY CHECK(slot=1), '
    'store_id TEXT NOT NULL, format TEXT NOT NULL, epoch INTEGER NOT NULL, '
    'revision INTEGER NOT NULL, tip TEXT NOT NULL)',
    'CREATE TABLE authority_events (revision INTEGER PRIMARY KEY, event_key TEXT UNIQUE NOT NULL, '
    'event BLOB NOT NULL, previous TEXT NOT NULL, digest TEXT NOT NULL)',
    'CREATE TABLE authority_state (slot INTEGER PRIMARY KEY CHECK(slot=1), state BLOB NOT NULL)',
)


class RuntimeAuthorityError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _require(condition, code):
    if not condition:
        raise RuntimeAuthorityError(code)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def _hash(value):
    return hashlib.sha256(_json(value)).hexdigest()


def _text(value):
    return (type(value) is str and 0 < len(value) <= 512 and value == value.strip()
            and not any(ord(c) < 32 for c in value))


def _digest(value):
    return (type(value) is str and len(value) == 64
            and all(c in '0123456789abcdef' for c in value))


def _ticket(run):
    return _hash(run.to_dict() if type(run) is RunIdentity else run)


def _same_run(state, value, statuses):
    run = state['runs'].get(value['run']['run_id'])
    _require(run is not None and run['run'] == value['run']
             and run['epoch'] == state['epoch'] and run['status'] in statuses
             and run['revision'] == value['expected_revision']
             and not run['cancel_requested'] and _ticket(value['run']) not in state['canceled'],
             'run_revision_identity_or_state_changed')
    return run



def _request_state(state, run, expected_revision=None, *, writing=True):
    value = run.to_dict() if type(run) is RunIdentity else run
    item = state.get('requests', {}).get(value['run_id'])
    _require(item is not None and item['run'] == value and item['epoch'] == state['epoch'],
             'request_identity_or_epoch_changed')
    if writing:
        _require(item['status'] == 'running' and not item['cancel_requested']
                 and _ticket(value) not in state['canceled'], 'request_canceled_or_terminal')
    _require(expected_revision is None or item['revision'] == expected_revision,
             'request_revision_changed')
    return item


def _accepted_plan(authority, plan):
    return dict(producer_path=plan.producer_path, target=plan.target.value,
                scope=plan.scope.value, component_id=plan.component_id,
                material=plan.material.to_dict(), dependencies=plan.dependencies.to_dict(),
                source_path=plan.source_path, header_path=plan.header_path,
                auxiliary=[entry.to_dict() for entry, payload in plan.auxiliary],
                policy=authority._policy.to_dict(), suite=authority._suite.to_dict(),
                profiles=authority._profiles, dependency_keys=authority._dependency_keys)


def _plan_key(target, component):
    return _hash([target, component])


def _empty_state():
    return dict(epoch=0, providers={}, provider_epochs={}, records={}, revoked_providers={}, revoked_records={},
                contexts={}, attempts={}, current_facts={}, current_runs={}, canceled={},
                runs={}, units={}, commits={}, outbox={}, resource_holds={},
                observations=[])


def _reduce(state, event):
    """Replay actual committed commands, never a precomputed scenario recipe."""
    kind, value = event['kind'], event['value']
    if kind == 'runtime_epoch':
        _require(type(value) is dict and set(value) == {'epoch'}
                 and type(value['epoch']) is int and value['epoch'] == state['epoch'] + 1,
                 'epoch_sequence')
        state['epoch'] = value['epoch']
        for attempt in state['attempts'].values():
            if attempt['state'] == 'collecting':
                attempt['state'] = 'interrupted'
        for run in state['runs'].values():
            if run['status'] in ('accepted', 'running', 'prepared'):
                run['status'] = 'interrupted'
        for request in state.get('requests', {}).values():
            if request['status'] == 'running':
                request['status'] = 'interrupted'
        for hold in state['resource_holds'].values():
            if hold['pending']:
                hold['quarantined'] = True
    elif kind in ('host_provider', 'host_provider_revalidated'):
        old = state['providers'].get(value['name'])
        _require(old is None or old == value, 'provider_identity_changed')
        state['providers'][value['name']] = value
        state['provider_epochs'][value['name']] = state['epoch']
    elif kind == 'run_context':
        key = _ticket(value['run'])
        old = state['contexts'].get(key)
        _require(old is None or old == value, 'context_identity_changed')
        state['contexts'][key] = value
    elif kind == 'begin':
        reference = value['attempt_ref']
        _require(reference not in state['attempts'], 'duplicate_host_attempt')
        inputs = value['inputs']
        target = inputs['bundle']['candidate']['target']
        profile = inputs['policy']['support_profile']
        providers = [provider for name, provider in sorted(state['providers'].items())
                     if state['provider_epochs'][name] == state['epoch']
                     and name not in state['revoked_providers'] and target in provider['targets']
                     and profile in provider['profiles']]
        _require(inputs['providers'] == providers, 'host_input_qualifications_changed')
        state['attempts'][reference] = dict(run=value['run'], inputs=value['inputs'],
                                           checks=[], execution=None, state='collecting', epoch=state['epoch'])
    elif kind in ('check', 'execution'):
        attempt = state['attempts'].get(value['attempt_ref'])
        _require(attempt is not None and attempt['state'] == 'collecting', 'unknown_host_attempt')
        _require(value['key'] == _hash(attempt['inputs']), 'host_observation_input_mismatch')
        if kind == 'check':
            attempt['checks'].append(value['fact'])
        else:
            _require(attempt['execution'] is None, 'duplicate_execution')
            attempt['execution'] = value
    elif kind == 'sealed_record':
        core, reference = value['core'], value['reference']
        _require(reference not in state['records'], 'duplicate_host_record')
        attempt = state['attempts'].get(core['host_attempt_id'])
        _require(attempt is not None and attempt['state'] == 'collecting', 'unknown_host_attempt')
        _require(attempt['run'] == core['original_run'] and attempt['inputs'] == core['inputs'],
                 'host_record_input_mismatch')
        observed = attempt['execution']
        _require(core['schema'] == 'host-evidence-core-v2'
                 and core['checks'] == sorted(attempt['checks'], key=lambda fact: fact['check'])
                 and core['execution'] == (observed['observation'] if observed is not None else None)
                 and core['execution_provider'] == (observed['provider'] if observed is not None else ''),
                 'host_record_observations_mismatch')
        state['records'][reference] = core
        attempt['state'] = 'sealed'
    elif kind == 'current_check':
        key = _hash([value['run'], value['key'], value['fact']['check']])
        state['current_facts'][key] = dict(value, epoch=state['epoch'])
    elif kind == 'current_run':
        state['current_runs'][value['run_id']] = dict(run=value, epoch=state['epoch'])
    elif kind == 'cancel':
        state['canceled'][_ticket(value)] = value
        run = state['runs'].get(value['run_id'])
        if run is not None and run['run'] == value:
            run['cancel_requested'] = True
            run['revision'] += 1
            if run['status'] != 'committed':
                run['status'] = 'canceled'
        request = state.get('requests', {}).get(value['run_id'])
        if request is not None and request['run'] == value:
            request['cancel_requested'] = True
            request['cancel_revision'] = event['revision']
            request['revision'] += 1
            if request['status'] == 'running':
                request['status'] = 'canceled'
                request['terminal_count'] = 1
    elif kind == 'revoke_provider':
        _require(value['provider'] in state['providers'], 'unknown_provider')
        state['revoked_providers'][value['provider']] = value['reason']
    elif kind == 'revoke_record':
        _require(value['reference'] in state['records'], 'unknown_record')
        state['revoked_records'][value['reference']] = value['reason']
    elif kind == 'run_begin':
        key = value['run']['run_id']
        _require(key not in state['runs'], 'run_already_exists')
        _require(_ticket(value['run']) not in state['canceled'], 'run_canceled')
        _require(value['epoch'] == state['epoch'] and _digest(value['validation_key'])
                 and _text(value['fence']), 'run_binding_invalid')
        state['runs'][key] = dict(value, status='accepted', revision=1,
                                 cancel_requested=False, terminal_count=0)
    elif kind == 'unit_prepared':
        _require(value['reference'] not in state['units'], 'unit_already_exists')
        run = _same_run(state, value, ('accepted',))
        _require(value['bundle'] == run['bundle'] and value['validation_key'] == run['validation_key']
                 and value['fence'] == run['fence'] and value['epoch'] == state['epoch']
                 and type(value['members']) is list and bool(value['members'])
                 and len(set(value['members'])) == len(value['members']), 'unit_binding_invalid')
        state['units'][value['reference']] = value
        run['revision'] += 1
        run['status'] = 'prepared'
    elif kind == 'unit_committed':
        run = _same_run(state, value, ('prepared',))
        unit = state['units'].get(value['unit_ref'])
        _require(unit is not None and unit['run'] == value['run']
                 and unit['fence'] == run['fence'] and unit['epoch'] == state['epoch']
                 and value['bundle'] == unit['bundle'] and value['members'] == unit['members']
                 and value['record_ref'] in state['records']
                 and value['record_ref'] not in state['revoked_records']
                 and value['core_hash'] == _hash(state['records'][value['record_ref']])
                 and value['outbox']['payload_hash'] == _hash(value['outbox']['payload'])
                 and value['outbox']['payload']['bundle'] == value['bundle']
                 and value['outbox']['payload']['members'] == value['members'], 'commit_binding_invalid')
        _require(value['key'] not in state['commits'] and value['outbox']['id'] not in state['outbox'],
                 'duplicate_commit')
        state['commits'][value['key']] = value
        state['outbox'][value['outbox']['id']] = dict(value['outbox'])
        run['revision'] += 1
        run['status'], run['terminal_count'] = 'committed', 1
    elif kind == 'outbox_ack':
        item = state['outbox'][value['id']]
        _require(not item['acknowledged'] and item['payload_hash'] == value['payload_hash'],
                 'outbox_ack_mismatch')
        item['acknowledged'] = True
    elif kind == 'resource_hold':
        _require(value['id'] not in state['resource_holds'], 'resource_already_held')
        _require(value['epoch'] == state['epoch'] and _ticket(value['run']) not in state['canceled'],
                 'resource_run_not_current')
        state['resource_holds'][value['id']] = dict(value, pending=True, quarantined=False)
    elif kind == 'resource_exit':
        item = state['resource_holds'][value['id']]
        _require(item['pending'] and item['run'] == value['run']
                 and item['operation_id'] == value['operation_id'], 'resource_exit_mismatch')
        item['pending'], item['quarantined'] = False, False

    elif kind == 'request_accept':
        requests = state.setdefault('requests', {})
        run = value['run']
        _require(run['run_id'] not in requests and _ticket(run) not in state['canceled']
                 and value['epoch'] == state['epoch'] and bool(value['plans']),
                 'request_already_exists_or_canceled')
        requests[run['run_id']] = dict(value, revision=1, status='running',
                                       cancel_requested=False, terminal_count=0,
                                       units={}, scope_cancellations={})
    elif kind == 'request_capture':
        request = _request_state(state, value['run'])
        captures = request.setdefault('captures', {})
        _require(value['reference'] not in captures and value['plan_key'] in request['plans']
                 and not set(value['scope_path']) & set(request['scope_cancellations']),
                 'capture_scope_or_plan_changed')
        captures[value['reference']] = value
    elif kind == 'request_unit_prepared':
        request = _request_state(state, value['run'], value['expected_revision'])
        _require(value['reference'] not in state['units'] and value['plan_key'] in request['plans']
                 and not set(value['scope_path']) & set(request['scope_cancellations']),
                 'unit_ownership_or_scope_changed')
        capture = request.get('captures', {}).get(value['capture_ref'])
        _require(capture is not None and capture['bundle'] == value['bundle']
                 and capture['scope_path'] == value['scope_path']
                 and capture['plan_key'] == value['plan_key'], 'unit_capture_binding_changed')
        plan = request['plans'][value['plan_key']]
        candidate = value['bundle']['candidate']
        _require(all(candidate[name] == plan[name] for name in ('target', 'scope', 'component_id', 'material'))
                 and value['plan_hash'] == _hash(plan), 'unit_plan_changed')
        state['units'][value['reference']] = dict(value, status='prepared')
        request['units'][value['reference']] = 'prepared'
        request['revision'] += 1
    elif kind == 'request_unit_committed':
        request = _request_state(state, value['run'], value['expected_revision'])
        unit = state['units'].get(value['unit_ref'])
        _require(unit is not None and unit['run'] == value['run'] and unit['status'] == 'prepared'
                 and request['units'].get(value['unit_ref']) == 'prepared'
                 and not set(unit['scope_path']) & set(request['scope_cancellations'])
                 and value['bundle'] == unit['bundle'] and value['members'] == unit['members']
                 and value['files'] == unit['files'] and value['plan_key'] == unit['plan_key']
                 and value['record_ref'] in state['records'] and value['record_ref'] not in state['revoked_records']
                 and value['core_hash'] == _hash(state['records'][value['record_ref']]),
                 'request_unit_binding_changed')
        _require(value['key'] not in state['commits'] and value['outbox']['id'] not in state['outbox']
                 and value['outbox']['payload_hash'] == _hash(value['outbox']['payload'])
                 and value['outbox']['payload']['artifacts'] == value['artifacts'],
                 'request_commit_or_outbox_changed')
        state['commits'][value['key']] = value
        state['outbox'][value['outbox']['id']] = dict(value['outbox'])
        unit['status'] = request['units'][value['unit_ref']] = 'committed'
        request['revision'] += 1
    elif kind == 'request_scope_cancel':
        request = _request_state(state, value['run'], writing=False)
        for token in value['scope_tokens']:
            _require(_text(token), 'invalid_scope_token')
            request['scope_cancellations'][token] = event['revision']
        request['revision'] += 1
    elif kind == 'request_finish':
        request = _request_state(state, value['run'], value['expected_revision'])
        _require(value['outcome'] in ('completed', 'partial', 'blocked', 'failed'),
                 'invalid_request_outcome')
        request['status'] = value['outcome']
        request['revision'] += 1
        request['terminal_count'] = 1
    elif kind == 'candidate_observed':
        state['observations'].append(value)
    else:
        raise RuntimeAuthorityError('unknown_authority_event')
    return state


@dataclass(frozen=True)
class RuntimeLimits:
    max_events: int
    max_event_bytes: int
    max_state_bytes: int
    max_database_bytes: int
    timeout_seconds: float

    def __post_init__(self):
        _require(all(type(x) is int and x > 0 for x in (
            self.max_events, self.max_event_bytes, self.max_state_bytes, self.max_database_bytes))
            and type(self.timeout_seconds) in (int, float) and math.isfinite(self.timeout_seconds)
            and self.timeout_seconds > 0, 'invalid_runtime_limits')


@dataclass(frozen=True)
class RuntimeCheckpoint:
    store_id: str
    revision: int
    digest: str

    def __post_init__(self):
        _require(_text(self.store_id) and type(self.revision) is int and self.revision >= 0
                 and _digest(self.digest), 'invalid_checkpoint')



class _PublicationRead:
    """Ephemeral root read grant created only inside an authority read snapshot."""
    def __init__(self, key, store, authority, commit):
        _require(key is _READ_KEY, 'publication_root_required')
        self._store, self._authority, self._commit = store, authority, commit
        self._active = True

    def matches(self, authority, frozen, reference):
        return (self._active and authority is self._authority
                and authority._owner is self._store._owner and self._store._db.in_transaction
                and self._commit['run'] == authority._run.to_dict()
                and self._commit['bundle'] == frozen.to_dict()
                and self._commit['record_ref'] == reference)


class _HostBinding:
    def __init__(self, key, path, identity, store_id):
        _require(key is _BINDING_KEY, 'host_creator_required')
        self._key, self._path, self._identity, self._store_id = key, path, identity, store_id
        self._owner, self._epoch = None, None
        self._lock = threading.RLock()
        self._physical = {}
        self._tip = RuntimeCheckpoint(store_id, 0, _ZERO)
        self._pending_tip = None

    @property
    def path(self):
        return self._path

    @property
    def identity(self):
        return self._identity

    @property
    def store_id(self):
        return self._store_id


def _constructor_cleanup(error, *owned):
    failures = []
    for item in owned:
        if item is not None:
            try:
                item.close()
            except BaseException as cleanup:
                failures.append(cleanup)
    if failures:
        BaseException.__dict__['__dict__'].__get__(error)['runtime_cleanup_errors'] = tuple(failures)


def _connection_limits(db, limits):
    page_size = db.execute('PRAGMA page_size').fetchone()[0]
    _require(limits.max_database_bytes >= page_size * 8, 'database_limit_too_small')
    db.execute('PRAGMA max_page_count=' + str(limits.max_database_bytes // page_size))


class RuntimeAuthorityStore:
    """One owned SQLite write sequence for host facts and publication state.

    All active writer/ExecutionContext capabilities remain process-local. New
    epochs retain audit records but interrupt old work and quarantine pending
    holds. Rehydrating JSON never enrolls a provider or restores a context.
    """

    def __init__(self, binding, connection, anchor, limits):
        _require(type(binding) is _HostBinding and binding._key is _BINDING_KEY,
                 'host_creator_required')
        self._binding, self._db, self._anchor, self._limits = binding, connection, anchor, limits
        self._lock = threading.RLock()
        self._owner = None
        self._epoch = None
        self._closed, self._fenced = False, False
        self._close_attempted = False
        self.cleanup_error = None

    @classmethod
    def create(cls, path, limits):
        _require(type(limits) is RuntimeLimits, 'invalid_runtime_limits')
        path = BundleStore._path(path)
        BundleStore._sidecars(path)
        anchor = path.open('xb+')
        db = None
        try:
            identity = BundleStore._file_identity(path.lstat())
            BundleStore._sidecars(path)
            db = sqlite3.connect(str(path), isolation_level=None, timeout=0, check_same_thread=False)
            db.execute('PRAGMA journal_mode=DELETE')
            db.execute('PRAGMA synchronous=FULL')
            _connection_limits(db, limits)
            db.execute('BEGIN IMMEDIATE')
            for statement in _DDL:
                db.execute(statement)
            store_id = uuid.uuid4().hex
            db.execute('INSERT INTO authority_meta VALUES (1,?,?,0,0,?)', (store_id, _FORMAT, _ZERO))
            db.execute('INSERT INTO authority_state VALUES (1,?)', (_json(_empty_state()),))
            db.execute('PRAGMA application_id=' + str(_APP_ID))
            db.execute('PRAGMA user_version=1')
            db.execute('COMMIT')
            result = cls(_HostBinding(_BINDING_KEY, path, identity, store_id), db, anchor, limits)
            with result._binding._lock:
                result._verify()
            return result
        except BaseException as error:
            _constructor_cleanup(error, db, anchor)
            raise

    @classmethod
    def open_owned(cls, binding, limits):
        _require(type(binding) is _HostBinding and binding._key is _BINDING_KEY
                 and type(limits) is RuntimeLimits, 'host_creator_required')
        path = BundleStore._path(binding.path)
        BundleStore._sidecars(path)
        _require(BundleStore._file_identity(path.lstat()) == binding.identity, 'authority_file_changed')
        anchor = path.open('rb+')
        db = None
        try:
            db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, isolation_level=None,
                                 timeout=0, check_same_thread=False)
            db.execute('PRAGMA synchronous=FULL')
            _connection_limits(db, limits)
            result = cls(binding, db, anchor, limits)
            with result._binding._lock:
                result._verify()
            return result
        except BaseException as error:
            _constructor_cleanup(error, db, anchor)
            raise

    @property
    def host_binding(self):
        return self._binding

    def _file(self, allow_journal=False):
        _require(not self._closed and not self._fenced, 'runtime_authority_unavailable')
        path = self._binding.path
        _require(BundleStore._file_identity(path.lstat()) == self._binding.identity
                 == BundleStore._file_identity(os.fstat(self._anchor.fileno())),
                 'authority_file_changed')
        _require(path.stat().st_size <= self._limits.max_database_bytes, 'database_limit')
        BundleStore._sidecars(path, allow_journal=allow_journal)

    def _verify(self, expected=None):
        if self._db.in_transaction:
            return self._verify_snapshot(expected)
        self._db.execute('BEGIN')
        try:
            result = self._verify_snapshot(expected)
            self._db.execute('COMMIT')
            return result
        except BaseException:
            self._rollback()
            raise

    def _verify_snapshot(self, expected=None):
        self._file(allow_journal=self._db.in_transaction)
        deadline = time.monotonic() + self._limits.timeout_seconds
        objects = self._db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY name LIMIT 6").fetchall()
        wanted = [('table', name, name, sql) for name, sql in zip(
            ('authority_meta', 'authority_events', 'authority_state'), _DDL)]
        wanted.append(('index', 'sqlite_autoindex_authority_events_1', 'authority_events', None))
        _require(objects == sorted(wanted, key=lambda row: row[1]), 'unknown_authority_schema')
        _require(self._db.execute('PRAGMA application_id').fetchone() == (_APP_ID,)
                 and self._db.execute('PRAGMA user_version').fetchone() == (1,)
                 and self._db.execute('PRAGMA journal_mode').fetchone() == ('delete',),
                 'unknown_authority_schema')
        _require(self._db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'authority_integrity')
        meta = self._db.execute('SELECT * FROM authority_meta LIMIT 2').fetchall()
        _require(len(meta) == 1 and meta[0][:3] == (1, self._binding.store_id, _FORMAT),
                 'authority_identity')
        _, store_id, _, epoch, revision, tip = meta[0]
        _require(type(revision) is int and 0 <= revision <= self._limits.max_events
                 and type(epoch) is int and epoch >= 0 and _digest(tip), 'authority_endpoint')
        rows = self._db.execute('SELECT revision,event_key,previous,digest,typeof(event),length(event) '
                                'FROM authority_events ORDER BY revision LIMIT ?',
                                (self._limits.max_events + 1,)).fetchall()
        _require(len(rows) == revision, 'authority_event_gap')
        state, previous, events = _empty_state(), _ZERO, []
        for index, row in enumerate(rows, 1):
            _require(time.monotonic() <= deadline, 'authority_check_timeout')
            sequence, key, prior, digest, kind, size = row
            _require(sequence == index and _text(key) and kind == 'blob'
                     and size <= self._limits.max_event_bytes and prior == previous, 'authority_event_corrupt')
            raw = self._db.execute('SELECT event FROM authority_events WHERE revision=?', (index,)).fetchone()[0]
            event = json.loads(raw)
            _require(type(event) is dict and set(event) == {'revision', 'kind', 'value'}
                     and type(event['revision']) is int and event['revision'] == index
                     and type(event['kind']) is str and type(event['value']) is dict and _json(event) == raw
                     and digest == _hash([index, key, event, prior]), 'authority_event_corrupt')
            state = _reduce(state, event)
            events.append(raw)
            previous = digest
        _require(previous == tip and state['epoch'] == epoch, 'authority_endpoint')
        stored = self._db.execute('SELECT slot,typeof(state),length(state) FROM authority_state LIMIT 2').fetchall()
        _require(len(stored) == 1 and stored[0][:2] == (1, 'blob')
                 and stored[0][2] <= self._limits.max_state_bytes, 'authority_state_limit')
        wire = self._db.execute('SELECT state FROM authority_state WHERE slot=1').fetchone()[0]
        _require(wire == _json(state), 'authority_projection_mismatch')
        checkpoint = RuntimeCheckpoint(store_id, revision, tip)
        _require(checkpoint == self._binding._tip or checkpoint == self._binding._pending_tip,
                 'host_endpoint_unrecognized')
        _require(expected is None or type(expected) is RuntimeCheckpoint and checkpoint == expected,
                 'external_checkpoint_mismatch')
        self._file(allow_journal=self._db.in_transaction)
        if self._binding._pending_tip is not None:
            self._binding._tip = checkpoint
            self._binding._pending_tip = None
        return state, checkpoint, tuple(events)

    def _rollback(self):
        try:
            if self._db.in_transaction:
                self._db.execute('ROLLBACK')
                self._binding._pending_tip = None
        except BaseException as error:
            self._fenced, self.cleanup_error = True, error

    def _write(self, raw, key, *, expected_revision, expected_epoch):
        state, checkpoint, events = self._verify()
        _require(checkpoint.revision == expected_revision and state['epoch'] == expected_epoch,
                 'authority_revision_or_epoch_changed')
        _require(_text(key) and len(raw) <= self._limits.max_event_bytes, 'event_limit')
        event = json.loads(raw)
        _require(event['revision'] == expected_revision + 1
                 and event['revision'] <= self._limits.max_events, 'authority_event_gap_or_limit')
        updated = _reduce(state, event)
        wire = _json(updated)
        _require(len(wire) <= self._limits.max_state_bytes, 'state_limit')
        digest = _hash([event['revision'], key, event, checkpoint.digest])
        self._db.execute('INSERT INTO authority_events VALUES (?,?,?,?,?)',
                         (event['revision'], key, raw, checkpoint.digest, digest))
        self._db.execute('UPDATE authority_state SET state=? WHERE slot=1', (wire,))
        self._db.execute('UPDATE authority_meta SET epoch=?,revision=?,tip=? WHERE slot=1',
                         (updated['epoch'], event['revision'], digest))
        self._binding._pending_tip = RuntimeCheckpoint(self._binding.store_id, event['revision'], digest)
        return updated

    def _commit(self):
        self._db.execute('COMMIT')
        if self._binding._pending_tip is not None:
            self._binding._tip = self._binding._pending_tip
            self._binding._pending_tip = None

    def attach(self, owner):
        from .authority import HostEvidenceStore
        _require(type(owner) is HostEvidenceStore, 'host_owner_required')
        with self._binding._lock, self._lock:
            old = self._binding._owner
            _require(old is None or old._closed or old._fenced, 'active_host_owner')
            self._db.execute('BEGIN IMMEDIATE')
            try:
                state, checkpoint, events = self._verify()
                raw = _json(dict(revision=checkpoint.revision + 1, kind='runtime_epoch',
                                 value=dict(epoch=state['epoch'] + 1)))
                updated = self._write(raw, 'epoch:' + str(state['epoch'] + 1),
                                      expected_revision=checkpoint.revision, expected_epoch=state['epoch'])
                self._commit()
            except BaseException:
                self._rollback()
                raise
            self._owner, self._epoch = owner, updated['epoch']
            try:
                owner._restore_runtime(updated, events + (raw,))
            except BaseException:
                owner._fenced, owner._closed = True, True
                self._owner = None
                raise
            self._binding._owner, self._binding._epoch = owner, self._epoch

    def ensure_current(self, owner):
        _require(owner is self._binding._owner and owner._journal._binding is self._binding,
                 'foreign_host_owner')
        with self._binding._lock, self._lock:
            state, checkpoint, events = self._verify()
            _require(state['epoch'] == self._binding._epoch and checkpoint.revision == owner._revision
                     and events == tuple(owner._events), 'authority_mirror_stale')
            actual = json.loads(_json(owner._runtime_projection()))
            expected = dict(providers=state['providers'], records=state['records'],
                            active=sorted(name for name, epoch in state['provider_epochs'].items()
                                          if epoch == state['epoch']),
                            revoked_providers=sorted(state['revoked_providers']),
                            revoked_records=sorted(state['revoked_records']),
                            canceled=state['canceled'], contexts=state['contexts'],
                            current_facts={key: value for key, value in state['current_facts'].items()
                                           if value['epoch'] == state['epoch']},
                            current_runs={key: value for key, value in state['current_runs'].items()
                                          if value['epoch'] == state['epoch']},
                            attempts={key: value for key, value in state['attempts'].items()
                                      if value['epoch'] == state['epoch'] and value['state'] == 'collecting'})
            if actual != expected:
                owner._fenced = True
                raise RuntimeAuthorityError('authority_projection_stale')

    def append_host_event(self, owner, raw):
        _require(owner is self._owner and owner._journal is self, 'foreign_host_owner')
        event = json.loads(raw)
        _require(event['kind'] in _HOST_KINDS, 'host_event_kind_required')
        with self._binding._lock, self._lock:
            self._db.execute('BEGIN IMMEDIATE')
            try:
                self._write(raw, 'host:' + str(event['revision']),
                            expected_revision=owner._revision, expected_epoch=self._epoch)
                self._commit()
            except BaseException:
                self._rollback()
                owner._fenced = True
                raise

    def checkpoint(self):
        with self._binding._lock, self._lock:
            self._db.execute('BEGIN')
            try:
                state, checkpoint, events = self._verify()
                self._db.execute('COMMIT')
                return checkpoint
            except BaseException:
                self._rollback()
                raise

    def _command(self, owner, build):
        # Same lock order as host observations. build is private implementation,
        # never an extension point for guest validation/passed callbacks.
        with owner._lock, self._binding._lock, self._lock:
            _require(owner is self._owner and owner._journal is self, 'foreign_host_owner')
            owner._live()
            self._db.execute('BEGIN IMMEDIATE')
            committed = False
            try:
                owner._live()
                state, tip, events = self._verify()
                kind, value, key, result = build(state)
                if kind is None:
                    self._db.execute('ROLLBACK')
                    return result
                raw = owner._prepare_event(kind, value)
                self._write(raw, key, expected_revision=owner._revision, expected_epoch=self._epoch)
                self._commit()
                committed = True
                owner._accept_event(raw)
                return result
            except BaseException as error:
                # COMMIT may have succeeded even if its reply was lost. Never
                # advertise rollback/rights from an uncertain connection.
                uncertain = committed or not self._db.in_transaction
                self._rollback()
                if (uncertain or isinstance(error, sqlite3.Error)
                        or isinstance(error, RuntimeAuthorityError) and error.code in (
                            'event_limit', 'authority_event_gap_or_limit', 'state_limit', 'database_limit')):
                    owner._fenced = True
                raise

    def _authority(self, authority, require_context=True):
        from .authority import EvidenceAuthority
        _require(type(authority) is EvidenceAuthority and authority._owner is self._owner
                 and authority._owner._journal is self
                 and (not require_context or authority._context is not None)
                 and (authority._context is None or authority.uses_context(authority._context)),
                 'bound_host_authority_required')
        return authority._owner


    def accept_request(self, bindings):
        """Root-only accepted parent; all targets/components share one ticket."""
        from .bundle_store import BundleCapturePlan
        _require(type(bindings) is tuple and bool(bindings)
                 and all(type(row) is tuple and len(row) == 2 for row in bindings), 'invalid_request_plan')
        first = bindings[0][0]
        owner = self._authority(first)
        plans = {}
        for authority, plan in bindings:
            _require(self._authority(authority) is owner and type(plan) is BundleCapturePlan
                     and authority._run == first._run and authority._context is first._context
                     and plan.target is authority.target and plan.scope is authority._policy.scope,
                     'request_plan_context_mismatch')
            key = _plan_key(plan.target.value, plan.component_id)
            _require(key not in plans, 'duplicate_request_unit_plan')
            plans[key] = _accepted_plan(authority, plan)
        def build(state):
            value = dict(run=first._run.to_dict(), request_id=first._context.ledger.request_id,
                         epoch=state['epoch'], plans=plans)
            old = state.get('requests', {}).get(first._run.run_id)
            if old is not None:
                _require(all(old[name] == json.loads(_json(item)) for name, item in value.items()),
                         'accepted_request_plan_changed')
                return None, None, None, old['revision']
            first._context.scope.epoch()
            return 'request_accept', value, 'request:' + _ticket(first._run), 1
        return self._command(owner, build)

    def request_publications(self, authority):
        owner = self._authority(authority)
        with owner._lock, self._binding._lock, self._lock:
            owner._live()
            state, tip, events = self._verify()
            request = _request_state(state, authority._run, writing=False)
            values = [value for value in state['commits'].values()
                      if value.get('request_key') == authority._run.run_id
                      and value['run'] == authority._run.to_dict()
                      and request['units'].get(value['unit_ref']) == 'committed']
            return tuple(json.loads(_json(value)) for value in
                         sorted(values, key=lambda value: value['commit_revision']))

    def request_info(self, authority):
        owner = self._authority(authority)
        with owner._lock, self._binding._lock, self._lock:
            owner._live()
            state, tip, events = self._verify()
            return json.loads(_json(_request_state(state, authority._run, writing=False)))

    def request_assessment_history(self, authority, *, limit=25):
        """Read committed assessment observations, never reissue their decision."""
        _require(type(limit) is int and 0 <= limit <= 25, 'invalid_history_limit')
        owner = self._authority(authority)
        with owner._lock, self._binding._lock, self._lock:
            owner._live()
            state, tip, events = self._verify()
            request = _request_state(state, authority._run, writing=False)
            rows, total = [], 0
            for value in reversed(state['observations']):
                if value['run'] != authority._run.to_dict():
                    continue
                candidate = value['bundle']['candidate']
                if _plan_key(candidate['target'], candidate['component_id']) not in request['plans']:
                    continue
                total += 1
                if len(rows) < limit:
                    rows.append(dict(target=candidate['target'], component_id=candidate['component_id'],
                        revision=value['assessed_revision'], status=value['decision']['status'],
                        reasons=list(value['decision']['reasons'])))
            return rows, total

    def capture_request_unit(self, authority, plan, frozen, context):
        from ..application.context import ExecutionContext
        from .publication import PublicationService
        owner = self._authority(authority)
        _require(type(context) is ExecutionContext and context.ledger is authority._context.ledger
                 and type(context.ledger._publication) is PublicationService
                 and context.ledger._publication._store is self
                 and context.scope.is_descendant_of(authority._context.scope),
                 'actual_host_capture_context_required')
        service = context.ledger._publication
        with service._lock:
            epoch = context.scope.epoch()
            scope_path = service.scope_path(context.scope)
            def build(state):
                request = _request_state(state, authority._run)
                key = _plan_key(plan.target.value, plan.component_id)
                _require(request['plans'].get(key) == json.loads(_json(_accepted_plan(authority, plan))),
                         'capture_plan_changed')
                owner._bundles.read(frozen, owner._bundle_limits)
                _require(context.scope.accepts(epoch), 'capture_scope_changed')
                reference = 'host-capture:' + uuid.uuid4().hex
                value = dict(reference=reference, run=authority._run.to_dict(),
                             plan_key=key, bundle=frozen.to_dict(), scope_path=list(scope_path),
                             scope_epoch=epoch)
                return 'request_capture', value, reference, reference
            return self._command(owner, build)

    def prepare_request_unit(self, authority, plan, frozen, capture_ref, *, expected_revision):
        from .bundle_store import BundleCapturePlan
        owner = self._authority(authority)
        _require(type(plan) is BundleCapturePlan and type(frozen) is FrozenBundle
                 and _text(capture_ref)
                 and type(expected_revision) is int, 'invalid_request_unit')
        def build(state):
            request = _request_state(state, authority._run, expected_revision)
            plan_key = _plan_key(plan.target.value, plan.component_id)
            capture = request.get('captures', {}).get(capture_ref)
            _require(capture is not None and capture['bundle'] == frozen.to_dict()
                     and capture['plan_key'] == plan_key, 'host_capture_required')
            scope_path = capture['scope_path']
            accepted = request['plans'].get(plan_key)
            _require(accepted is not None and accepted == json.loads(_json(_accepted_plan(authority, plan))),
                     'request_plan_changed')
            snapshot = owner._bundles.read(frozen, owner._bundle_limits)
            candidate = frozen.candidate.to_dict()
            _require(all(candidate[name] == accepted[name] for name in ('target', 'scope', 'component_id', 'material'))
                     and snapshot.dependencies.to_dict() == accepted['dependencies'],
                     'bundle_outside_accepted_plan')
            generated = [(entry['role'], entry['relative_path']) for entry in candidate['files']
                         if entry['role'] in ('source', 'header')]
            expected_generated = [('source', accepted['source_path'])]
            if accepted['header_path'] is not None:
                expected_generated.append(('header', accepted['header_path']))
            auxiliary = [entry for entry in candidate['files'] if entry['role'] not in ('source', 'header')]
            _require(sorted(generated) == sorted(expected_generated)
                     and sorted(auxiliary, key=_hash) == sorted(accepted['auxiliary'], key=_hash),
                     'bundle_outside_accepted_plan')
            revision, providers = owner._start(authority._policy.support_profile, authority.target)
            binding = authority._binding(snapshot, providers)
            ref = 'prepared-request-unit:' + uuid.uuid4().hex
            value = dict(reference=ref, run=authority._run.to_dict(), expected_revision=expected_revision,
                         plan_key=plan_key, plan_hash=_hash(accepted), bundle=frozen.to_dict(),
                         validation_key=binding.validation_key, scope_path=list(scope_path), capture_ref=capture_ref,
                         members=sorted(node.node_id for node in snapshot.dependencies.nodes),
                         files=candidate['files'])
            return 'request_unit_prepared', value, ref, ref
        return self._command(owner, build)

    def commit_request_unit(self, authority, unit_ref, *, expected_revision, idempotency_key):
        owner = self._authority(authority)
        _require(_text(unit_ref) and _text(idempotency_key)
                 and type(expected_revision) is int, 'invalid_request_commit')
        intent = dict(run=authority._run.to_dict(), unit_ref=unit_ref,
                      expected_revision=expected_revision, idempotency_key=idempotency_key)
        request_hash = _hash(intent)
        def build(state):
            old = state['commits'].get(idempotency_key)
            if old is not None:
                _require(old['request_hash'] == request_hash, 'idempotency_payload_changed')
                return None, None, None, json.loads(_json(old))
            request = _request_state(state, authority._run, expected_revision)
            unit = state['units'].get(unit_ref)
            _require(unit is not None and unit['run'] == intent['run']
                     and request['units'].get(unit_ref) == 'prepared'
                     and not set(unit['scope_path']) & set(request['scope_cancellations']),
                     'request_unit_ownership_or_scope_changed')
            result = authority._assess_candidate(FrozenBundle.from_dict(unit['bundle']))
            _require(result.decision.status is DeliveryStatus.ALLOWED, 'delivery_gate_blocked')
            _require(result.decision.request.validation_key == unit['validation_key'],
                     'request_unit_inputs_changed')
            accepted = request['plans'][unit['plan_key']]
            _require(accepted['policy'] == authority._policy.to_dict()
                     and accepted['suite'] == authority._suite.to_dict(), 'request_authority_plan_changed')
            record = owner._records[result.record_reference]
            artifacts = [dict(artifact_id='published-artifact:' + _hash([
                self._binding.store_id, intent['run'], idempotency_key, entry['relative_path']]),
                target=unit['bundle']['candidate']['target'], component_id=unit['bundle']['candidate']['component_id'],
                member=entry['relative_path'], role=entry['role'], size_bytes=entry['size'],
                sha256=entry['sha256']) for entry in unit['files']]
            payload = dict(run=intent['run'], bundle=unit['bundle'], members=unit['members'],
                           artifacts=artifacts, record_ref=record.reference,
                           core_hash=hashlib.sha256(record.core).hexdigest())
            outbox = dict(id='publication:' + _hash([self._binding.store_id, idempotency_key]),
                          payload=payload, payload_hash=_hash(payload), acknowledged=False)
            value = dict(intent, key=idempotency_key, request_key=authority._run.run_id,
                         request_hash=request_hash, plan_key=unit['plan_key'],
                         bundle=unit['bundle'], members=unit['members'], files=unit['files'],
                         artifacts=artifacts, scope_path=unit['scope_path'],
                         record_ref=record.reference, core_hash=payload['core_hash'], outbox=outbox,
                         published_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                         commit_revision=owner._revision + 1)
            return 'request_unit_committed', value, 'commit:' + _hash(idempotency_key), json.loads(_json(value))
        return self._command(owner, build)

    def cancel_request_scope(self, authority, scope_tokens):
        owner = self._authority(authority)
        _require(type(scope_tokens) is tuple and bool(scope_tokens)
                 and all(_text(token) for token in scope_tokens), 'invalid_request_scope')
        def build(state):
            request = _request_state(state, authority._run, writing=False)
            fresh = [token for token in scope_tokens if token not in request['scope_cancellations']]
            if not fresh:
                return None, None, None, False
            value = dict(run=authority._run.to_dict(), scope_tokens=fresh)
            return 'request_scope_cancel', value, 'scope-cancel:' + uuid.uuid4().hex, True
        return self._command(owner, build)

    def finish_request(self, authority, *, expected_revision, outcome):
        owner = self._authority(authority)
        _require(type(expected_revision) is int and outcome in ('completed', 'partial', 'blocked', 'failed'),
                 'invalid_request_finish')
        def build(state):
            request = _request_state(state, authority._run, writing=False)
            if request['status'] != 'running':
                _require(request['status'] == outcome, 'request_terminal_changed')
                return None, None, None, False
            value = dict(run=authority._run.to_dict(), expected_revision=expected_revision, outcome=outcome)
            return 'request_finish', value, 'request-terminal:' + _ticket(authority._run), True
        return self._command(owner, build)

    def begin_run(self, authority, frozen, *, fence):
        """Root command in the isolated namespace; no execution is started."""
        owner = self._authority(authority)
        _require(type(frozen) is FrozenBundle and _text(fence), 'invalid_run_binding')
        def build(state):
            revision, providers = owner._start(authority._policy.support_profile, authority.target)
            snapshot = owner._bundles.read(frozen, owner._bundle_limits)
            binding = authority._binding(snapshot, providers)
            value = dict(run=authority._run.to_dict(), bundle=frozen.to_dict(),
                         validation_key=binding.validation_key, fence=fence, epoch=state['epoch'])
            old = state['runs'].get(authority._run.run_id)
            if old is not None:
                _require(all(old[k] == v for k, v in value.items()), 'run_binding_changed')
                return None, None, None, old['revision']
            return 'run_begin', value, 'run:' + _ticket(authority._run), 1
        return self._command(owner, build)

    def prepare_unit(self, authority, frozen, members, *, expected_revision):
        """Prepare the entire declared file graph, not a qualified real VI SCC."""
        owner = self._authority(authority)
        _require(type(frozen) is FrozenBundle and type(members) is tuple and bool(members)
                 and all(_text(x) for x in members) and len(set(members)) == len(members)
                 and type(expected_revision) is int, 'invalid_unit')
        def build(state):
            snapshot = owner._bundles.read(frozen, owner._bundle_limits)
            declared = sorted(node.node_id for node in snapshot.dependencies.nodes)
            _require(sorted(members) == declared, 'incomplete_declared_unit')
            run = _same_run(state, dict(run=authority._run.to_dict(),
                                        expected_revision=expected_revision), ('accepted',))
            _require(run['bundle'] == frozen.to_dict(), 'run_bundle_changed')
            ref = 'prepared-unit:' + uuid.uuid4().hex
            value = dict(reference=ref, run=authority._run.to_dict(), epoch=state['epoch'],
                         fence=run['fence'], expected_revision=expected_revision,
                         validation_key=run['validation_key'], bundle=frozen.to_dict(),
                         members=sorted(members), files=[entry.to_dict() for entry in frozen.candidate.files])
            return 'unit_prepared', value, ref, ref
        return self._command(owner, build)

    def commit_unit(self, authority, unit_ref, *, expected_revision, idempotency_key):
        """Recheck actual bytes/custody in the same authority write transaction.

        Cancellation is serialized by cancel_run in this namespace. Integrating
        existing engine cancellation is a separate consumer migration; a scope
        checkpoint alone is not advertised as that durable integration.
        """
        owner = self._authority(authority)
        _require(_text(unit_ref) and _text(idempotency_key)
                 and type(expected_revision) is int, 'invalid_commit')
        intent = dict(run=authority._run.to_dict(), unit_ref=unit_ref,
                      expected_revision=expected_revision, idempotency_key=idempotency_key)
        request_hash = _hash(intent)
        def build(state):
            old = state['commits'].get(idempotency_key)
            if old is not None:
                _require(old['request_hash'] == request_hash, 'idempotency_payload_changed')
                return None, None, None, json.loads(_json(old))
            run = _same_run(state, intent, ('prepared',))
            unit = state['units'].get(unit_ref)
            _require(unit is not None and unit['run'] == intent['run']
                     and unit['fence'] == run['fence'] and unit['epoch'] == state['epoch'],
                     'foreign_or_stale_unit')
            frozen = FrozenBundle.from_dict(unit['bundle'])
            result = authority._assess_candidate(frozen)
            _require(result.decision.status is DeliveryStatus.ALLOWED, 'delivery_gate_blocked')
            _require(result.decision.request.validation_key == run['validation_key'], 'run_inputs_changed')
            record = owner._records[result.record_reference]
            payload = dict(run=intent['run'], bundle=unit['bundle'], members=unit['members'],
                           files=unit['files'], record_ref=record.reference,
                           core_hash=hashlib.sha256(record.core).hexdigest())
            outbox = dict(id='publication:' + _hash([self._binding.store_id, idempotency_key]),
                          payload=payload, payload_hash=_hash(payload), acknowledged=False)
            value = dict(intent, key=idempotency_key, request_hash=request_hash,
                         bundle=unit['bundle'], members=unit['members'], files=unit['files'],
                         record_ref=record.reference, core_hash=payload['core_hash'], outbox=outbox,
                         published_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                         commit_revision=owner._revision + 1)
            return 'unit_committed', value, 'commit:' + _hash(idempotency_key), json.loads(_json(value))
        return self._command(owner, build)

    def cancel_run(self, authority):
        owner = self._authority(authority)
        with owner._lock:
            owner._live()
            if authority._run not in owner._canceled:
                owner.cancel_run(authority._run)

    def pending_outbox(self):
        """Stable wake-up payloads only. No sender or external exactly-once claim."""
        with self._binding._lock, self._lock:
            state, tip, events = self._verify()
            return tuple(json.loads(_json(item)) for key, item in sorted(state['outbox'].items())
                         if not item['acknowledged'])


    def hold_resource(self, authority, lease):
        """Persist an existing exact host lease; never acquire/create a worker."""
        from ..application.context import ResourceLease
        owner = self._authority(authority)
        _require(type(lease) is ResourceLease and lease.owner is authority._context.owner_resources
                 and lease.reservation is not None
                 and lease.reservation.scope.is_descendant_of(authority._context.scope),
                 'actual_resource_lease_required')
        with lease.owner._lock:
            _require(lease.owner._leases.get(lease.identity) is lease and not lease.close_requested,
                     'resource_lease_not_active')
        def build(state):
            for item in state['resource_holds'].values():
                captured = self._binding._physical.get(item['id'])
                if captured is lease and item['pending']:
                    _require(item['run'] == authority._run.to_dict(), 'resource_lease_already_bound')
                    return None, None, None, item['id']
            limit = authority._context.ledger.policy.resource
            _require(limit is None or sum(item['pending'] for item in state['resource_holds'].values()) < limit,
                     'resource_capacity_quarantined')
            ref = 'resource:' + uuid.uuid4().hex
            value = dict(id=ref, run=authority._run.to_dict(), epoch=state['epoch'],
                         operation_id=uuid.uuid4().hex)
            return 'resource_hold', value, ref, ref
        with owner._lock, self._binding._lock:
            reference = self._command(owner, build)
            self._binding._physical[reference] = lease
            return reference

    def observe_resource_exit(self, owner, reference):
        _require(_text(reference), 'invalid_resource_reference')
        with self._binding._lock:
            lease = self._binding._physical.get(reference)
        _require(lease is not None, 'resource_physical_identity_unavailable')
        # The operation-specific probe runs without authority/SQL/account locks.
        _require(lease.close_requested and lease.probe() is True, 'resource_still_pending')
        def build(state):
            item = state['resource_holds'].get(reference)
            _require(item is not None and self._binding._physical.get(reference) is lease,
                     'resource_physical_identity_changed')
            if not item['pending']:
                return None, None, None, False
            value = dict(id=reference, run=item['run'], operation_id=item['operation_id'])
            return 'resource_exit', value, 'exit:' + _hash(reference), True
        return self._command(owner, build)

    def acknowledge(self, owner, item_id, payload_hash):
        _require(_text(item_id) and _digest(payload_hash), 'invalid_outbox_ack')
        def build(state):
            item = state['outbox'].get(item_id)
            _require(item is not None and item['payload_hash'] == payload_hash, 'outbox_ack_mismatch')
            if item['acknowledged']:
                return None, None, None, False
            value = dict(id=item_id, payload_hash=payload_hash)
            return 'outbox_ack', value, 'ack:' + _hash(item_id), True
        return self._command(owner, build)

    def observe_candidate(self, authority, frozen, receipt_ref=None):
        """Persist a real assessment, never import a caller's decision DTO."""
        owner = self._authority(authority, require_context=False)
        def build(state):
            result = authority._assess_candidate(frozen, receipt_ref)
            value = dict(run=authority._run.to_dict(), bundle=frozen.to_dict(),
                         decision=result.decision.to_dict(), record_ref=result.record_reference,
                         assessed_revision=result.authority_revision)
            return ('candidate_observed', value, 'observation:' + uuid.uuid4().hex,
                    result)
        return self._command(owner, build)

    def read_committed_audit(self, key, bundle_store, limits):
        """Host historical audit only; not an export or execution grant."""
        _require(_text(key) and type(bundle_store) is BundleStore, 'invalid_publication_read')
        with self._binding._lock, self._lock:
            self._db.execute('BEGIN')
            try:
                state, tip, events = self._verify()
                value = state['commits'].get(key)
                _require(value is not None, 'publication_missing')
                snapshot = bundle_store.read(FrozenBundle.from_dict(value['bundle']), limits)
                _require(value['files'] == [entry.to_dict() for entry in snapshot.frozen.candidate.files],
                         'publication_members_changed')
                self._db.execute('COMMIT')
                return json.loads(_json(value)), snapshot
            except BaseException:
                self._rollback()
                raise


    def read_publication(self, authority, key):
        """Current consumer read: historical commit alone grants no access."""
        owner = self._authority(authority)
        _require(_text(key), 'invalid_publication_read')
        with owner._lock, self._binding._lock, self._lock:
            owner._live()
            self._db.execute('BEGIN')
            try:
                state, tip, events = self._verify()
                value = state['commits'].get(key)
                _require(value is not None and value['run'] == authority._run.to_dict(),
                         'publication_run_mismatch')
                frozen = FrozenBundle.from_dict(value['bundle'])
                read = None
                if 'request_key' in value:
                    request = _request_state(state, authority._run, writing=False)
                    _require(request['units'].get(value['unit_ref']) == 'committed',
                             'publication_not_committed_in_request')
                    read = _PublicationRead(_READ_KEY, self, authority, value)
                try:
                    result = authority._assess_candidate(frozen, value['record_ref'], published_read=read)
                finally:
                    if read is not None:
                        read._active = False
                _require(result.decision.status is DeliveryStatus.ALLOWED
                         and value['core_hash'] == hashlib.sha256(owner._records[value['record_ref']].core).hexdigest(),
                         'publication_current_gate_blocked')
                self._db.execute('COMMIT')
                return json.loads(_json(value)), result.snapshot
            except BaseException:
                self._rollback()
                raise

    def create_projection(self, path, expected_tip):
        """New diagnostic bytes only; never replace authority or resume work."""
        _require(type(expected_tip) is RuntimeCheckpoint, 'external_checkpoint_required')
        with self._binding._lock, self._lock:
            state, tip, events = self._verify(expected_tip)
            wire = _json(dict(schema='runtime-diagnostic-v1', checkpoint=tip.__dict__, state=state,
                              execution_authorized=False, public_export_allowed=False))
            _require(len(wire) <= self._limits.max_state_bytes, 'projection_limit')
            path = BundleStore._path(path)
            _require(path != self._binding.path, 'authority_overwrite_forbidden')
            with path.open('xb') as stream:
                stream.write(wire)
            return hashlib.sha256(wire).hexdigest()

    def diagnostic(self, expected_tip=None):
        """Integrity/projection report only; never an issuer or execution grant."""
        with self._binding._lock, self._lock:
            try:
                self._db.execute('BEGIN')
                state, tip, events = self._verify(expected_tip)
                self._db.execute('COMMIT')
                return dict(action='projection_verified', state=state, checkpoint=tip,
                            execution_authorized=False, public_export_allowed=False)
            except (ValueError, KeyError, TypeError, RecursionError, OSError, sqlite3.Error) as error:
                self._rollback()
                return dict(action='recovery_pending', reason=getattr(error, 'code', type(error).__name__),
                            execution_authorized=False, public_export_allowed=False)

    def close(self):
        with self._binding._lock, self._lock:
            if self._closed:
                return
            _require(not self._close_attempted, 'runtime_close_failed')
            self._close_attempted, self._fenced = True, True
            if self._owner is not None and self._owner._journal is self:
                self._owner._fenced = True
            errors = []
            for owned in (self._db, self._anchor):
                try:
                    owned.close()
                except BaseException as error:
                    errors.append(error)
            if errors:
                self.cleanup_error = errors[0]
                raise errors[0]
            self._closed = True

    def __enter__(self):
        self._file()
        return self

    def __exit__(self, kind, error, traceback):
        try:
            self.close()
        except BaseException as cleanup:
            if error is None:
                raise
            BaseException.__dict__['__dict__'].__get__(error)['runtime_cleanup_errors'] = (cleanup,)
