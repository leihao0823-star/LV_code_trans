"""Completed native rule facts only; no model, SDK or validation-result reuse."""

import sys

from ..common.native_snapshot import capture_native_namespace, matches_native_namespace
from ..compat import normalizer as _input_module
from ..semantic import rule_frontend as _rule_module
from . import value_graph as _value_graph
from .materials import _Unfreezable

_RECORDS = (_input_module.InternalFormat, _rule_module.SemanticBinding,
            _rule_module.RuleSemanticResult)
_KIND_ITEMS = tuple((kind.__name__, kind) for kind in _RECORDS)
_INPUT_CLASS, _BINDING_CLASS, _RESULT_CLASS = _RECORDS


def _capture(value, *, tables=False):
    return _value_graph.capture(value, _RECORDS, tables=tables)


def _freeze(value):
    return _capture(value)[0]


def _thaw(payload):
    return _value_graph.thaw(payload, dict(_KIND_ITEMS))


def native():
    try:
        snapshots = (_VALUE_BINDINGS, _input_module._RULE_MATERIAL_NATIVE,
                     _rule_module._RULE_NATIVE)
        encode = lambda value: _capture(value, tables=True)[0]
        if (sys.modules.get(_input_module.__name__) is not _input_module
                or sys.modules.get(_rule_module.__name__) is not _rule_module
                or not _value_graph.native(encode)
                or not all(matches_native_namespace(snapshot, encode)
                           for snapshot in snapshots)):
            return False
        for name, value, code, defaults, keywords in _rule_module._RULE_RE_BINDINGS:
            if (vars(_rule_module.re).get(name) is not value
                    or getattr(value, "__code__", None) is not code
                    or getattr(value, "__defaults__", None) is not defaults
                    or getattr(value, "__kwdefaults__", None) is not keywords):
                return False
        return (_rule_module.re.I is _rule_module._RULE_RE_FLAGS[0]
                and _rule_module.re.IGNORECASE is _rule_module._RULE_RE_FLAGS[1])
    except (_Unfreezable, AttributeError, KeyError, TypeError):
        return False


def rules(access, internal, callback):
    """Memoize complete inert InternalFormat input and a detached rule result."""
    def compute():
        return callback(internal)

    if (type(internal) is not _INPUT_CLASS
            or callback is not _rule_module._NATIVE_ANALYZE_RULES or not native()):
        return compute()
    try:
        materials = ("native-rule-semantics-v1", internal)
        before, edges = _capture(materials)
    except _Unfreezable:
        return compute()

    def permitted():
        if (callback is not _rule_module._NATIVE_ANALYZE_RULES or not native()):
            return False
        try:
            current, current_edges = _capture(materials)
            return before == current and edges == current_edges
        except _Unfreezable:
            return False

    def accept(value):
        if type(value) is not _RESULT_CLASS:
            return False
        try:
            _payload, result_edges = _capture(value)
            return permitted() and not set(edges).intersection(result_edges)
        except _Unfreezable:
            return False

    return access._pool._get(
        access._context, "native-rule-semantics-v1:graph-codec-v1", materials,
        compute, native=permitted, accept=accept, codec=(_freeze, _thaw), shared=True,
    )


_VALUE_BINDINGS = capture_native_namespace({
    "__name__": __name__, "_RECORDS": _RECORDS, "_KIND_ITEMS": _KIND_ITEMS,
    "_input_module": _input_module, "_rule_module": _rule_module,
    "_value_graph": _value_graph, "_capture": _capture, "_freeze": _freeze,
    "_thaw": _thaw, "native": native, "rules": rules,
})
_VALUE_BINDINGS = (globals(),) + _VALUE_BINDINGS[1:]
