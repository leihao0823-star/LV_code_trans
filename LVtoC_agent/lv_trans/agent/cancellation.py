"""Request-scoped cooperative cancellation; never escalates to force-stop."""
from __future__ import annotations

import threading
from types import MethodType
import time
from typing import Any, Callable, Optional


class CancellationScope:
    """Own stop signals and idempotent resource cancel/close callbacks."""

    _callback_graph_lock = threading.RLock()

    def __init__(self, event: Optional[Any] = None, *, deadline: Optional[float] = None) -> None:
        self.event = event if event is not None else threading.Event()
        self.deadline = deadline
        self.deadline_expired = False
        self._lock = threading.Lock()
        self._callbacks = {}
        self._next_token = 0
        self._cancelled = False
        self._closed = False
        self._timer = None
        self._publication_completion = None
        self._cancel_owner = None
        self._publication_pending = 0
        self._publication_workers = None
        self._publication_active_services = None
        if deadline is not None:
            self._timer = threading.Timer(max(0.0, deadline - time.monotonic()), self._expire)
            self._timer.daemon = True
            self._timer.start()

    def _expire(self) -> None:
        with self._lock:
            if self._cancelled or self._closed:
                return
            self.deadline_expired = True
        self.cancel()

    def _publication_services(self, callbacks):
        from ..application.context import ExecutionContext
        pending, seen, services = list(callbacks), {self}, set()
        while pending:
            callback = pending.pop()
            if type(callback) is not MethodType:
                continue
            owner = callback.__self__
            if type(owner) is ExecutionContext and owner.ledger._publication is not None:
                services.add(owner.ledger._publication)
            elif type(owner) is CancellationScope and owner not in seen:
                seen.add(owner)
                with owner._lock:
                    services.update(owner._publication_active_services or ())
                    pending.extend(owner._callbacks.values())
        return services

    def _begin_publication(self, services):
        # Caller holds the graph and this scope's locks. No callback runs here.
        if self._publication_completion is None:
            self._publication_completion = threading.Event()
            self._publication_workers = {}
        self._publication_completion.clear()
        self._publication_pending += 1
        identity = threading.get_ident()
        self._publication_workers[identity] = self._publication_workers.get(identity, 0) + 1
        self._publication_active_services = set(self._publication_active_services or ()) | services

    @staticmethod
    def _fence_publication(error, services):
        if services:
            BaseException.__dict__['__dict__'].__get__(error)['_publication_cancel_failure'] = True
            for service in services:
                service._fenced = True
                service._authority._owner._fenced = True

    def _finish_publication(self, error):
        with self._callback_graph_lock, self._lock:
            if error is not None:
                self._publication_failure = getattr(self, '_publication_failure', error)
            identity = threading.get_ident()
            count = self._publication_workers[identity] - 1
            if count:
                self._publication_workers[identity] = count
            else:
                del self._publication_workers[identity]
            self._publication_pending -= 1
            if not self._publication_pending:
                self._publication_active_services = None
                self._publication_completion.set()

    def _wait_publication(self):
        while True:
            with self._callback_graph_lock, self._lock:
                own_work = bool(self._publication_workers and
                                self._publication_workers.get(threading.get_ident()))
                completion = self._publication_completion
                pending = self._publication_pending
                failure = getattr(self, '_publication_failure', None)
            if failure is not None:
                raise failure
            if not pending or own_work:
                return
            completion.wait()

    def register(self, callback: Callable[[], None]) -> int:
        tracked = []
        with self._callback_graph_lock:
            services = self._publication_services((callback,))
            ancestors, node = [], self
            while node is not None and node not in ancestors:
                ancestors.append(node)
                parent = getattr(node, "_parent_registration", None)
                node = parent[0] if parent is not None else None
            with self._lock:
                self._next_token += 1
                token = self._next_token
                cancelled = (self._cancelled or self.event.is_set()
                             or bool(services and (self._closed or
                                     any(parent._cancelled for parent in ancestors[1:]))))
                if not cancelled:
                    self._callbacks[token] = callback
            if cancelled and services:
                tracked = [self] + [parent for parent in ancestors[1:] if parent._cancelled]
                for scope in tracked:
                    with scope._lock:
                        scope._begin_publication(services)
        if cancelled:
            error = None
            try:
                self._invoke(callback)
            except BaseException as caught:
                error = caught
                self._fence_publication(caught, services)
                raise
            finally:
                for scope in tracked:
                    scope._finish_publication(error)
            for scope in tracked:
                scope._wait_publication()
        return token

    def unregister(self, token: int) -> None:
        with self._callback_graph_lock, self._lock:
            self._callbacks.pop(token, None)

    def child(self, event: Optional[Any] = None, *,
              deadline: Optional[float] = None) -> "CancellationScope":
        if self.deadline is not None:
            deadline = min(deadline, self.deadline) if deadline is not None else self.deadline
        scope = CancellationScope(event, deadline=deadline)
        with self._callback_graph_lock:
            token = self.register(scope.cancel)
            scope._parent_registration = (self, token)
        return scope

    def close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        with self._callback_graph_lock, self._lock:
            self._closed = True
            self._callbacks.clear()
            parent = getattr(self, "_parent_registration", None)
            self._parent_registration = None
        if parent is not None:
            parent[0].unregister(parent[1])

    def cancel(self) -> None:
        with self._callback_graph_lock:
            with self._lock:
                repeated = self._cancelled
                callbacks = list(self._callbacks.values()) if not repeated else []
            services = self._publication_services(callbacks)
            with self._lock:
                if not repeated:
                    if services:
                        self._begin_publication(services)
                    self._cancel_owner = threading.get_ident()
                    self._cancelled = True
                    self.event.set()
                    self._callbacks.clear()
        if repeated:
            return self._wait_publication()
        error = None
        traceback = None
        try:
            for callback in callbacks:
                try:
                    self._invoke(callback)
                except BaseException as caught:
                    if not services and not getattr(caught, '_publication_cancel_failure', False):
                        raise
                    if error is None:
                        error, traceback = caught, caught.__traceback__
                    self._fence_publication(caught, services)
                    # A durable failure must not skip the other owned scopes'
                    # physical close requests. Preserve and raise the first error.
        finally:
            if services:
                self._finish_publication(error)
        if error is not None:
            raise error.with_traceback(traceback)
        self._wait_publication()

    @staticmethod
    def _invoke(callback: Callable[[], None]) -> None:
        try:
            callback()
        except Exception as error:
            if BaseException.__dict__['__dict__'].__get__(error).get('_publication_cancel_failure'):
                raise
            pass
