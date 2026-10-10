"""Request-scoped cooperative cancellation; never escalates to force-stop."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional


class CancellationScope:
    """Own stop signals and idempotent resource cancel/close callbacks."""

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

    def register(self, callback: Callable[[], None]) -> int:
        with self._lock:
            self._next_token += 1
            token = self._next_token
            cancelled = self._cancelled or self.event.is_set()
            if not cancelled:
                self._callbacks[token] = callback
        if cancelled:
            self._invoke(callback)
        return token

    def unregister(self, token: int) -> None:
        with self._lock:
            self._callbacks.pop(token, None)

    def child(self) -> "CancellationScope":
        scope = CancellationScope()
        token = self.register(scope.cancel)
        scope._parent_registration = (self, token)
        return scope

    def close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        with self._lock:
            self._closed = True
            self._callbacks.clear()
        parent = getattr(self, "_parent_registration", None)
        if parent is not None:
            parent[0].unregister(parent[1])
            self._parent_registration = None

    def cancel(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            self.event.set()
            callbacks = list(self._callbacks.values())
            self._callbacks.clear()
        for callback in callbacks:
            self._invoke(callback)

    @staticmethod
    def _invoke(callback: Callable[[], None]) -> None:
        try:
            callback()
        except Exception:
            pass
