"""One HTTP owner for all model profiles; cancellation is not worker exit."""
from __future__ import annotations

import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Optional, Tuple

from lv_trans.llm.defaults import is_loopback_model_url
from lv_trans.llm.protocol import _RequestCanceled
from lv_trans.application.context import LedgerScope, ResourceLedger


class NoModelRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class ResourceObservation:
    request_completed: bool
    pending_openers: int
    response_ids: Tuple[int, ...]

    @property
    def active_responses(self) -> int:
        return len(self.response_ids)

    @property
    def released(self) -> bool:
        return self.request_completed and not self.pending_openers and not self.response_ids


class _ResponseContext:
    def __init__(self, session, response, token):
        self.session = session
        self.response = response
        self.token = token

    def __enter__(self):
        try:
            entered = self.response.__enter__()
        except BaseException:
            self.session.close_owned(self.response, self.token)
            raise
        self.entered = entered
        self.session.activate(entered, self.token)
        return entered

    def __exit__(self, *args):
        # A failed enter/exit does not prove that the handle was released.
        result = self.response.__exit__(*args)
        self.session.release(self.token, self.response)
        self.session.release(self.token, self.entered)
        return result


class HttpSession:
    def __init__(self, *, owner_resources=None):
        self.owner_resources = owner_resources if owner_resources is not None else ResourceLedger()
        self._lock = threading.Lock()
        self._responses = {}
        self._openers = {}
        self._errors = {}

    def activate(self, response, token=None):
        with self._lock:
            self._responses.setdefault(token, {})[id(response)] = response

    def release(self, token=None, response=None):
        with self._lock:
            if response is None:
                self._responses.pop(token, None)
            else:
                entries = self._responses.get(token, {})
                entries.pop(id(response), None)
                if not entries:
                    self._responses.pop(token, None)

    def response_context(self, response, token=None):
        self.activate(response, token)
        return _ResponseContext(self, response, token)

    def _attempt(self, request, timeout, token, ledger, before_open, stop_event=None):
        def check_stop():
            if stop_event is not None and stop_event.is_set():
                raise _RequestCanceled('Model request cancelled')
        check_stop()
        if before_open is not None:
            before_open()
        check_stop()
        attempt = ledger.record_model_attempt() if ledger is not None else None
        try:
            check_stop()
            if isinstance(ledger, LedgerScope) and isinstance(request.data, bytes):
                ledger.ledger.measure('request_bytes', len(request.data))
            if is_loopback_model_url(request.full_url) and not request.has_header("Authorization"):
                # Keep anonymous prompts on the configured machine, including under system proxy rules.
                direct = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoModelRedirect())
                response = direct.open(request, timeout=timeout)
            else:
                response = urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            with self._lock:
                self._errors.setdefault(token, []).append(exc)
            raise
        finally:
            if isinstance(ledger, LedgerScope) and attempt is not None:
                ledger.ledger.finish(attempt)
        self.activate(response, token)
        return response

    def open_sync(self, request, *, timeout, token=None, ledger=None, before_open=None,
                  stop_event=None):
        done = threading.Event()
        with self._lock:
            self._prune_openers()
            self._openers.setdefault(token, []).append((done, None))
        try:
            return self._attempt(request, timeout, token, ledger, before_open, stop_event)
        finally:
            done.set()
            with self._lock:
                self._prune_openers()

    def open_async(self, request, stop_event, *, timeout, token=None,
                   ledger=None, before_open=None):
        done = threading.Event()
        box = {}

        def worker():
            try:
                response = self._attempt(request, timeout, token, ledger, before_open, stop_event)
                if stop_event.is_set():
                    self.request_cancel(token)
                else:
                    box['response'] = response
            except BaseException as exc:
                box['error'] = exc
                if stop_event.is_set():
                    self.finish_errors(token)
            finally:
                done.set()

        thread = threading.Thread(target=worker, name='lv-model-open', daemon=True)
        with self._lock:
            self._prune_openers()
            self._openers.setdefault(token, []).append((done, thread))
        thread.start()
        while not done.wait(0.05):
            if stop_event.is_set():
                raise _RequestCanceled('模型请求已停止')
        if stop_event.is_set():
            self.request_cancel(token)
            raise _RequestCanceled('模型请求已停止')
        if 'error' in box:
            raise box['error']
        return box['response']

    def request_cancel(self, token=None):
        with self._lock:
            selected = [(key, response) for key, entries in self._responses.items()
                        if token is None or key is token for response in entries.values()]
            selected.extend((key, error) for key, errors in self._errors.items()
                            if token is None or key is token for error in errors)
            selected = list({(key, id(response)): (key, response)
                             for key, response in selected}.values())
        for key, response in selected:
            try:
                response.close()
            except Exception:
                continue
            self.release(key, response)
            with self._lock:
                errors = self._errors.get(key, [])
                errors[:] = [error for error in errors if error is not response]
                if not errors:
                    self._errors.pop(key, None)

    def finish_errors(self, token):
        with self._lock:
            errors = self._errors.pop(token, [])
            for error in errors:
                self._responses.setdefault(token, {})[id(error)] = error
        for error in errors:
            self.close_owned(error, token)

    def close_owned(self, response, token):
        try:
            response.close()
        except BaseException:
            # Cleanup must not replace the original wire error; retain ownership.
            return
        self.release(token, response)

    def _prune_openers(self):
        # Caller holds the lock; a done event alone never proves thread exit.
        for key in list(self._openers):
            entries = self._openers[key]
            entries[:] = [(done, thread) for done, thread in entries
                          if not done.is_set() or (thread is not None and thread.is_alive())]
            if not entries:
                self._openers.pop(key)

    def observation(self, token=None, *, request_completed=True):
        with self._lock:
            self._prune_openers()
            openers = [entry for key, entries in self._openers.items()
                       if token is None or key is token for entry in entries]
            responses = {id(response): response for key, entries in self._responses.items()
                         if token is None or key is token for response in entries.values()}
            responses.update({id(error): error for key, errors in self._errors.items()
                              if token is None or key is token for error in errors})
        pending = sum(not done.is_set() or (thread is not None and thread.is_alive())
                      for done, thread in openers)
        return ResourceObservation(request_completed, pending, tuple(responses))

    @staticmethod
    def read_bytes(response, stop_event=None, *, limit=16 * 1024 * 1024,
                   chunk_size=64 * 1024, overflow_error=RuntimeError, ledger=None):
        body = bytearray()
        while True:
            if stop_event is not None and stop_event.is_set():
                raise _RequestCanceled('Model request cancelled')
            try:
                chunk = response.read(min(chunk_size, limit + 1 - len(body)))
            except Exception:
                if stop_event is not None and stop_event.is_set():
                    raise _RequestCanceled('Model request cancelled') from None
                raise
            if stop_event is not None and stop_event.is_set():
                raise _RequestCanceled('Model request cancelled')
            if chunk == b'':
                return body
            body.extend(chunk)
            if isinstance(ledger, LedgerScope):
                ledger.ledger.measure('response_bytes', len(chunk))
            if len(body) > limit:
                raise overflow_error('Model response exceeds {} byte limit'.format(limit))
