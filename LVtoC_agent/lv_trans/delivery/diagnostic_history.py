"""Opt-in reads of externally pinned diagnostic exports; never restore authority.

The host must retain the digest/checkpoint and conversation binding separately
from the export. A file or HTTP request cannot nominate its own trusted pin.
No credential, issuer, writer, epoch or execution capability is created here.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re

from .bundle_store import BundleStore
from .runtime_store import RuntimeCheckpoint, RuntimeLimits, _require, _json, _plan_key


@dataclass(frozen=True)
class DiagnosticHistoryBinding:
    conversation_id: str
    request_id: str
    path: str
    sha256: str
    checkpoint: RuntimeCheckpoint
    limits: RuntimeLimits

    def __post_init__(self):
        _require(all(type(value) is str and 0 < len(value) <= 128 for value in
                     (self.conversation_id, self.request_id)), 'invalid_history_identity')
        _require(type(self.path) is str and Path(self.path).is_absolute(), 'invalid_history_path')
        _require(type(self.sha256) is str and re.fullmatch(r'[a-f0-9]{64}', self.sha256),
                 'external_history_digest_required')
        _require(type(self.checkpoint) is RuntimeCheckpoint and type(self.limits) is RuntimeLimits,
                 'external_history_checkpoint_required')
        RuntimeCheckpoint(**self.checkpoint.__dict__)
        RuntimeLimits(**self.limits.__dict__)


def read_diagnostic_history(binding, conversation_id, request_id):
    """Read the same bounded bytes that are hashed, with identity checked twice."""
    _require(type(binding) is DiagnosticHistoryBinding, 'external_history_binding_required')
    binding = DiagnosticHistoryBinding(**binding.__dict__)
    _require((conversation_id, request_id) == (binding.conversation_id, binding.request_id),
             'history_request_mismatch')
    path = BundleStore._path(binding.path)
    with path.open('rb') as stream:
        before = os.fstat(stream.fileno())
        identity = BundleStore._file_identity(before)
        _require(identity == BundleStore._file_identity(path.lstat()), 'history_file_changed')
        _require(before.st_size <= binding.limits.max_state_bytes, 'history_byte_limit')
        raw = stream.read(before.st_size + 1)
        _require(len(raw) == before.st_size
                 and hashlib.sha256(raw).hexdigest() == binding.sha256, 'history_digest_mismatch')
        _require(identity == BundleStore._file_identity(os.fstat(stream.fileno()))
                 == BundleStore._file_identity(path.lstat()), 'history_file_changed')
    value = json.loads(raw)
    _require(type(value) is dict and set(value) == {'schema', 'checkpoint', 'state',
                 'execution_authorized', 'public_export_allowed'} and _json(value) == raw
             and value['schema'] == 'runtime-diagnostic-v1'
             and value['execution_authorized'] is False and value['public_export_allowed'] is False
             and value['checkpoint'] == binding.checkpoint.__dict__, 'invalid_history_export')
    state = value['state']
    _require(type(state) is dict and type(state.get('requests')) is dict
             and type(state.get('observations')) is list, 'invalid_history_state')
    _require(len(state['requests']) <= binding.limits.max_events
             and len(state['observations']) <= binding.limits.max_events, 'history_event_limit')
    requests = [item for item in state['requests'].values() if type(item) is dict
                and item.get('request_id') == request_id]
    _require(len(requests) == 1, 'history_request_missing_or_ambiguous')
    request = requests[0]
    _require(type(request.get('plans')) is dict and type(request.get('run')) is dict,
             'invalid_history_request')
    rows, total, previous_revision = [], 0, binding.checkpoint.revision
    for item in reversed(state['observations']):
        _require(type(item) is dict, 'invalid_history_observation')
        if item.get('run') != request['run']:
            continue
        candidate = item['bundle']['candidate']
        _require(type(candidate) is dict and candidate.get('target') in ('python', 'c')
                 and type(candidate.get('component_id')) is str, 'invalid_history_candidate')
        key = _plan_key(candidate['target'], candidate['component_id'])
        if key not in request['plans']:
            continue
        revision = item['assessed_revision']
        decision = item['decision']
        _require(type(revision) is int and 0 <= revision <= previous_revision
                 and type(decision) is dict
                 and decision.get('status') in ('allowed', 'blocked', 'failed', 'canceled', 'not_requested')
                 and type(decision.get('reasons')) is list
                 and (decision['status'] != 'allowed' or not decision['reasons']), 'invalid_history_decision')
        previous_revision = revision
        total += 1
        if len(rows) == 25:
            continue
        plan = request['plans'][key]
        _require(type(plan) is dict and type(plan.get('producer_path')) is str, 'invalid_history_plan')
        label = ''.join(char for char in plan['producer_path'].replace('\\', '/').rsplit('/', 1)[-1]
                        if ord(char) >= 32)[:80] or 'unnamed'
        reasons = item['decision']['reasons']
        rows.append(dict(basis='persisted_assessment', current_qualification=False,
            revision=item['assessed_revision'], target=candidate['target'], label=label,
            status=item['decision']['status'], reasons=[reason if type(reason) is str and
                re.fullmatch(r'[a-z][a-z0-9_]{0,79}', reason) else 'unclassified_blocker'
                for reason in reasons[:20]], reasons_truncated=len(reasons) > 20))
    return dict(assessment_history=rows, total_assessments=total,
                assessment_history_truncated=len(rows) < total,
                history_source='externally_pinned_snapshot')
