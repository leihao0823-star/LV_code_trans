"""Bounded user selection of live stage material, executed by its original owner.

HTTP callers queue opaque choices only. This retains no credentials or candidate
payloads, creates no worker, and never revives a completed request.
"""
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
from dataclasses import dataclass
import math
import threading
import time
import uuid


_ACTIVE = ContextVar('live_stage_selection', default=None)


def current_selection():
    return _ACTIVE.get()


@contextmanager
def selection_scope(selection):
    token = _ACTIVE.set(selection)
    try:
        yield
    finally:
        _ACTIVE.reset(token)
        selection.close()


@contextmanager
def single_capture(pipeline):
    selection = current_selection()
    if (selection is None or getattr(pipeline, '_frontend_retry', None) is not None
            or getattr(pipeline, '_artifact_retry', None) is not None):
        yield
    else:
        with selection.capture_single(pipeline):
            yield


class StageSelectionError(ValueError):
    pass


@dataclass(frozen=True)
class StageSelectionPolicy:
    max_bytes: int
    max_attempts: int
    wait_seconds: float
    max_runs: int

    def __post_init__(self):
        if (any(type(x) is not int or x <= 0 for x in (self.max_bytes, self.max_attempts, self.max_runs))
                or type(self.wait_seconds) not in (int, float)
                or not math.isfinite(self.wait_seconds) or self.wait_seconds <= 0 or self.max_runs > 32):
            raise ValueError('Explicit finite stage selection limits required')


# A bounded interactive opportunity, not a production storage/retention policy.
DEFAULT_STAGE_SELECTION = StageSelectionPolicy(1048576, 1, 60.0, 8)


class StageSelection:
    def __init__(self, context, stop_event, policy):
        if type(policy) is not StageSelectionPolicy:
            raise ValueError('Stage selection policy required')
        self.context, self.stop_event, self.policy = context, stop_event, policy
        self._condition = threading.Condition(threading.RLock())
        self._items = []
        self._current = None
        self._current_scope = None
        self._closed = False

    def _refresh(self):
        item = self._current
        if item is not None and item['status'] in ('waiting', 'queued', 'executing'):
            if (self._closed or self.stop_event.is_set() or self.context.scope.event.is_set()
                    or self._current_scope is not None and self._current_scope.event.is_set()):
                item['status'] = 'cancelled'
            elif item['status'] != 'executing' and time.monotonic() >= item['_deadline']:
                item['status'] = 'expired'
        if item is None or item['status'] not in ('waiting', 'queued', 'executing'):
            self._current_scope = None

    @staticmethod
    def _view(item):
        return dict(ticket=item['ticket'], stage=item['stage'], recipe=item['recipe'], status=item['status'],
                    can_submit=item['status'] == 'waiting', reason=item['reason'],
                    effects_applied=item['effects_applied'], published=False)

    def snapshot(self):
        with self._condition:
            self._refresh()
            return [self._view(item) for item in self._items]

    def close(self):
        with self._condition:
            self._closed = True
            self._refresh()
            self._condition.notify_all()
            self.context = self.stop_event = None

    def submit(self, ticket, key):
        if type(ticket) is not str or type(key) is not str or not 0 < len(key) <= 128:
            raise StageSelectionError('invalid_stage_selection')
        with self._condition:
            self._refresh()
            item = next((item for item in self._items if item['ticket'] == ticket), None)
            if item is None:
                raise StageSelectionError('stage_material_not_found')
            if item['_key'] == key:
                return self._view(item)
            if item['_key'] is not None:
                raise StageSelectionError('stage_selection_conflict')
            if item is not self._current or item['status'] != 'waiting':
                raise StageSelectionError('stage_material_not_available')
            item['_key'], item['status'] = key, 'queued'
            self._condition.notify_all()
            return self._view(item)

    @contextmanager
    def capture_single(self, pipeline):
        with ExitStack() as stack:
            for factory in (pipeline.frontend_retry_materials, pipeline.artifact_retry_materials):
                session = stack.enter_context(factory(max_bytes=self.policy.max_bytes, max_attempts=self.policy.max_attempts))
                session._on_failure = self.recover
            yield

    @contextmanager
    def capture_batch(self, converter, path, recipe):
        with converter.stage_retry_materials(path, recipe, max_bytes=self.policy.max_bytes,
                                             max_attempts=self.policy.max_attempts) as session:
            session._on_failure = self.recover
            yield

    def recover(self, session):
        """Pause inside the failed producer's stack, then consume only its stage."""
        from ..pipeline.frontend_retry import FrontendRetry
        from ..pipeline.artifact_retry import ArtifactStageRetry
        from ..batch.stage_retry import BatchStageRetry
        if type(session) not in (FrontendRetry, ArtifactStageRetry, BatchStageRetry):
            return None
        with self._condition:
            if self._closed:
                return None
            original = getattr(session, '_context', None) or session.pipeline._application.context
            if original.ledger is not self.context.ledger or not original.scope.is_descendant_of(self.context.scope):
                return None
        if session._payload is None or session._post_failure is None:
            with self._condition:
                if not self._closed and len(self._items) < self.policy.max_runs:
                    self._items.append(dict(ticket=uuid.uuid4().hex, stage=session.stage,
                        recipe=getattr(session, 'recipe', session.stage), status='unavailable',
                        reason=session.reason, effects_applied=False, _key=None))
            return None
        try:
            session._check_current()
        except Exception:
            return None
        with self._condition:
            self._refresh()
            if (self._closed or self.stop_event.is_set() or original.scope.event.is_set()
                    or len(self._items) >= self.policy.max_runs
                    or self._current is not None and self._current['status'] in ('waiting', 'queued', 'executing')):
                return None
            item = dict(ticket=uuid.uuid4().hex, stage=session.stage,
                        recipe=getattr(session, 'recipe', session.stage), status='waiting', reason='',
                        effects_applied=False, _key=None, _deadline=time.monotonic() + self.policy.wait_seconds)
            self._items.append(item)
            self._current = item
            # A descendant can be cancelled without cancelling the root run.
            # Keep its scope only while this material is live, outside receipts.
            self._current_scope = original.scope
            while item['status'] == 'waiting':
                self._condition.wait(min(0.05, max(0, item['_deadline'] - time.monotonic())))
                self._refresh()
            if item['status'] != 'queued':
                return None
            self._refresh()
            if item['status'] != 'queued':
                return None
            item['status'] = 'executing'
        try:
            # Native material checks include original thread, policy, versions,
            # SDK, credential lease, source/root and cancellation on every use.
            value = session.retry(item['_key'])
            if session.stage == 'review' and value['value'].blocked:
                raise StageSelectionError('stage_candidate_blocked')
            applied = False
            from . import producer_materials as values
            from .target_materials import CDeclarationMaterial
            candidate = value['sdk_candidate']
            if type(candidate) is CDeclarationMaterial and getattr(session, '_view', None) is not None:
                candidate = candidate.base
            component = (getattr(session.pipeline, '_active_component', None)
                         if type(session) is BatchStageRetry else
                         getattr(session.pipeline, '_artifact_effects', None))
            material = getattr(session, '_source_material', None)
            if component is not None and material is not None:
                component.retain_source_material(material)
            request_binding = getattr(session, '_request_binding', None)
            if component is not None and request_binding is not None:
                component.retain_source_material(request_binding)
            declaration_binding = getattr(session, '_declaration_binding', None)
            if component is not None and declaration_binding is not None:
                component.retain_source_material(declaration_binding)
            publication_binding = getattr(session, '_publication_binding', None)
            if publication_binding is not None:
                if component is None:
                    raise StageSelectionError('live_production_component_required')
                component.retain_source_material(publication_binding)
            # A failed original producer may already have changed its live SDK.
            # Compare with that captured post-failure state, not merely the
            # retry's before/after delta, before resuming the original flow.
            if value['effects']['changed'] or values._capture(candidate) != session._post_failure:
                if type(session) is not BatchStageRetry and session.stage == 'codegen' and component is None:
                    raise StageSelectionError('stage_effect_application_unsupported')
                applied = session.commit_sdk_effects(item['_key'])
                if component is not None:
                    def committed(success):
                        with self._condition:
                            item['effects_applied'] = bool(success)
                            if not success:
                                item['reason'] = 'component_effects_discarded'
                    component.observe_commit(committed)
                    applied = False
            with self._condition:
                item['effects_applied'] = bool(applied)
                self._refresh()
                if item['status'] != 'executing' or not original.scope.accepts(session._epoch):
                    return None
                item['status'], item['effects_applied'] = 'recovered', bool(applied)
            return value
        except Exception:
            with self._condition:
                self._refresh()
                if item['status'] == 'executing':
                    item['status'], item['reason'] = 'rejected', 'material_or_policy_changed_or_stage_failed'
            return None
        finally:
            with self._condition:
                if item['status'] == 'executing':
                    item['status'] = 'cancelled'
                self._refresh()
                self._condition.notify_all()
