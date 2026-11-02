"""Definition-time implementation observations for explicitly pure computations."""

from copy import deepcopy
from copyreg import _slotnames
from dataclasses import is_dataclass
from types import FunctionType


def capture_native_namespace(namespace):
    """Observe trusted module initialization, without interpreting runtime values."""
    bindings = tuple((name, value) for name, value in list(namespace.items())
                     if not name.startswith("__") and name != "_LOWERING_NATIVE")
    # deepcopy lazily installs this stdlib cache; observe its stable form.
    for name, value in bindings:
        if isinstance(value, type) and value.__module__ == namespace["__name__"] and is_dataclass(value):
            _slotnames(value)
    tables = tuple((name, deepcopy(value)) for name, value in bindings
                   if name.upper() == name and type(value) in (dict, list, set))
    classes = tuple((value, tuple(vars(value).items())) for name, value in bindings
                    if isinstance(value, type) and value.__module__ == namespace["__name__"])
    functions = []
    for value in [value for name, value in bindings] + [
            value for kind, members in classes for name, value in members]:
        if type(value) is staticmethod or type(value) is classmethod:
            value = value.__func__
        if type(value) is FunctionType and (value.__module__ is None
                                           or value.__module__.startswith("lv_trans.")):
            functions.append((value, value.__code__, value.__defaults__,
                              deepcopy(value.__kwdefaults__)))
    return namespace, bindings, classes, tuple(functions), tables


def matches_native_namespace(snapshot, encode):
    """Unknown runtime table values are rejected by the supplied inert codec."""
    namespace, bindings, classes, functions, tables = snapshot
    if any(namespace.get(name) is not value for name, value in bindings):
        return False
    for kind, members in classes:
        current = vars(kind)
        if len(current) != len(members) or any(current.get(name) is not value for name, value in members):
            return False
    for function, code, defaults, keyword_defaults in functions:
        if (function.__code__ is not code or function.__defaults__ is not defaults
                or (function.__kwdefaults__ is not None or keyword_defaults is not None)
                and encode(function.__kwdefaults__) != encode(keyword_defaults)):
            return False
    return all(encode(namespace[name]) == encode(value) for name, value in tables)
