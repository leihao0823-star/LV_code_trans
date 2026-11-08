"""Single-owner broker for LabVIEW COM extraction calls.

LabVIEW automation is STA/thread-affine.  This module keeps the live Advisor
client on one daemon worker and exposes a synchronous facade that can safely be
used by ordinary request and parser threads.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from concurrent.futures import CancelledError, Future, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from ..contracts.budgets import OwnerResourceObservation
from ..application.context import ResourceLedger
from ..application.ports import ResourceOwner


@dataclass(frozen=True)
class ComBrokerStats:
    submitted: int
    completed: int
    failed: int
    active: int
    max_active: int
    queued: int


@dataclass
class _BrokerRequest:
    method: str
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    future: Future
    cancel_event: Any | None = None


_STOP = object()


class ComExtractionBroker(ResourceOwner):
    """Serialize all Advisor calls through one COM-owning worker thread."""

    def __init__(
        self,
        client_factory: Callable[[], Any] | None = None,
        *,
        thread_name: str = "lvagent-com-broker",
    ):
        self._client_factory = client_factory or _default_client_factory
        self._thread_name = thread_name
        self._queue: queue.Queue[_BrokerRequest | object] = queue.Queue()
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._client: Any | None = None
        self._closed = False
        self._active_cancel_event: Any | None = None
        self._submitted = 0
        self._completed = 0
        self._failed = 0
        self._active = 0
        self._max_active = 0
        self._retired_clients = []
        self._unobserved_clients = []
        self.owner_resources = ResourceLedger()

    def resource_observation(self):
        with self._lock:
            thread = self._thread
            clients = tuple(self._retired_clients) + ((self._client,) if self._client is not None else ())
            active = bool(self._active)
            closed = self._closed
            queued = self._queue.qsize()
            unobserved = bool(self._unobserved_clients)
        states = []
        supported = not unobserved
        for client in clients:
            observer = getattr(client, 'resource_observation', None)
            if callable(observer):
                states.append(observer())
            else:
                supported = False
        alive = (thread is not None and thread.is_alive()) or any(state.worker_alive for state in states)
        supported = supported and all(state.supported for state in states)
        pending = active or bool(queued) or any(state.pending for state in states) or (closed and alive) or not supported
        healthy = supported and not closed and all(state.healthy for state in states)
        return OwnerResourceObservation(alive, pending, healthy, supported)

    def resource_ledger(self):
        return self.owner_resources

    @property
    def session_valid(self) -> bool:
        with self._lock:
            return self._client is None or bool(getattr(self._client, "session_valid", True))

    @property
    def allow_process_restart(self) -> bool:
        with self._lock:
            return bool(getattr(self._client, "allow_process_restart", False))

    def start(self) -> "ComExtractionBroker":
        with self._lock:
            if self._closed:
                raise RuntimeError("COM extraction broker is closed")
            if any(client.resource_observation().worker_alive for client in self._retired_clients):
                raise RuntimeError('COM extraction owner still pending; no replacement')
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._worker,
                    name=self._thread_name,
                    daemon=True,
                )
                self._thread.start()
        return self

    def submit(
        self,
        method: str,
        *args: Any,
        cancel_event: Any | None = None,
        **kwargs: Any,
    ) -> Future:
        future: Future = Future()
        request = _BrokerRequest(
            method=str(method),
            args=tuple(args),
            kwargs=dict(kwargs),
            future=future,
            cancel_event=cancel_event,
        )
        with self._lock:
            if self._closed:
                raise RuntimeError("COM extraction broker is closed")
            self._submitted += 1
            self._queue.put(request)
        try:
            self.start()
        except BaseException:
            future.cancel()
            raise
        return future

    def call(
        self,
        method: str,
        *args: Any,
        cancel_event: Any | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> Any:
        request_cancel_event = cancel_event or threading.Event()
        future = self.submit(
            method,
            *args,
            cancel_event=request_cancel_event,
            **kwargs,
        )
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if _event_is_set(request_cancel_event):
                future.cancel()
                self.request_cancel(request_cancel_event)
                raise CancelledError()
            wait_seconds = 0.05
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    future.cancel()
                    self.request_cancel(request_cancel_event)
                    raise FutureTimeoutError()
                wait_seconds = min(wait_seconds, remaining)
            try:
                return future.result(timeout=wait_seconds)
            except FutureTimeoutError:
                if future.done():
                    return future.result()
                if deadline is None:
                    continue
                if time.monotonic() < deadline:
                    continue
                future.cancel()
                self.request_cancel(request_cancel_event)
                raise

    def extract(
        self,
        task: Any,
        *,
        cancel_event: Any | None = None,
        timeout: float | None = None,
    ) -> Any:
        return self.call(
            "__extract__",
            task,
            cancel_event=cancel_event,
            timeout=timeout,
        )

    def get_subvi_info(
        self,
        vi_path: str | Path,
        need_pic: bool = False,
        *,
        cancel_event: Any | None = None,
        timeout: float | None = None,
    ) -> str:
        return str(
            self.call(
                "get_subvi_info",
                Path(vi_path),
                bool(need_pic),
                cancel_event=cancel_event,
                timeout=timeout,
            )
        )

    def get_vi_content(
        self,
        vi_path: str | Path,
        need_pic: bool = False,
        *,
        cancel_event: Any | None = None,
        timeout: float | None = None,
    ) -> str:
        return str(
            self.call(
                "get_vi_content",
                Path(vi_path),
                bool(need_pic),
                cancel_event=cancel_event,
                timeout=timeout,
            )
        )

    def connect(
        self,
        *,
        cancel_event: Any | None = None,
        timeout: float | None = None,
    ) -> str:
        return str(
            self.call(
                "connect",
                cancel_event=cancel_event,
                timeout=timeout,
            )
        )

    def request_cancel(self, cancel_event: Any | None = None) -> bool:
        """Cancel the matching active request without affecting queued callers."""

        return self._cancel_active(cancel_event, force=False)

    def force_cancel(self, cancel_event: Any | None = None) -> bool:
        """Force-stop only the matching active LabVIEW operation."""

        return self._cancel_active(cancel_event, force=True)

    def _cancel_active(
        self,
        cancel_event: Any | None,
        *,
        force: bool,
    ) -> bool:
        _set_event(cancel_event)
        # Hold the broker lock through the client call.  The worker's cleanup and
        # next-request handoff use the same lock, so cancellation cannot match A
        # and then mutate the shared client after B has become active.
        with self._lock:
            active_cancel_event = self._active_cancel_event
            if cancel_event is not None and active_cancel_event is not cancel_event:
                return False
            if active_cancel_event is None:
                return False
            _set_event(active_cancel_event)
            client = self._client
            if client is not None:
                request_cancel = getattr(client, "request_cancel", None)
                if callable(request_cancel):
                    request_cancel()
                if force:
                    force_cancel = getattr(client, "force_cancel", None)
                    if callable(force_cancel):
                        force_cancel()
            return True

    def close(self, *, wait: bool = True, cancel_pending: bool = True) -> None:
        with self._lock:
            if self._closed:
                thread = self._thread
            else:
                self._closed = True
                if cancel_pending:
                    self._cancel_pending_locked()
                self._queue.put(_STOP)
                thread = self._thread
        if wait and thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
            if thread.is_alive():
                logging.getLogger(__name__).warning("COM broker remains active after bounded close; no replacement owner")

    def stats(self) -> ComBrokerStats:
        with self._lock:
            return ComBrokerStats(
                submitted=self._submitted,
                completed=self._completed,
                failed=self._failed,
                active=self._active,
                max_active=self._max_active,
                queued=self._queue.qsize(),
            )

    def _cancel_pending_locked(self) -> None:
        retained: list[object] = []
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is _STOP:
                retained.append(item)
            elif isinstance(item, _BrokerRequest):
                item.future.cancel()
            self._queue.task_done()
        for item in retained:
            self._queue.put(item)

    def _fail_pending_locked(self, exc: BaseException) -> None:
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            try:
                if isinstance(item, _BrokerRequest) and not item.future.done():
                    item.future.set_exception(exc)
                    self._failed += 1
            finally:
                self._queue.task_done()

    def _worker(self) -> None:
        client: Any | None = None
        invalid_event = _STOP
        try:
            try:
                client = self._client_factory()
            except BaseException as exc:
                with self._lock:
                    if self._thread is threading.current_thread():
                        self._client = None
                        self._active_cancel_event = None
                        self._active = 0
                    self._fail_pending_locked(exc)
                return
            with self._lock:
                self._client = client
            while True:
                item = self._queue.get()
                try:
                    if item is _STOP:
                        return
                    assert isinstance(item, _BrokerRequest)
                    if (not bool(getattr(client, "session_valid", True)) and
                            item.cancel_event is not invalid_event and
                            not item.future.cancelled() and not _event_is_set(item.cancel_event)):
                        try:
                            replacement = self._renew_released_client(client)
                            if replacement is not client:
                                invalid_event = _STOP
                            client = replacement
                        except BaseException as exc:
                            invalid_event = item.cancel_event
                            if not item.future.done():
                                item.future.set_exception(exc)
                            with self._lock:
                                self._failed += 1
                            continue
                    self._execute(client, item)
                    if not bool(getattr(client, "session_valid", True)) and invalid_event is _STOP:
                        invalid_event = item.cancel_event
                    elif bool(getattr(client, "session_valid", True)):
                        invalid_event = _STOP
                finally:
                    self._queue.task_done()
        finally:
            if client is not None:
                close = getattr(client, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
            with self._lock:
                if self._thread is threading.current_thread():
                    if self._client is client:
                        self._client = None
                    observer = getattr(client, 'resource_observation', None)
                    if callable(observer) and observer().worker_alive:
                        self._retired_clients.append(client)
                    elif client is not None and not callable(observer):
                        self._unobserved_clients.append(client)
                    self._active_cancel_event = None
                    self._active = 0

    def _renew_released_client(self, client: Any) -> Any:
        """A new request may bind anew only after the invalid STA is fully gone."""
        observer = getattr(client, "resource_observation", None)
        if not callable(observer):
            return client
        state = observer()
        if not state.released or state.pending:
            return client
        close = getattr(client, "close", None)
        if callable(close):
            close()
        state = observer()
        if not state.released or state.pending:
            return client
        with self._lock:
            if self._closed:
                return client
            replacement = self._client_factory()
            self._client = replacement
        return replacement

    def _execute(self, client: Any, request: _BrokerRequest) -> None:
        if _event_is_set(request.cancel_event):
            request.future.cancel()
            return
        if not request.future.set_running_or_notify_cancel():
            return

        set_cancel_event = getattr(client, "set_cancel_event", None)
        with self._lock:
            self._active += 1
            self._max_active = max(self._max_active, self._active)
            self._active_cancel_event = request.cancel_event
            try:
                if callable(set_cancel_event):
                    set_cancel_event(request.cancel_event)
            except BaseException as exc:
                self._active = max(0, self._active - 1)
                self._active_cancel_event = None
                if not request.future.done():
                    request.future.set_exception(exc)
                self._failed += 1
                return
        try:
            if request.method == "__extract__":
                from ..bridge.agent import LvTransAgent

                value = LvTransAgent(client).extract(request.args[0])
            else:
                method = getattr(client, request.method)
                value = method(*request.args, **request.kwargs)
            if _event_is_set(request.cancel_event):
                if not request.future.done():
                    request.future.set_exception(CancelledError())
            else:
                with self._lock:
                    self._completed += 1
        except BaseException as exc:
            if not request.future.done():
                request.future.set_exception(exc)
            with self._lock:
                self._failed += 1
        finally:
            with self._lock:
                if callable(set_cancel_event):
                    try:
                        set_cancel_event(None)
                    except Exception:
                        pass
                self._active = max(0, self._active - 1)
                self._active_cancel_event = None
        if not request.future.done():
            if _event_is_set(request.cancel_event):
                request.future.set_exception(CancelledError())
            else:
                request.future.set_result(value)

    def __enter__(self) -> "ComExtractionBroker":
        return self.start()

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()


class BrokeredAdvisorClient(ResourceOwner):
    """Advisor-client compatible facade backed by a shared COM broker."""

    def __init__(self, broker: ComExtractionBroker):
        self._broker = broker
        self._cancel_event: Any = threading.Event()

    def resource_observation(self):
        return self._broker.resource_observation()

    def resource_ledger(self):
        return self._broker.resource_ledger()

    def resource_identity(self):
        return self._broker

    @property
    def session_valid(self) -> bool:
        return self._broker.session_valid

    @property
    def allow_process_restart(self) -> bool:
        return self._broker.allow_process_restart

    @property
    def cancel_requested(self) -> bool:
        return _event_is_set(self._cancel_event)

    def set_cancel_event(self, cancel_event: Any | None) -> None:
        self._cancel_event = cancel_event or threading.Event()

    def connect(self) -> str:
        return self._broker.connect(cancel_event=self._cancel_event)

    def restart_labview(self, reason: str = "COM broker recovery") -> None:
        """Restart the broker-owned LabVIEW session on its COM thread."""

        self._broker.call(
            "restart_labview",
            str(reason),
            cancel_event=self._cancel_event,
        )

    def get_subvi_info(self, vi_path: str | Path, need_pic: bool = False) -> str:
        return self._broker.get_subvi_info(
            vi_path,
            need_pic,
            cancel_event=self._cancel_event,
        )

    def get_vi_content(self, vi_path: str | Path, need_pic: bool = False) -> str:
        return self._broker.get_vi_content(
            vi_path,
            need_pic,
            cancel_event=self._cancel_event,
        )

    def request_cancel(self) -> None:
        _set_event(self._cancel_event)
        self._broker.request_cancel(self._cancel_event)

    def capture_resource_cancel(self):
        event, broker = self._cancel_event, self._broker
        def cancel():
            _set_event(event)
            broker.request_cancel(event)
        return cancel

    def force_cancel(self) -> None:
        _set_event(self._cancel_event)
        self._broker.force_cancel(self._cancel_event)

    def close(self) -> None:
        """The shared broker owns the underlying COM client lifecycle."""


def _default_client_factory() -> Any:
    from ..bridge.client import default_vi_advisor_client

    return default_vi_advisor_client()


def _event_is_set(event: Any | None) -> bool:
    return bool(event is not None and getattr(event, "is_set", lambda: False)())


def _set_event(event: Any | None) -> None:
    if event is None:
        return
    setter = getattr(event, "set", None)
    if callable(setter):
        try:
            setter()
        except Exception:
            pass
