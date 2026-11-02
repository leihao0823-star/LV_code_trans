"""Static, target-neutral value lowering after canonical control-flow recovery.

Expression records contain recursive types and no executable Advisor objects.
Every retained source operation has a lowering disposition; unsupported semantics
remain visible rather than being removed as apparent diagram scaffolding.
"""
from __future__ import annotations

import ast
import re
from copy import deepcopy
from dataclasses import replace

from ..lowering.rules.subvi import split_top_level_args
from ..types.type_system import terminal_py_name
from .nodes import IrModule, IrNodeKind, TypedIrNode, walk_ir_nodes
from .type_codec import array_type, literal_type, refine_type, type_from_dict, type_to_dict
from .types import C_VALUE_ABI, LvType, LvTypeKind, TerminalDirection

_NUMERIC = {LvTypeKind.DBL, LvTypeKind.I32, LvTypeKind.I64, LvTypeKind.U32}
_BINARY = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}
_COMPARE = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!="}


class DataflowError(ValueError):
    """Source semantics cannot be proved by the supported typed subset."""


def expression(op, typ, args=(), **attributes):
    return {"op": op, "type": type_to_dict(typ), "args": list(args), **attributes}


def expression_type(value):
    return type_from_dict(value["type"])


def _leaf(typ):
    while typ.kind == LvTypeKind.ARRAY and typ.element_type is not None:
        typ = typ.element_type
    return typ


def _type_complete(typ):
    if typ.kind == LvTypeKind.UNKNOWN:
        return False
    if typ.kind == LvTypeKind.ARRAY:
        return bool(typ.rank and typ.rank > 0 and typ.element_type is not None and _type_complete(typ.element_type))
    if typ.kind in (LvTypeKind.CLUSTER, LvTypeKind.WAVEFORM):
        return bool(typ.fields) and all(name and _type_complete(field) for name, field in typ.fields)
    return True


def _is_labview_root_query(source):
    try:
        node = ast.parse(str(source).strip(), mode="eval").body
    except SyntaxError:
        return False
    return (isinstance(node, ast.Call) and not node.args and not node.keywords
            and isinstance(node.func, ast.Attribute) and node.func.attr == "getLabVIEWPath"
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "vipath")


def _numeric_result(left, right, operator):
    ltype, rtype = expression_type(left), expression_type(right)
    if _leaf(ltype).kind not in _NUMERIC or _leaf(rtype).kind not in _NUMERIC:
        raise DataflowError("arithmetic requires known numeric elements")
    rank = max(ltype.rank or 0, rtype.rank or 0)
    if ltype.kind == rtype.kind == LvTypeKind.ARRAY and ltype.rank != rtype.rank:
        raise DataflowError("array arithmetic ranks differ; no implicit broadcasting")
    scalar = LvType(LvTypeKind.DBL if operator == "/" or LvTypeKind.DBL in (_leaf(ltype).kind, _leaf(rtype).kind)
                    else _leaf(ltype).kind)
    return array_type(scalar, rank) if rank else scalar


class _Lowerer:
    def __init__(self, module, sdk):
        self.module = module
        self.sdk = sdk
        self.values = {}
        self.outputs = {}
        self.diagnostics = []
        self.case_collections = set()
        self.collection_types = {}
        terminals = module.terminals if module.terminals else module.panel_terminals
        self.execution_terminals = terminals
        inputs = {t.name: t for t in terminals if t.direction != TerminalDirection.OUTPUT}
        for name, terminal in inputs.items():
            value = expression("symbol", terminal.lv_type, name=terminal_py_name(terminal), binding="parameter")
            self.values[name] = value
            for control, label in module.control_bindings.items():
                if self.key(label) == self.key(name) or self.key(control[4:] if control.startswith("ctl_") else control) == self.key(name):
                    self.values[control + ".t"] = value
        for node in walk_ir_nodes(module.body):
            if node.kind == IrNodeKind.CASE and node.attrs.get("role") == "structure":
                self.case_collections.update(node.attrs.get("append_targets") or [])

    @staticmethod
    def key(name):
        return re.sub(r"[^a-z0-9]", "", str(name).lower())

    def output_terminal(self, target):
        control = str(target)[:-2] if str(target).endswith(".t") else str(target)
        label = self.module.control_bindings.get(control)
        if label is None:
            return None
        return next((terminal for terminal in self.execution_terminals
                     if self.key(terminal.name) == self.key(label) and terminal.direction != TerminalDirection.INPUT), None)

    def parse(self, source):
        try:
            return self.expr(ast.parse(str(source).strip(), mode="eval").body, str(source).strip())
        except SyntaxError as exc:
            raise DataflowError("expression syntax: {}".format(exc.msg)) from exc

    def expr(self, node, source):
        text = ast.get_source_segment(source, node) or ""
        if text in self.values:
            return deepcopy(self.values[text])
        if isinstance(node, ast.Name):
            if node.id in self.values:
                return deepcopy(self.values[node.id])
            raise DataflowError("unbound value: " + node.id)
        if isinstance(node, ast.Constant):
            return expression("literal", literal_type(node.value), value=node.value, literal=text or repr(node.value))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            value = self.expr(node.operand, source)
            if _leaf(expression_type(value)).kind not in _NUMERIC:
                raise DataflowError("non-numeric unary operand")
            return expression("unary", expression_type(value), [value], operator="-" if isinstance(node.op, ast.USub) else "+")
        if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
            args = [self.expr(node.left, source), self.expr(node.right, source)]
            operator = _BINARY[type(node.op)]
            return expression("binary", _numeric_result(*args, operator), args, operator=operator)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _COMPARE:
            args = [self.expr(node.left, source), self.expr(node.comparators[0], source)]
            if any(expression_type(arg).kind not in _NUMERIC for arg in args):
                raise DataflowError("comparison requires numeric scalars")
            return expression("compare", LvType(LvTypeKind.BOOLEAN), args, operator=_COMPARE[type(node.ops[0])])
        if isinstance(node, ast.List):
            args = [self.expr(item, source) for item in node.elts]
            if not args:
                return expression("array_literal", array_type(LvType()), [])
            typ = expression_type(args[0])
            for item in args[1:]:
                typ = refine_type(typ, expression_type(item))
            return expression("array_literal", array_type(typ), args)
        if isinstance(node, ast.Attribute) and node.attr == "t" and isinstance(node.value, ast.Call):
            call = node.value
            if isinstance(call.func, ast.Attribute) and call.func.attr == "NumericConstant" and call.args:
                value = self.expr(call.args[0], source)
                if expression_type(value).kind not in _NUMERIC:
                    raise DataflowError("NumericConstant has non-numeric value")
                return value
        if isinstance(node, ast.Subscript):
            index = node.slice.value if isinstance(node.slice, ast.Index) else node.slice
            if isinstance(node.value, ast.Call) and self._call_name(node.value) == "vibridge.func":
                if not isinstance(index, ast.Constant) or index.value != 0:
                    raise DataflowError("intrinsic wrapper only exposes slot zero")
                return self.expr(node.value, source)
            value, offset = self.expr(node.value, source), self.expr(index, source)
            typ = expression_type(value)
            if typ.kind != LvTypeKind.ARRAY or typ.element_type is None:
                raise DataflowError("indexing non-array value")
            return expression("array_item", typ.element_type, [value, offset])
        if isinstance(node, ast.Call):
            return self.call(node, source)
        raise DataflowError("unsupported expression: " + (text or type(node).__name__))

    @staticmethod
    def _call_name(node):
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            return node.func.value.id + "." + node.func.attr
        return ""

    def call(self, node, source):
        name = self._call_name(node)
        if name in ("viarray.build_array", "viarray.stack_array"):
            args = [self.expr(item, source) for item in node.args]
            if not args or node.keywords:
                raise DataflowError("array build requires positional, typed inputs")
            typ = expression_type(args[0])
            for item in args[1:]:
                typ = refine_type(typ, expression_type(item))
            if typ.kind != LvTypeKind.ARRAY or typ.rank is None or _leaf(typ).kind == LvTypeKind.UNKNOWN:
                raise DataflowError("array build requires known rank and element type")
            if name.endswith("stack_array"):
                typ = array_type(_leaf(typ), typ.rank + 1)
            return expression("array_stack" if name.endswith("stack_array") else "array_concat", typ, args)
        if name == "vimath.sin" and len(node.args) == 1 and not node.keywords:
            value = self.expr(node.args[0], source)
            if expression_type(value).kind not in _NUMERIC:
                raise DataflowError("sin requires numeric scalar")
            return expression("sin", LvType(LvTypeKind.DBL), [value])
        if name == "vibridge.func" and node.args and isinstance(node.args[0], ast.Constant):
            operation = node.args[0].value
            if operation == "To Time Stamp" and len(node.args) == 2:
                value = self.expr(node.args[1], source)
                if expression_type(value).kind not in _NUMERIC:
                    raise DataflowError("timestamp requires numeric seconds")
                return expression("timestamp", LvType(LvTypeKind.TIMESTAMP), [value])
            if operation == "Get Date/Time In Seconds" and len(node.args) == 1:
                return expression("clock", LvType(LvTypeKind.TIMESTAMP))
        if name == "viwave.BuildWaveform" and len(node.args) == 2 and isinstance(node.args[1], ast.Dict):
            if not isinstance(node.args[0], ast.Constant) or node.args[0].value is not None:
                raise DataflowError("waveform base update is not lowered")
            fields = {}
            for key, value in zip(node.args[1].keys, node.args[1].values):
                if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                    raise DataflowError("waveform field is not static")
                fields[key.value] = self.expr(value, source)
            if set(fields) != {"t0", "dt", "Y"}:
                raise DataflowError("waveform requires t0, dt and Y")
            if expression_type(fields["t0"]).kind != LvTypeKind.TIMESTAMP or expression_type(fields["dt"]).kind not in _NUMERIC:
                raise DataflowError("waveform time fields are ill-typed")
            ytype = expression_type(fields["Y"])
            if ytype.rank != 1 or _leaf(ytype).kind != LvTypeKind.DBL:
                raise DataflowError("waveform Y requires rank-one DBL array")
            typ = LvType(LvTypeKind.WAVEFORM, fields=[(key, expression_type(fields[key])) for key in ("t0", "dt", "Y")])
            return expression("waveform", typ, [fields[key] for key in ("t0", "dt", "Y")], fields=["t0", "dt", "Y"])
        raise DataflowError("unsupported call: " + (name or ast.get_source_segment(source, node) or "call"))

    def bind(self, target, value):
        typ = expression_type(value)
        if typ.kind == LvTypeKind.UNKNOWN or _leaf(typ).kind == LvTypeKind.UNKNOWN:
            raise DataflowError("value type remains Unknown: " + target)
        self.values[target] = expression("symbol", typ, name=target)
        return typ

    def nodes(self, nodes, local=None):
        result = []
        if local:
            self.values.update(local)
        for node in nodes:
            attrs = deepcopy(node.attrs)
            children = node.children
            try:
                if node.kind in (IrNodeKind.RAW, IrNodeKind.ARRAY_BUILD) and not attrs.get("control_flow_scaffold"):
                    text = str(attrs.get("text") or node.source_line or "").strip()
                    statement = ast.parse(text).body[0]
                    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
                        target = statement.targets[0]
                        target_text = ast.get_source_segment(text, target)
                        if isinstance(target, ast.Name) or (isinstance(target, ast.Attribute) and self.output_terminal(target_text) is not None):
                            attrs.update(target=target_text, value=ast.get_source_segment(text, statement.value))
                            node = replace(node, kind=IrNodeKind.ASSIGN)
                if attrs.get("control_flow_scaffold"):
                    attrs["disposition"] = {"status": "consumed", "reason": attrs.get("scaffold_kind", "canonical metadata")}
                elif attrs.get("role") == "structure":
                    return_node = self.structure(node)
                    result.append(return_node)
                    continue
                elif attrs.get("role") == "branch":
                    children = self.nodes(children)
                    attrs["disposition"] = {"status": "consumed", "reason": "canonical branch envelope"}
                elif node.kind == IrNodeKind.CALL and attrs.get("call_kind") == "subvi":
                    signature = self.sdk.get_subvi_signature(attrs.get("subvi_path", "")) if self.sdk else None
                    if not attrs.get("resolved") or signature is None:
                        raise DataflowError("SubVI has no exact resolved signature")
                    args = [self.parse(item) for item in split_top_level_args(attrs.get("args", ""))]
                    if len(args) != len(signature.params):
                        raise DataflowError("SubVI input arity mismatch")
                    for argument, parameter in zip(args, signature.params):
                        if not _type_complete(parameter.lv_type):
                            raise DataflowError("SubVI input ABI type remains unproven")
                        refine_type(parameter.lv_type, expression_type(argument))
                    targets = list(attrs.get("targets") or [])
                    suffix = str(attrs.get("index_suffix") or "")
                    if suffix:
                        if not suffix.isdigit() or len(targets) != 1:
                            raise DataflowError("SubVI slot projection must be static")
                        slot = int(suffix)
                        indices = [signature.output_slots.get(item.name, index) for index, item in enumerate(signature.returns)]
                        if slot not in indices:
                            raise DataflowError("SubVI projected slot is not declared")
                        generated_slot = indices.index(slot)
                    else:
                        generated_slot = None
                        if len(targets) != len(signature.returns):
                            raise DataflowError("SubVI output arity mismatch")
                    returns = [signature.returns[generated_slot]] if generated_slot is not None else signature.returns
                    attrs["call_expression"] = {"function": attrs["callee_fn"], "args": args,
                        "generated_slot": generated_slot, "return_arity": len(signature.returns),
                        "types": [type_to_dict(item.lv_type) for item in returns],
                        "all_return_types": [type_to_dict(item.lv_type) for item in signature.returns],
                        "c_abi": C_VALUE_ABI if any(item.lv_type.kind in
                            (LvTypeKind.ARRAY, LvTypeKind.TIMESTAMP, LvTypeKind.WAVEFORM)
                            for item in signature.params + signature.returns) else "legacy-scalar-v1"}
                    from ..registry.hashing import canonical_path_key
                    exact = [record for path, record in getattr(self.sdk, "converted_functions", {}).items()
                             if canonical_path_key(path) == canonical_path_key(attrs["subvi_path"])]
                    if (len(exact) == 1 and isinstance(exact[0], dict)
                            and isinstance(exact[0].get("c_call_contract"), dict)):
                        attrs["c_call_contract"] = deepcopy(exact[0]["c_call_contract"])
                    for target, returned in zip(targets, returns):
                        self.bind(target, expression("symbol", returned.lv_type, name=target))
                    attrs["disposition"] = {"status": "lowered", "reason": "typed SubVI ABI projection"}
                elif node.kind == IrNodeKind.SHIFT_REGISTER:
                    value = self.parse(attrs["value"])
                    refine_type(expression_type(self.values[attrs["register"]]), expression_type(value))
                    attrs["expression"] = value
                    attrs["operation"] = "next_state"
                    attrs["disposition"] = {"status": "lowered", "reason": "simultaneous iteration state"}
                elif node.kind == IrNodeKind.ASSIGN and not attrs.get("structure_output"):
                    target = str(attrs.get("target", ""))
                    path_query = str(attrs.get("value", "")).strip()
                    if target == "BASE_PATH" and _is_labview_root_query(path_query):
                        calls = [item for item in walk_ir_nodes(self.module.body) if item.attrs.get("call_kind") == "subvi"]
                        if not calls or any(not item.attrs.get("resolved") for item in calls):
                            raise DataflowError("LabVIEW root query has no statically resolved dependency identity")
                        attrs["disposition"] = {"status": "consumed", "reason": "LabVIEW root query supplies only resolved SubVI path metadata; never executed"}
                        result.append(replace(node, attrs=attrs, children=children))
                        continue
                    if target in self.case_collections and str(attrs.get("value", "")).strip() == "[]":
                        attrs["disposition"] = {"status": "consumed", "reason": "Case output collection becomes scalar merge"}
                    else:
                        value = self.parse(attrs.get("value", ""))
                        terminal = self.output_terminal(target) if target.endswith(".t") else None
                        if terminal is not None:
                            typ = refine_type(terminal.lv_type, expression_type(value))
                            self.outputs[terminal.name] = value
                            attrs.update(operation="output_wire", output=terminal.name)
                        else:
                            typ = self.bind(target, value)
                        attrs["expression"] = value
                        attrs["disposition"] = {"status": "lowered", "reason": "typed value assignment"}
                        node = replace(node, result_type=typ)
                elif attrs.get("structure_output"):
                    output = attrs["structure_output"]
                    if output.get("indexed"):
                        value = self.parse(output["expression"])
                        attrs.update(expression=value, operation="collect")
                    else:
                        collection = output["expression"]
                        typ = self.collection_types.get(collection)
                        if typ is None:
                            raise DataflowError("Case output has no typed branch value")
                        attrs["expression"] = expression("symbol", typ, name=collection)
                        self.bind(attrs["target"], attrs["expression"])
                    attrs["disposition"] = {"status": "lowered", "reason": "canonical structure output"}
                elif node.kind == IrNodeKind.COMMENT:
                    attrs["disposition"] = {"status": "consumed", "reason": "source comment"}
                else:
                    statement = ast.parse(str(attrs.get("text") or node.source_line or "").strip()).body[0]
                    if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
                        raise DataflowError("unsupported statement")
                    call = statement.value
                    if not isinstance(call.func, ast.Attribute) or len(call.args) != 1:
                        raise DataflowError("unsupported statement call")
                    if call.func.attr == "connectTo":
                        target = ast.get_source_segment(str(attrs.get("text") or node.source_line or "").strip(), call.args[0])
                        terminal = self.output_terminal(target)
                        if terminal is None:
                            raise DataflowError("wire target is not a known output")
                        text = str(attrs.get("text") or node.source_line or "").strip()
                        value = self.expr(call.func.value, text)
                        refine_type(terminal.lv_type, expression_type(value))
                        self.outputs[terminal.name] = value
                        attrs.update(expression=value, operation="output_wire", output=terminal.name)
                    elif call.func.attr == "append" and isinstance(call.func.value, ast.Name) and call.func.value.id in self.case_collections:
                        text = str(attrs.get("text") or node.source_line or "").strip()
                        value = self.expr(call.args[0], text)
                        collection = call.func.value.id
                        typ = expression_type(value)
                        if collection in self.collection_types:
                            typ = refine_type(self.collection_types[collection], typ)
                        self.collection_types[collection] = typ
                        attrs.update(expression=value, operation="merge", target=collection)
                    else:
                        raise DataflowError("unsupported statement call: " + call.func.attr)
                    attrs["disposition"] = {"status": "lowered", "reason": "typed wire binding"}
            except (DataflowError, ValueError, KeyError, IndexError, SyntaxError) as exc:
                detail = str(exc)
                attrs["disposition"] = {"status": "unsupported", "reason": detail}
                self.diagnostics.append({"source_line": node.source_line or "", "detail": detail})
            result.append(replace(node, attrs=attrs, children=children))
        return result

    def structure(self, node):
        attrs = deepcopy(node.attrs)
        if not attrs.get("canonical_control_flow") or node.kind not in (IrNodeKind.FOR, IrNodeKind.CASE):
            raise DataflowError("structure is outside the canonical typed subset")
        saved = dict(self.values)
        if node.kind == IrNodeKind.FOR:
            bounds = []
            count = str(attrs.get("count", "None"))
            if count not in ("None", ""):
                bounds.append(self.parse(count))
            local = {attrs["struct_id"] + ".Counter": expression("symbol", LvType(LvTypeKind.I32), name="index_" + attrs["struct_id"])}
            for item in attrs.get("inputs", []):
                value = self.parse(item["source"])
                if item.get("indexed"):
                    typ = expression_type(value)
                    if typ.kind != LvTypeKind.ARRAY or typ.element_type is None:
                        raise DataflowError("indexed input is not a known array")
                    bounds.append(expression("array_length", LvType(LvTypeKind.I64), [value]))
                    value = expression("array_item", typ.element_type, [value, local[attrs["struct_id"] + ".Counter"]])
                local[item["tunnel"] + ".ti"] = value
            if not bounds:
                raise DataflowError("For iteration bound has no evidence")
            attrs["bounds"] = bounds
            states = []
            for item in attrs.get("shift_registers", []):
                initial = self.parse(item["initial"])
                state = expression("symbol", expression_type(initial), name=item["register"])
                self.values[item["register"]] = state
                local[item["register"] + ".tli"] = state
                states.append({"target": item["register"], "initial": initial})
            attrs["states"] = states
            children = self.nodes(node.children, local)
            for item in attrs.get("outputs", []):
                if not item.get("indexed"):
                    raise DataflowError("non-indexed For output has unproved zero-iteration value")
                typ = expression_type(self.parse(item["expression"]))
                self.values[item["target"]] = expression("symbol", array_type(typ), name=item["target"])
            self.values = {**saved, **{state["target"]: self.values[state["target"]] for state in states},
                **{item["target"]: self.values[item["target"]] for item in attrs.get("outputs", [])}}
            for state in states:
                self.values[state["target"] + ".tro"] = self.values[state["target"]]
        else:
            selector = self.parse(attrs["selector"])
            frames = [ast.literal_eval(str(branch.attrs["frame"])) for branch in node.children]
            if expression_type(selector).kind != LvTypeKind.BOOLEAN or len(frames) != 2 or set(frames) != {False, True}:
                raise DataflowError("Case selector coverage is not proven by exhaustive Boolean frames")
            attrs["selector_expression"] = selector
            children = []
            for branch in node.children:
                self.values = dict(saved)
                local = {}
                number = branch.attrs.get("branch")
                if attrs.get("selector_tunnel"):
                    local[attrs["selector_tunnel"] + ".tis[{}]".format(number)] = selector
                for item in attrs.get("inputs", []):
                    local[item["tunnel"] + ".tis[{}]".format(number)] = self.parse(item["source"])
                children.extend(self.nodes([branch], local))
            self.values = saved
            for collection in attrs.get("append_targets", []):
                for branch in children:
                    merged = [item for item in walk_ir_nodes(branch.children) if item.attrs.get("operation") == "merge" and item.attrs.get("target") == collection]
                    if len(merged) != 1:
                        raise DataflowError("Case output must be assigned once in every branch")
                if collection not in self.collection_types:
                    raise DataflowError("Case output type is unavailable")
        attrs["disposition"] = {"status": "lowered", "reason": "canonical typed control flow"}
        return replace(node, attrs=attrs, children=children)


def _consume_unused_aliases(module):
    reads = set()

    def collect(value):
        if isinstance(value, dict):
            if value.get("op") == "symbol" and value.get("binding") != "parameter":
                reads.add(value["name"])
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    for node in walk_ir_nodes(module.body):
        for key in ("expression", "call_expression", "selector_expression", "bounds", "states"):
            collect(node.attrs.get(key))
    collect(module.execution_outputs)
    for node in walk_ir_nodes(module.body):
        attrs = node.attrs
        if (attrs.get("target") not in reads and attrs.get("expression", {}).get("op") == "symbol"
                and not attrs.get("operation") and node.kind == IrNodeKind.ASSIGN):
            attrs["disposition"] = {"status": "consumed", "reason": "unused typed wire alias; no computation or side effect"}


def lower_module_dataflow(module: IrModule, sdk=None) -> IrModule:
    """Annotate the shared IR; do not claim target syntax/runtime verification."""
    lowerer = _Lowerer(module, sdk)
    module.body = lowerer.nodes(module.body)
    for terminal in lowerer.execution_terminals:
        if not _type_complete(terminal.lv_type):
            lowerer.diagnostics.append({"source_line": "", "detail": "execution ABI type remains unproven: " + terminal.name})
        if terminal.direction != TerminalDirection.INPUT and terminal.name not in lowerer.outputs:
            lowerer.diagnostics.append({"source_line": "", "detail": "unbound execution output: " + terminal.name})
    module.execution_outputs = lowerer.outputs
    module.dataflow_diagnostics = lowerer.diagnostics
    module.dataflow_status = "unsupported" if lowerer.diagnostics else "complete"
    if module.dataflow_status == "complete":
        _consume_unused_aliases(module)
    module.ir_version = max(module.ir_version, 6)
    return module


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
