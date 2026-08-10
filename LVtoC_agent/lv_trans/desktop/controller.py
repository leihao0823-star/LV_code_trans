"""Bounded request scheduler used by concurrent desktop conversations."""

from __future__ import annotations

import queue
import threading
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, Callable


@dataclass
class _ScheduledRequest:
    target: Callable[[], Any] | None
    future: Future
    cancel_event: object = None
    on_started: Callable[[], None] | None = None
    on_finished: Callable[[], None] | None = None


_STOP = object()


class DesktopRequestScheduler:
    """Run requests on a fixed set of daemon workers.

    Daemon workers let the desktop process exit even if a provider ignores
    cancellation and leaves a request blocked during application shutdown.
    """

    def __init__(self, max_concurrent: int = 3):
        self.max_concurrent = max(1, int(max_concurrent))
        self._queue: queue.Queue[_ScheduledRequest | object] = queue.Queue()
        self._lock = threading.Lock()
        self._futures: set[Future] = set()
        self._workers: list[threading.Thread] = []
        self._active = 0
        self._max_active = 0
        self._closed = False
        for index in range(self.max_concurrent):
            worker = threading.Thread(
                target=self._worker,
                name="lvagent-request-{}".format(index + 1),
                daemon=True,
            )
            self._workers.append(worker)
            worker.start()

    @property
    def active(self) -> int:
        with self._lock:
            return self._active

    @property
    def max_active_observed(self) -> int:
        with self._lock:
            return self._max_active

    def submit(
        self,
        target: Callable[[], Any],
        *,
        cancel_event: object = None,
        on_queued: Callable[[], None] | None = None,
        on_started: Callable[[], None] | None = None,
        on_finished: Callable[[], None] | None = None,
        thread_name: str = "lvagent-request",
    ) -> Future:
        del thread_name  # The scheduler owns stable daemon worker names.
        future: Future = Future()
        request = _ScheduledRequest(
            target=target,
            future=future,
            cancel_event=cancel_event,
            on_started=on_started,
            on_finished=on_finished,
        )
        with self._lock:
            if self._closed:
                raise RuntimeError("desktop request scheduler is closed")
            self._futures.add(future)
            if _event_is_set(cancel_event):
                future.cancel()
            else:
                self._queue.put(request)
        future.add_done_callback(
            lambda completed, selected=request: self._discard_request(
                completed,
                selected,
            )
        )
        if on_queued is not None:
            on_queued()
        return future

    def cancel(self, future: object) -> bool:
        cancel = getattr(future, "cancel", None)
        return bool(callable(cancel) and cancel())

    def close(self, *, wait: bool = False) -> None:
        with self._lock:
            newly_closed = not self._closed
            if newly_closed:
                self._closed = True
            futures = list(self._futures) if newly_closed else []
            workers = list(self._workers)
        for future in futures:
            future.cancel()
        if newly_closed:
            for _worker in workers:
                self._queue.put(_STOP)
        if wait:
            for worker in workers:
                if worker is not threading.current_thread():
                    worker.join()

    def _worker(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is _STOP:
                    return
                assert isinstance(item, _ScheduledRequest)
                self._run(item)
            finally:
                self._queue.task_done()

    def _run(self, request: _ScheduledRequest) -> None:
        future = request.future
        if _event_is_set(request.cancel_event):
            future.cancel()
            return
        if not future.set_running_or_notify_cancel():
            return

        target = request.target
        on_started = request.on_started
        on_finished = request.on_finished
        if target is None:
            return
        with self._lock:
            self._active += 1
            self._max_active = max(self._max_active, self._active)
        try:
            if on_started is not None:
                on_started()
            result = target()
        except BaseException as exc:
            future.set_exception(exc)
        else:
            future.set_result(result)
        finally:
            with self._lock:
                self._active = max(0, self._active - 1)
            if on_finished is not None:
                try:
                    on_finished()
                except Exception:
                    pass

    def _discard_request(
        self,
        future: Future,
        request: _ScheduledRequest,
    ) -> None:
        # A canceled queue item may wait behind blocked workers.  Drop captured
        # history/runtime closures as soon as its Future becomes terminal.
        request.target = None
        request.cancel_event = None
        request.on_started = None
        request.on_finished = None
        with self._lock:
            self._futures.discard(future)


def _event_is_set(event: object) -> bool:
    return bool(
        event is not None
        and getattr(event, "is_set", lambda: False)()
    )
