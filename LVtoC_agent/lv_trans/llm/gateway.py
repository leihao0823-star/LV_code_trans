"""Request-scoped model turns shared by three explicit compatibility profiles."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional, Protocol

from lv_trans.llm.http_session import HttpSession
from lv_trans.agent.cancellation import CancellationScope
from lv_trans.application.context import (
    AdmissionRejected, ExecutionContext, ResourceLedger, ResourcePendingError, TaskEndedError,
)
from lv_trans.contracts.budgets import MODEL_CALL


class CompatibilityProfile(str, Enum):
    CHAT_STREAM_V1 = 'chat_stream_v1'
    SINGLE_CALL_V1 = 'single_call_v1'
    CONVERSION_CHAT_V1 = 'conversion_chat_v1'


class ModelAttemptLedger(Protocol):
    def record_model_attempt(self) -> None:
        ...


class GatewayExecution(Protocol):
    profile_kind: CompatibilityProfile

    def bind_turn(self, turn) -> None:
        """Claim one turn; implementations must reject execution-instance reuse."""
        ...

    def run_turn(self):
        ...


@dataclass(frozen=True)
class ModelEvent:
    kind: str
    text: str = field(default='', repr=False)
    data: Any = field(default=None, repr=False)


@dataclass(frozen=True)
class ModelRequest:
    profile: CompatibilityProfile
    execution: GatewayExecution = field(repr=False)


@dataclass(frozen=True)
class ModelResult:
    status: str
    assistant: Any = field(default=None, repr=False)
    raw_value: Any = field(default=None, repr=False)
    legacy_shape: str = ''
    usage: Any = field(default=None, repr=False)
    finish_reason: str = ''
    safe_diagnostic: str = ''


class ModelTurn:
    def __init__(self, request, session, scope, ledger, execution_context=None,
                 owner_resources=None, owns_context=False):
        self.request = request
        self.session = session
        self.scope = scope
        self.ledger = ledger
        self.token = object()
        self.cancel_event = threading.Event()
        self._started = False
        self._completed = False
        self._result = None
        self._iterator = None
        self.execution_context = execution_context
        self.owner_resources = (owner_resources if owner_resources is not None else
                                execution_context.owner_resources if execution_context is not None else None)
        self._owns_context = owns_context
        self._resource_lease = None
        self._owner_registered = False
        self._logical_reservation = None
        request.execution.bind_turn(self)

    def events(self):
        if self._started:
            raise RuntimeError('Model turn events may only be consumed once')
        self._started = True
        execution = self.request.execution
        try:
            if self.execution_context is not None:
                try:
                    context = self.execution_context
                    context.owner_resources.register_owner_ledger(self.owner_resources)
                    self._owner_registered = True
                    self._resource_lease = self.owner_resources.acquire(
                        self.session, lambda: self.resource_observation().released, context.scope,
                        cancel_callback=(lambda: self.session.request_cancel(self.token)) if self.scope is None else None)
                    self._logical_reservation = context.scope.begin(MODEL_CALL)
                except (ResourcePendingError, TaskEndedError):
                    raise
                except AdmissionRejected:
                    # The original profile owns cancellation/preflight projection.
                    self.cancel_event.set()
            self._iterator = execution.run_turn()
            while True:
                try:
                    yield next(self._iterator)
                except StopIteration as completed:
                    value = completed.value
                    break
            if self.request.profile == CompatibilityProfile.CONVERSION_CHAT_V1:
                self._result = ModelResult('canceled' if self.is_canceled() else 'succeeded',
                                           raw_value=value, legacy_shape=type(value).__name__)
            else:
                assistant = value or {}
                reason = str(assistant.get('finish_reason', ''))
                status = ('canceled' if self.is_canceled() else
                          'degraded' if reason == 'connection_interrupted' else 'succeeded')
                self._result = ModelResult(status, assistant=assistant,
                                           usage=execution.last_usage, finish_reason=reason)
        except BaseException as exc:
            self._result = ModelResult('canceled' if self.is_canceled() else 'failed',
                                       usage=getattr(execution, 'last_usage', None),
                                       safe_diagnostic=type(exc).__name__)
            raise
        finally:
            try:
                if self._iterator is not None:
                    self._iterator.close()
            except BaseException as exc:
                self._result = ModelResult('canceled' if self.is_canceled() else 'failed',
                                           safe_diagnostic=type(exc).__name__)
                raise
            finally:
                try:
                    self.session.finish_errors(self.token)
                finally:
                    self._completed = True
                    if self._logical_reservation is not None:
                        result = self._result
                        context = self.execution_context
                        epoch = self._logical_reservation.epoch
                        if result is not None:
                            text = result.raw_value if result.assistant is None else result.assistant.get('content')
                            if isinstance(text, str):
                                context.ledger.measure('output_chars', len(text), context.scope, epoch)
                            usage = result.usage
                            if usage is not None and not getattr(usage, 'estimated', False):
                                for name in ('prompt_tokens', 'completion_tokens', 'total_tokens'):
                                    amount = getattr(usage, name, None)
                                    if type(amount) is int and amount >= 0:
                                        context.ledger.measure(name, amount, context.scope, epoch)
                        self.execution_context.ledger.finish(self._logical_reservation)
                    if self._resource_lease is not None:
                        self._resource_lease.request_close()
                        self.owner_resources.reap()
                    if self._owner_registered:
                        self.execution_context.owner_resources.release_owner_ledger(self.owner_resources)
                    if self._owns_context:
                        self.execution_context.ledger.seal()

    def is_canceled(self):
        return (self.cancel_event.is_set() or (self.scope is not None and self.scope.event.is_set())
                or (self.execution_context is not None and self.execution_context.scope.event.is_set()))

    def result(self):
        if not self._completed:
            raise RuntimeError('Model result is available only after the turn ends')
        return self._result

    def request_cancel(self):
        self.cancel_event.set()
        if self._resource_lease is not None:
            self._resource_lease.request_close()
        if self.scope is not None:
            self.scope.cancel()
        self.session.request_cancel(self.token)

    def resource_observation(self):
        return self.session.observation(self.token, request_completed=self._completed)


class ModelGateway:
    def __init__(self, session: Optional[HttpSession] = None, *, owner_resources=None):
        self.session = session if session is not None else HttpSession(owner_resources=owner_resources)
        if isinstance(self.session, HttpSession):
            if owner_resources is not None and owner_resources is not self.session.owner_resources:
                raise ValueError('HTTP session already owns another resource bank')
            self.owner_resources = self.session.owner_resources
        else:
            self.owner_resources = owner_resources if owner_resources is not None else ResourceLedger()
        self.execution_context = None

    def bind_execution_context(self, context):
        self.execution_context = context

    def open_turn(self, request: ModelRequest, scope=None, ledger=None) -> ModelTurn:
        if request.profile != request.execution.profile_kind:
            raise ValueError('Model request profile does not match its execution policy')
        context, session, owner_resources = self.execution_context, self.session, self.owner_resources
        from ..ai.client import _AI_REENTRY_LOCAL
        reentry = getattr(_AI_REENTRY_LOCAL, 'policy', None)
        if reentry is not None:
            reentry.check(reentry.runtime, reentry.application, reentry.semantic_fn)
            if self is not reentry.gateway:
                raise ValueError('AI reentry used another gateway')
            context, session, owner_resources = reentry.context, reentry.session, reentry.owner_resources
        owns_context = context is None
        if context is None:
            context = ExecutionContext(owner_resources=owner_resources)
            if isinstance(scope, CancellationScope):
                context.bind_cancellation(scope)
        if ledger is None:
            ledger = context.scope
        return ModelTurn(request, session, scope, ledger, context, owner_resources, owns_context)


from ..common.native_snapshot import capture_native_namespace as _capture_ai_reentry
_AI_REENTRY_NATIVE = _capture_ai_reentry(globals())
