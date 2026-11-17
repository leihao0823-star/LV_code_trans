"""Value and timestamp access for saved LabVIEW Shared Variable nodes."""

import time
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from threading import RLock


_EPOCH_OFFSET = 2082844800
_NANOSECONDS = 10 ** 9
_network = ContextVar("labview_shared_variable_network", default=None)
_lock = RLock()
_values = {}


@contextmanager
def use_network(provider):
    """Provide read, write and timestamp methods for network-published variables."""
    token = _network.set(provider)
    try:
        yield
    finally:
        _network.reset(token)


def _service():
    provider = _network.get()
    if provider is None:
        raise RuntimeError("Provide the saved network-published variable host using use_network(...)")
    return provider


def write(network_path, library, persistent_id, variable, value):
    if network_path is not None:
        _service().write(network_path, library, persistent_id, variable, value)
        return
    with _lock:
        seconds, nanos = divmod(time.time_ns(), _NANOSECONDS)
        stamp = seconds + _EPOCH_OFFSET, (nanos << 64) // _NANOSECONDS
        _values[library, persistent_id, variable] = deepcopy(value), stamp


def read(network_path, library, persistent_id, variable, default):
    if network_path is not None:
        return _service().read(network_path, library, persistent_id, variable, default)
    with _lock:
        return deepcopy(_values.get((library, persistent_id, variable), (default, None))[0])


def timestamp(network_path, library, persistent_id, variable):
    if network_path is not None:
        return _service().timestamp(network_path, library, persistent_id, variable)
    with _lock:
        return _values.get((library, persistent_id, variable), (None, (0, 0)))[1]
