"""Completed native typed-emission values; assessment and effects stay per call."""

import ast
import json
import keyword
import re
import sys
from dataclasses import fields, replace

from ..common.native_snapshot import capture_native_namespace, matches_native_namespace
from ..codegen import (typed_python, typed_c, python_runtime, c_runtime,
                       readability_plan, artifact_contract)
from ..lowering import report as lowering_report
from ..semantic import rule_frontend
from ..registry import registry as registry_records
from . import ir_materials, value_graph
from .materials import _Unfreezable

_MODULES = (typed_python, typed_c, python_runtime, c_runtime, readability_plan,
            artifact_contract, lowering_report)
_SNAPSHOTS = tuple(module._EMISSION_NATIVE for module in _MODULES)
_RECORDS = ir_materials._RECORDS + (
    rule_frontend.SemanticBinding, readability_plan.SymbolIdentity,
    readability_plan.PlannedName, readability_plan.NamePlan,
    readability_plan.PreparedCodegen, artifact_contract.GeneratedArtifactContract,
    lowering_report.LoweringReport, lowering_report.UnsupportedEntry,
    registry_records.ConvertedVI,
)
_ENUMS = ir_materials._ENUMS
_KIND_ITEMS = tuple((kind.__name__, kind) for kind in _RECORDS + _ENUMS)
assert len(dict(_KIND_ITEMS)) == len(_KIND_ITEMS)
_EMITTERS = (("python", typed_python.TypedPythonEmitter),
             ("c", typed_c.TypedCEmitter))
_PREPARED = readability_plan.PreparedCodegen
_REPORT = lowering_report.LoweringReport
_CONVERTED = registry_records.ConvertedVI
_MODULE = ir_materials._KINDS["IrModule"]
_PATTERN_ITEMS = lowering_report._EMISSION_KIND_PATTERNS
_IR_NATIVE = (ir_materials.native, ir_materials.native.__code__)
_GRAPH_NATIVE = (value_graph.native, value_graph.native.__code__)
_STANDARD = tuple((module, name, getattr(module, name),
                   getattr(getattr(module, name), "__code__", None),
                   getattr(getattr(module, name), "__defaults__", None),
                   tuple((getattr(getattr(module, name), "__kwdefaults__", None) or {}).items()))
                  for module, names in (
                      (ast, ("parse", "walk", "iter_fields", "iter_child_nodes", "literal_eval", "Name")),
                      (json, ("dumps", "loads")),
                      (re, ("sub", "_compile", "findall", "finditer", "search",
                            "ASCII", "I", "IGNORECASE")),
                      (keyword, ("iskeyword",)),
                  ) for name in names)


def _capture(value, *, tables=False):
    return value_graph.capture(value, _RECORDS, _ENUMS, tables=tables,
                               ast_operators=ir_materials._AST_OPERATORS)


def _freeze(value):
    return _capture(value)[0]


def _thaw(payload):
    return value_graph.thaw(payload, dict(_KIND_ITEMS))


def _metadata_freeze(value):
    # The frozen native regex objects are immutable; never admit regex in materials.
    if (type(value) is list and len(value) == len(_PATTERN_ITEMS)
            and all(type(row) is tuple and len(row) == 2 and type(row[0]) is str
                    and row[0] == name and row[1] is pattern
                    for row, (name, pattern) in zip(value, _PATTERN_ITEMS))):
        return _freeze(("native-lowering-pattern-table-v1", tuple(name for name, _ in _PATTERN_ITEMS)))
    return _capture(value, tables=True)[0]


def native():
    try:
        if (ir_materials.native is not _IR_NATIVE[0]
                or ir_materials.native.__code__ is not _IR_NATIVE[1]
                or value_graph.native is not _GRAPH_NATIVE[0]
                or value_graph.native.__code__ is not _GRAPH_NATIVE[1]
                or any(kind.__name__ != name for name, kind in _KIND_ITEMS)
                or any(sys.modules.get(module.__name__) is not module for module in _MODULES)):
            return False
        for module, name, value, code, defaults, keywords in _STANDARD:
            current = getattr(value, "__kwdefaults__", None) or {}
            if (vars(module).get(name) is not value
                    or getattr(value, "__code__", None) is not code
                    or getattr(value, "__defaults__", None) is not defaults
                    or len(current) != len(keywords)
                    or any(current.get(key) is not item for key, item in keywords)):
                return False
        encode = _metadata_freeze
        return (matches_native_namespace(_BINDINGS, encode)
                and value_graph.native(encode) and ir_materials.native()
                and matches_native_namespace(rule_frontend._RULE_NATIVE, encode)
                and matches_native_namespace(registry_records._EMISSION_RECORD_NATIVE, encode)
                and all(matches_native_namespace(snapshot, encode) for snapshot in _SNAPSHOTS))
    except (_Unfreezable, AttributeError, KeyError, TypeError):
        return False


def emit(access, prepared, target, emitter, *, with_receipt=False):
    """Cache raw emission for complete declared callee lists and a complete inert catalog."""
    def compute():
        instance = emitter(prepared)
        value = instance.generate()
        return value, getattr(instance, 'source_ledger_receipt', None)

    def output(value):
        return value if with_receipt else value[0]

    if (type(target) is not str or not any(target == name and emitter is kind
                                           for name, kind in _EMITTERS)
            or type(prepared) is not _PREPARED or not native()
            or type(prepared.module) is not _MODULE
            or type(prepared.module.callees) is not list
            or any(type(item) is not str for item in prepared.module.callees)
            or type(prepared.subvis) is not list
            or any(type(item) is not _CONVERTED for item in prepared.subvis)):
        return output(compute())
    source_bound = hasattr(prepared.module, '_source_text_profile')
    def capture_inputs():
        if not source_bound:
            return ("native-typed-emission-v2", target, prepared)
        from ..ir import source_ledger
        from .producer_materials import _metadata
        if not matches_native_namespace(source_ledger._RETRY_NATIVE, _metadata):
            raise _Unfreezable()
        names = ('_source_text_profile', '_source_text_sha256', '_source_text_interface')
        if (set(vars(prepared)) != {field.name for field in fields(_PREPARED)}
                or set(vars(prepared.module)) != {field.name for field in fields(_MODULE)} | set(names)):
            raise _Unfreezable()
        source_ledger.validate_module(prepared.module, required=True)
        return ('native-source-bound-emission-v1', target,
                replace(prepared, module=replace(prepared.module)),
                tuple((name, vars(prepared.module)[name]) for name in names))
    try:
        materials = capture_inputs()
        before, edges = _capture(materials)
    except (_Unfreezable, ValueError):
        return output(compute())

    def permitted():
        if not native():
            return False
        try:
            current, current_edges = _capture(capture_inputs() if source_bound else materials)
            return before == current and (source_bound or edges == current_edges)
        except (_Unfreezable, ValueError):
            return False

    def accept(value):
        if type(value) is not tuple or len(value) != 2:
            return False
        raw, receipt = value
        if (type(raw) is not tuple or len(raw) != (2 if target == "python" else 3)
                or any(type(item) is not str for item in raw[:-1])
                or type(raw[-1]) is not _REPORT
                or (not source_bound and receipt is not None)):
            return False
        try:
            _payload, output_edges = _capture(value)
            if source_bound:
                from ..ir.source_ledger import check_result
                check_result(prepared.module, {'source_operation_ledger': receipt},
                             raw[0] if target == 'python' else raw[1],
                             None if target == 'python' else raw[0])
            return permitted() and not set(edges).intersection(output_edges)
        except (_Unfreezable, ValueError):
            return False

    return output(access._pool._get(
        access._context, "native-typed-emission-v3:graph-codec-v1", materials,
        compute, native=permitted, accept=accept, codec=(_freeze, _thaw), shared=True,
    ))


_BINDINGS = capture_native_namespace({
    "__name__": __name__, "_RECORDS": _RECORDS, "_ENUMS": _ENUMS,
    "_KIND_ITEMS": _KIND_ITEMS, "_MODULES": _MODULES, "_SNAPSHOTS": _SNAPSHOTS,
    "_EMITTERS": _EMITTERS, "_PREPARED": _PREPARED, "_REPORT": _REPORT,
    "_CONVERTED": _CONVERTED, "_MODULE": _MODULE, "registry_records": registry_records,
    "_IR_NATIVE": _IR_NATIVE, "_GRAPH_NATIVE": _GRAPH_NATIVE, "_STANDARD": _STANDARD,
    "_PATTERN_ITEMS": _PATTERN_ITEMS, "_metadata_freeze": _metadata_freeze,
    "_capture": _capture, "_freeze": _freeze, "_thaw": _thaw,
    "native": native, "emit": emit,
})
_BINDINGS = (globals(),) + _BINDINGS[1:]
