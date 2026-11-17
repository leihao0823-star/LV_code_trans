"""Thread-safe LabVIEW queue values for generated Python packages."""

from collections import deque
from copy import deepcopy
from dataclasses import dataclass
from threading import Condition
from typing import NamedTuple

from .graph_runtime import field, make_cluster


_condition = Condition()
_named_queues = {}


@dataclass
class _Queue:
    name: str
    max_size: int
    element_type: tuple
    items: deque
    references: int = 0
    destroyed: bool = False
    pending_remove: int = 0
    pending_insert: int = 0


class QueueReference:
    def __init__(self, queue):
        self._queue = queue
        self._released = False

    def __deepcopy__(self, memo):
        return self


class QueueStatus(NamedTuple):
    max_size: int
    elements: list
    name: str
    n_elements: int
    pending_remove: int
    pending_insert: int
    error: tuple


def _error(code=0, operation=""):
    return make_cluster((bool(code), code, operation), ("status", "code", "source"))


def _incoming(error):
    return _error() if error is None else error


def _valid(ref):
    return isinstance(ref, QueueReference) and not (ref._released or ref._queue.destroyed)


def obtain_queue(name, max_size, create, element_type, error_in):
    error = _incoming(error_in)
    if field(error, 0, "status"):
        return None, False, error
    with _condition:
        queue = _named_queues.get(name) if name else None
        created = queue is None
        if created:
            if name and not create:
                return None, False, _error(1100, "Obtain Queue")
            if max_size == 0 or max_size < -1:
                return None, False, _error(1, "Obtain Queue")
            queue = _Queue(name, max_size, element_type, deque())
            if name:
                _named_queues[name] = queue
        elif queue.element_type != element_type:
            return None, False, _error(1, "Obtain Queue")
        queue.references += 1
        return QueueReference(queue), created, error


def _wait(ref, timeout_ms, ready, pending):
    if ready():
        return True
    if timeout_ms == 0:
        return False
    queue = ref._queue
    setattr(queue, pending, getattr(queue, pending) + 1)
    try:
        timeout = None if timeout_ms < 0 else timeout_ms / 1000
        return _condition.wait_for(lambda: not _valid(ref) or ready(), timeout) and _valid(ref)
    finally:
        setattr(queue, pending, getattr(queue, pending) - 1)


def enqueue_element(ref, element, timeout_ms, opposite, error_in):
    error = _incoming(error_in)
    operation = "Enqueue Element At Opposite End" if opposite else "Enqueue Element"
    if field(error, 0, "status"):
        return True, error
    with _condition:
        if not _valid(ref):
            return True, _error(1, operation)
        queue = ref._queue
        if not _wait(ref, timeout_ms, lambda: queue.max_size < 0 or len(queue.items) < queue.max_size,
                     "pending_insert"):
            return True, error if _valid(ref) else _error(1122, operation)
        append = queue.items.appendleft if opposite else queue.items.append
        append(deepcopy(element))
        _condition.notify_all()
        return False, error


def dequeue_element(ref, timeout_ms, default, error_in):
    error = _incoming(error_in)
    if field(error, 0, "status"):
        return default, True, error
    with _condition:
        if not _valid(ref):
            return default, True, _error(1, "Dequeue Element")
        queue = ref._queue
        if not _wait(ref, timeout_ms, lambda: bool(queue.items), "pending_remove"):
            return default, True, error if _valid(ref) else _error(1122, "Dequeue Element")
        element = queue.items.popleft()
        _condition.notify_all()
        return element, False, error


def get_queue_status(ref, return_elements, error_in):
    error = _incoming(error_in)
    with _condition:
        if field(error, 0, "status") or not _valid(ref):
            return QueueStatus(0, [], "", 0, 0, 0, error if field(error, 0, "status") else _error(1, "Get Queue Status"))
        queue = ref._queue
        elements = deepcopy(list(queue.items)) if return_elements else []
        return QueueStatus(queue.max_size, elements, queue.name, len(queue.items),
                           queue.pending_remove, queue.pending_insert, error)


def release_queue(ref, force, error_in):
    error = _incoming(error_in)
    with _condition:
        if not _valid(ref):
            return "", [], error if field(error, 0, "status") else _error(1, "Release Queue")
        queue = ref._queue
        elements = deepcopy(list(queue.items))
        ref._released = True
        queue.references -= 1
        if force or not queue.references:
            queue.destroyed = True
            queue.items.clear()
            if queue.name:
                del _named_queues[queue.name]
        _condition.notify_all()
        return queue.name, elements, error
