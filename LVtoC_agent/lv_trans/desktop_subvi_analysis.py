"""Compatibility exports for the VI analysis application service."""
from .application import subvi_analysis as _service


__all__ = [name for name in vars(_service) if not name.startswith('_')]
globals().update({name: getattr(_service, name) for name in __all__})


def __getattr__(name):
    return getattr(_service, name)


def __dir__():
    return sorted(set(globals()) | set(dir(_service)))
