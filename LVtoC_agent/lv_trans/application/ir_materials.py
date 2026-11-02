"""Exact native IR values, with complete materials and current-input aliases."""

import ast as py_ast
from dataclasses import fields, is_dataclass
from enum import Enum
import json
import math
from pathlib import Path
import sys
from types import FunctionType

from ..common.native_snapshot import matches_native_namespace
from .materials import _Unfreezable
from . import value_graph as _value_graph
from ..codegen import viscript as _viscript

_AST_OPERATORS = tuple(getattr(py_ast, name) for name in (
    "Add", "Sub", "Mult", "Div", "Lt", "LtE", "Gt", "GtE", "Eq", "NotEq",
))

_MODULE_NAMES = (
    "lv_trans.ast.models", "lv_trans.semantic.enrich",
    "lv_trans.ir.nodes", "lv_trans.ir.types", "lv_trans.ir.ast_builder",
    "lv_trans.ir.control_flow_pass", "lv_trans.ir.structure_pass",
    "lv_trans.ir.dataflow", "lv_trans.ir.type_codec", "lv_trans.ir.bundle_parse",
    "lv_trans.ir.extensions.cluster_array", "lv_trans.graph.interface_parser",
    "lv_trans.graph.terminal_merge", "lv_trans.lowering.rules.subvi",
    "lv_trans.types.naming", "lv_trans.types.type_system", "lv_trans.types.vi_mode",
    "lv_trans.pipeline.ir_stage",
    "lv_trans.codegen.viscript",
)
_MODULES = tuple(sys.modules[name] for name in _MODULE_NAMES)
_SNAPSHOTS = tuple(module._LOWERING_NATIVE for module in _MODULES)
_KINDS = {
    kind.__name__: kind for snapshot in _SNAPSHOTS
    for kind, members in snapshot[2]
    if is_dataclass(kind) or issubclass(kind, Enum)
}
_RECORDS = tuple(kind for kind in _KINDS.values() if is_dataclass(kind))
_ENUMS = tuple(kind for kind in _KINDS.values() if issubclass(kind, Enum))
_ORIGINALS = {module.__name__: dict(snapshot[1])
              for module, snapshot in zip(_MODULES, _SNAPSHOTS)}


def capture(value, *, tables=False):
    """Encode the original IR allowlist without admitting rule semantic records."""
    return _value_graph.capture(value, _RECORDS, _ENUMS,
                                tables=tables, ast_operators=_AST_OPERATORS)


def freeze(value):
    return capture(value)[0]


def thaw(payload):
    return _value_graph.thaw(payload, _KINDS)


def native():
    try:
        from .materials import _syntax_native
        if not _syntax_native():
            return False
        if not _value_graph.native(lambda value: capture(value, tables=True)[0]):
            return False
        if any(sys.modules.get(module.__name__) is not module for module in _MODULES):
            return False
        for snapshot in _SNAPSHOTS:
            if not matches_native_namespace(snapshot, lambda value: capture(value, tables=True)[0]):
                return False
            for name, value in snapshot[1]:
                if type(value) is FunctionType and value.__module__ in _ORIGINALS:
                    if _ORIGINALS[value.__module__].get(value.__name__) is not value:
                        return False
        return True
    except _Unfreezable:
        return False


def lower(access, callback, enriched, vi_path, subvi_info, sdk, *, pseudo, scc_strategy):
    """Cache internal IR computation, preserving all surrounding producer work."""
    from ..pipeline import ir_stage
    from ..ast.models import OpKind

    def compute():
        return callback(enriched, vi_path, subvi_info, sdk,
                        pseudo=pseudo, scc_strategy=scc_strategy)

    permitted = lambda: callback is ir_stage._NATIVE_LOWER_MODULE and native()
    if not permitted() or type(vi_path) is not type(Path()):
        return compute()
    try:
        path = Path(vi_path)
        locator = str(path.resolve())
        materials = ("native-call-free-ir-v1", locator, str(path), path.stem,
                     enriched, subvi_info, pseudo, scc_strategy)
        before, edge_identity = capture(materials)
        ast = enriched.ast
        allowed = (OpKind.ASSIGN, OpKind.ARITHMETIC, OpKind.COMPARISON, OpKind.SCAFFOLD)
        supported = not (ast.subvi_dependencies or any(
                not any(op.op_kind is kind for kind in allowed)
                or op.body_ops or op.case_branches for op in ast.operations))
    except (_Unfreezable, OSError, ValueError, AttributeError):
        return compute()
    codec = (freeze, thaw)
    profile = 'native-call-free-ir-v1:graph-codec-v1'
    observe = capture
    bound_inputs = False
    if not supported:
        # Native lowering reads SDK declarations but does not publish them.
        # Include the whole inert catalog and lookup resolution, not just the
        # apparent callee: legacy unambiguous-stem resolution sees siblings.
        from . import producer_materials as values
        from .target_materials import CDeclarationView
        from ..sdk.library import SDKLibrary
        # Complex lowering is still pure: include the nested AST and native
        # viscript translator. Unsupported operations remain diagnostics in IR,
        # never upgraded to supported/generated/validated by a cache hit.
        view = sdk if type(sdk) is CDeclarationView else None
        if (type(sdk) is not SDKLibrary and view is None) or not values.native():
            return compute()
        try:
            if view is not None:
                observed_sdk, view_binding = view.retry_material()
                view_bytes = values._capture(observed_sdk)
            else:
                observed_sdk = sdk
            owner = observed_sdk.publication_owner()
            owner_binding = (owner.stage_recovery_binding(access._context, [path])
                             if owner is not None else None)
        except (ValueError, RuntimeError):
            return compute()
        def locations():
            paths = list(observed_sdk.converted_functions) + list(observed_sdk.subvi_signatures) + list(ast.subvi_dependencies)
            paths.extend(sig.path for sig in observed_sdk.subvi_signatures.values())
            pending, seen = list(ast.operations), set()
            while pending:
                op = pending.pop()
                if id(op) in seen:
                    continue
                seen.add(id(op))
                if op.op_kind is OpKind.SUBVI_CALL:
                    paths.append(op.attrs.get('callee_path', ''))
                elif op.op_kind is OpKind.POLYMORPHIC_SUBVI_CALL:
                    paths.append(str(op.attrs.get('instance_path', '')) or str(op.attrs.get('callee_path', '')))
                pending.extend(op.body_ops)
                for children in op.case_branches.values():
                    pending.extend(children)
            return tuple((path, str(Path(path).resolve())) for path in paths)
        try:
            resolved = locations()
            materials = ('native-sdk-ir-v2', locator, str(path), path.stem,
                         enriched, subvi_info, pseudo, scc_strategy, observed_sdk, resolved)
            observe = lambda value: _value_graph.capture(value, values._RECORDS, values._ENUMS)
            before, edge_identity = observe(materials)
        except (_Unfreezable, OSError, ValueError, AttributeError, TypeError):
            return compute()
        def permitted():
            try:
                if owner_binding is not None:
                    owner_binding.check()
                if view is not None:
                    current_sdk, _binding = view.retry_material()
                    if (view._base is not observed_sdk.base or current_sdk.publication_owner() is not owner
                            or not view.matches_retry_binding(view_binding)
                            or values._capture(current_sdk) != view_bytes):
                        return False
                return (callback is ir_stage._NATIVE_LOWER_MODULE and values.native()
                        and observed_sdk.publication_owner() is owner and locations() == resolved)
            except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
                return False
        kinds = {kind.__name__: kind for kind in values._RECORDS + values._ENUMS}
        def encode(value):
            return values._capture((materials, value) if type(value) is _KINDS['IrModule'] else value)
        def decode(payload):
            copied, result = _value_graph.thaw(payload, kinds)
            if observe(materials)[0] != before:
                return result  # The caller's material fence forces recomputation.
            bindings = {}
            def bind(old, current):
                if type(old) in (list, tuple, dict) or type(old) in values._RECORDS:
                    if id(old) in bindings:
                        return
                    bindings[id(old)] = current
                    if type(old) is dict:
                        for (key, child), (new_key, new_child) in zip(old.items(), current.items()):
                            bind(key, new_key); bind(child, new_child)
                    elif type(old) in (list, tuple):
                        for child, new_child in zip(old, current):
                            bind(child, new_child)
                    else:
                        for field in fields(type(old)):
                            bind(vars(old)[field.name], vars(current)[field.name])
            bind(copied, materials)
            visited = {}
            def restore(value):
                if id(value) in bindings:
                    return bindings[id(value)]
                if id(value) in visited:
                    return visited[id(value)]
                if type(value) is list:
                    visited[id(value)] = value
                    value[:] = [restore(child) for child in value]
                elif type(value) is dict:
                    visited[id(value)] = value
                    rows = [(restore(key), restore(child)) for key, child in value.items()]
                    value.clear(); value.update(rows)
                elif type(value) is tuple:
                    result = tuple(restore(child) for child in value)
                    visited[id(value)] = result
                    return result
                elif type(value) in values._RECORDS:
                    visited[id(value)] = value
                    for field in fields(type(value)):
                        object.__setattr__(value, field.name, restore(vars(value)[field.name]))
                return value
            return restore(result)
        codec = encode, decode
        bound_inputs = True
        profile = 'native-sdk-ir-v2:graph-codec-v1'

    def accept(value):
        try:
            current, identities = observe(materials)
            payload, result_edges = observe(value)
            return (type(value) is _KINDS["IrModule"] and value.vi_path == locator
                    and value.vi_name == Path(locator).stem
                    and before == current and edge_identity == identities
                    and (bound_inputs or not set(edge_identity).intersection(result_edges)))
        except _Unfreezable:
            return False

    result = access._pool._get(
        access._context, profile, materials,
        compute, native=permitted, accept=accept, codec=codec, shared=True,
    )
    if not supported and view is not None:
        # Declaration reads have request-local seal bookkeeping. Revalidate and
        # perform those reads in this live view; no old seal/authority is cached.
        if not permitted():
            return compute()
        for callee in result.callees:
            view.get_converted_function(callee)
        if not permitted():
            return compute()
    return result
