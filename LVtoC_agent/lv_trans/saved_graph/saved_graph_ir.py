"""Bridge qualified lvkit graph-lowering programs to the shared project IR.

The input is the structured result of graph lowering, not Advisor text. Frozen
lowering programs must remain bound to their saved graph and source identities;
this adapter alone is not a general VI reader or a replacement node lowerer.
"""

from __future__ import annotations

from lv_trans._vendor import ast_compat as ast
import copy
import hashlib
import json
import math
import re
from pathlib import Path

from ..ir.nodes import IrModule, IrNodeKind, TypedIrNode
from ..ir.structured_program import PROFILE, identifier, validate_program
from ..ir.type_codec import array_type, type_to_dict
from ..ir.types import LvType, LvTypeKind, Terminal, TerminalDirection

_OPERATORS = {
    ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.FloorDiv: "//",
    ast.Mod: "%", ast.Pow: "**", ast.LShift: "<<", ast.RShift: ">>", ast.BitAnd: "&",
    ast.BitOr: "|", ast.BitXor: "^", ast.USub: "-", ast.UAdd: "+", ast.Invert: "~",
    ast.Not: "not", ast.And: "and", ast.Or: "or", ast.Eq: "==", ast.NotEq: "!=",
    ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.In: "in",
    ast.NotIn: "not in", ast.Is: "is", ast.IsNot: "is not",
}


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     allow_nan=False).encode("utf-8")).hexdigest()


def saved_type(shape):
    """Retain exact numeric encoding beside the existing broad IR category."""
    if not shape:
        return LvType()
    if isinstance(shape, dict):
        kind = shape.get("kind")
        if kind == "array":
            return array_type(saved_type(shape.get("element_type")), shape.get("dimensions") or 1)
        if kind == "cluster":
            return LvType(LvTypeKind.CLUSTER, fields=[
                (f["name"], saved_type(f["type"])) for f in shape.get("fields") or []])
        name = shape.get("underlying_type")
    else:
        kind = shape[0]
        if kind == "array":
            return array_type(saved_type(shape[2]), shape[1])
        if kind == "cluster":
            return LvType(LvTypeKind.CLUSTER, fields=[(n, saved_type(t)) for n, t in shape[1]])
        name = shape[1] if len(shape) > 1 else None
    primitive = {"Boolean": LvTypeKind.BOOLEAN, "String": LvTypeKind.STRING,
                 "Path": LvTypeKind.PATH, "Variant": LvTypeKind.VARIANT,
                 "LVVariant": LvTypeKind.VARIANT, "FixedPoint": LvTypeKind.DBL}
    if name and (name.startswith("NumFloat") or name.startswith("UnitFloat")):
        category = LvTypeKind.DBL
    elif name and (name.startswith("NumUInt") or name.startswith("UnitUInt")):
        category = LvTypeKind.U32 if not name.endswith("64") else LvTypeKind.I64
    elif name and (name.startswith("NumInt") or name.startswith("UnitInt")):
        category = LvTypeKind.I64 if name.endswith("64") else LvTypeKind.I32
    else:
        category = primitive.get(name, LvTypeKind.ENUM if kind == "enum" else LvTypeKind.UNKNOWN)
    result = LvType(category)
    if name and (name.startswith(("Num", "Unit")) or name == "FixedPoint"):
        result.numeric_format = {"encoding": name}
        if name == "FixedPoint" and isinstance(shape, dict) and shape.get("saved_fixed_format"):
            result.numeric_format.update(shape["saved_fixed_format"])
        width = re.search(r"(\d+)$", name)
        if width:
            result.numeric_format["width"] = int(width.group(1))
            result.numeric_format["signed"] = "UInt" not in name
            result.numeric_format["representation"] = "float" if "Float" in name else "integer"
    return result


class _ProgramLowerer:
    def __init__(self, result_name, result_fields, json_intrinsics=()):
        self.result_name = result_name
        self.result_fields = result_fields
        self.entry = False
        self.serial = 0
        self.json_intrinsics = frozenset(json_intrinsics)

    def expr(self, node):
        if node is None:
            return {"op": "constant", "value": None}
        if isinstance(node, ast.Constant):
            if isinstance(node.value, float) and not math.isfinite(node.value):
                return {"op": "invoke", "args": [{"op": "read", "name": "float"},
                                                {"op": "constant", "value": str(node.value)}]}
            if isinstance(node.value, complex):
                return {"op": "invoke", "args": [{"op": "read", "name": "complex"},
                                                self.expr(ast.Constant(value=node.value.real)),
                                                self.expr(ast.Constant(value=node.value.imag))]}
            return {"op": "constant", "value": node.value}
        if isinstance(node, ast.JoinedStr):
            parts = []
            for item in node.values:
                if isinstance(item, ast.FormattedValue):
                    value = item.value
                    if item.conversion != -1:
                        value = ast.Call(func=ast.Name(id={115: "str", 114: "repr", 97: "ascii"}[item.conversion], ctx=ast.Load()), args=[value], keywords=[])
                    parts.append(ast.Call(func=ast.Name(id="format", ctx=ast.Load()), args=[value, item.format_spec or ast.Constant(value="")], keywords=[]))
                else:
                    parts.append(item)
            expression = ast.Call(func=ast.Attribute(value=ast.Constant(value=""), attr="join", ctx=ast.Load()), args=[ast.List(elts=parts, ctx=ast.Load())], keywords=[])
            return self.expr(expression)
        if isinstance(node, ast.Name):
            return {"op": "read", "name": identifier(node.id)}
        if isinstance(node, ast.Attribute):
            return {"op": "member", "name": identifier(node.attr), "args": [self.expr(node.value)]}
        if isinstance(node, ast.Subscript):
            subscript = node.slice.value if isinstance(node.slice, ast.Index) else node.slice
            return {"op": "element", "args": [self.expr(node.value), self.expr(subscript)]}
        if isinstance(node, ast.Slice):
            return {"op": "slice", "args": [self.expr(v) if v is not None else None
                                              for v in (node.lower, node.upper, node.step)]}
        if isinstance(node, (ast.Tuple, ast.List)):
            return {"op": "tuple" if isinstance(node, ast.Tuple) else "list",
                    "args": [self.expr(x) for x in node.elts]}
        if isinstance(node, ast.Dict):
            if any(key is None for key in node.keys):
                raise ValueError("Dictionary expansion is outside the saved-graph profile")
            return {"op": "map", "args": [self.expr(x) for pair in zip(node.keys, node.values) for x in pair]}
        if isinstance(node, (ast.BinOp, ast.UnaryOp, ast.BoolOp)):
            if isinstance(node, ast.BinOp):
                op, values = "binary_value", [node.left, node.right]
            elif isinstance(node, ast.UnaryOp):
                op, values = "unary_value", [node.operand]
            else:
                op, values = "boolean", node.values
            return {"op": op, "operator": _OPERATORS[type(node.op)], "args": [self.expr(x) for x in values]}
        if isinstance(node, ast.Compare):
            return {"op": "comparison", "operators": [_OPERATORS[type(x)] for x in node.ops],
                    "args": [self.expr(node.left)] + [self.expr(x) for x in node.comparators]}
        if isinstance(node, ast.IfExp):
            return {"op": "choose", "args": [self.expr(node.test), self.expr(node.body), self.expr(node.orelse)]}
        if isinstance(node, ast.Call):
            if any(k.arg is None for k in node.keywords) or any(isinstance(x, ast.Starred) for x in node.args):
                raise ValueError("Dynamic call expansion is outside the saved-graph profile")
            if isinstance(node.func, ast.Name) and node.func.id in self.json_intrinsics:
                if len(node.args) != 2 or node.keywords:
                    raise ValueError("Flatten I32 JSON requires a value and source node identity")
                return {"op": "flatten_i32_json", "args": [self.expr(x) for x in node.args]}
            return {"op": "invoke", "args": [self.expr(node.func)] + [self.expr(x) for x in node.args],
                    "keywords": [(identifier(k.arg), self.expr(k.value)) for k in node.keywords]}
        if isinstance(node, (ast.ListComp, ast.GeneratorExp)):
            if any(x.is_async for x in node.generators):
                raise ValueError("Asynchronous graph lowering is not supported")
            return {"op": "comprehension", "materialized": isinstance(node, ast.ListComp),
                    "args": [self.expr(node.elt)], "generators": [
                        {"target": self.expr(g.target), "iterable": self.expr(g.iter),
                         "conditions": [self.expr(x) for x in g.ifs]} for g in node.generators]}
        raise ValueError("Unsupported saved-graph expression: " + type(node).__name__)

    def statement(self, node):
        self.serial += 1
        attrs = {"structured": True, "id": "lowered_" + str(self.serial),
                 "disposition": {"status": "lowered", "reason": "finite saved-graph lowering program"}}
        children = []
        if isinstance(node, ast.Assign):
            kind = IrNodeKind.ASSIGN
            attrs.update(operation="assign", targets=[self.expr(t) for t in node.targets], expression=self.expr(node.value))
        elif isinstance(node, ast.Expr):
            kind = IrNodeKind.CALL
            attrs.update(operation="effect", expression=self.expr(node.value))
        elif isinstance(node, ast.Return):
            kind = IrNodeKind.RETURN
            values = [self.expr(node.value)]
            if self.entry:
                call = node.value
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id != self.result_name:
                    raise ValueError("Entry return must project the declared connector result")
                if call.args or [k.arg for k in call.keywords] != self.result_fields:
                    raise ValueError("Entry output field order differs from its result declaration")
                values = [self.expr(k.value) for k in call.keywords]
            attrs.update(operation="return", values=values)
        elif isinstance(node, ast.If):
            kind = IrNodeKind.IF
            yes, no = self.statements(node.body), self.statements(node.orelse)
            attrs.update(operation="if", condition=self.expr(node.test), then_count=len(yes))
            children = yes + no
        elif isinstance(node, ast.While):
            if node.orelse:
                raise ValueError("While-else is outside the saved-graph profile")
            kind = IrNodeKind.WHILE
            attrs.update(operation="while", condition=self.expr(node.test))
            children = self.statements(node.body)
        elif isinstance(node, ast.For):
            if node.orelse:
                raise ValueError("For-else is outside the saved-graph profile")
            kind = IrNodeKind.FOR
            attrs.update(operation="for", target_expression=self.expr(node.target), iterable=self.expr(node.iter))
            children = self.statements(node.body)
        elif type(node).__name__ == "Match":
            kind = IrNodeKind.CASE
            attrs.update(operation="case", selector=self.expr(node.subject))
            for case in node.cases:
                if case.guard:
                    raise ValueError("Guarded pattern matching is outside the saved-graph profile")
                pattern = case.pattern
                default = type(pattern).__name__ == "MatchAs" and pattern.name is None and pattern.pattern is None
                if type(pattern).__name__ == "MatchValue":
                    matches = [self.expr(pattern.value)]
                elif type(pattern).__name__ == "MatchSingleton":
                    matches = [self.expr(ast.Constant(value=pattern.value))]
                elif default:
                    matches = []
                else:
                    raise ValueError("Unsupported saved Case selector pattern")
                children.append(TypedIrNode(IrNodeKind.CASE, attrs={
                    "structured": True, "operation": "branch", "default": default, "matches": matches},
                    children=self.statements(case.body)))
        elif isinstance(node, (ast.Break, ast.Pass, ast.Raise)):
            kind = IrNodeKind.INTRINSIC
            attrs["operation"] = type(node).__name__.lower()
            if isinstance(node, ast.Raise):
                if node.cause or node.exc is None:
                    raise ValueError("Only explicit diagnostic raises are supported")
                attrs["expression"] = self.expr(node.exc)
        else:
            raise ValueError("Unsupported saved-graph statement: " + type(node).__name__)
        return TypedIrNode(kind, attrs=attrs, children=children)

    def statements(self, nodes):
        return [self.statement(node) for node in nodes]

    def function(self, node, entry=False, implicit_empty_result=False):
        if node.decorator_list or node.args.vararg or node.args.kwarg or node.args.kwonlyargs or node.args.posonlyargs:
            raise ValueError("Unsupported saved-graph function interface")
        defaults = [None] * (len(node.args.args) - len(node.args.defaults)) + list(node.args.defaults)
        parameters = [{"name": identifier(arg.arg), "default": self.expr(value) if value is not None else None}
                      for arg, value in zip(node.args.args, defaults)]
        self.entry = entry
        body = list(node.body)
        if implicit_empty_result:
            if any(isinstance(statement, ast.Return) for statement in ast.walk(node)):
                raise ValueError("Output-free saved graph has an explicit return")
            body.append(ast.Return(value=ast.Call(func=ast.Name(id=self.result_name, ctx=ast.Load()),
                                                  args=[], keywords=[])))
        return TypedIrNode(IrNodeKind.FUNCTION, attrs={"structured": True, "operation": "function",
            "name": identifier(node.name), "parameters": parameters, "entry": entry}, children=self.statements(body))


def build_saved_graph_module(vi_path, graph_record, lowered_tree, connector_pane, *, source_sha256):
    """Import a hash-bound graph lowering tree; no source execution or VI IO.

    Caller verifies actual source bytes. The provenance records a graph/program
    pair, not a claim that every statement has an independently proven node UID.
    """
    if not isinstance(lowered_tree, ast.Module):
        raise ValueError("Expected a structured lowering AST")
    if graph_record.get("sha256") != source_sha256 or len(source_sha256) != 64:
        raise ValueError("Saved graph/source identity mismatch")
    functions = [x for x in lowered_tree.body if isinstance(x, ast.FunctionDef)]
    classes = [x for x in lowered_tree.body if isinstance(x, ast.ClassDef)]
    entry = next((f for f in functions if f.name == graph_record.get("module")), None)
    if entry is None:
        raise ValueError("Saved graph entry is not present in lowering program")
    implicit_empty_result = not classes and not any(pin["direction"] == "output" for pin in connector_pane)
    fields = []
    if implicit_empty_result:
        result_name = entry.name + "_result"
    else:
        if len(classes) != 1:
            raise ValueError("Expected one connector result declaration")
        result = classes[0]
        if result.decorator_list or len(result.bases) != 1 or not isinstance(result.bases[0], ast.Name) or result.bases[0].id != "NamedTuple":
            raise ValueError("Unsupported result declaration")
        result_name = result.name
        for node in result.body:
            if not isinstance(node, ast.AnnAssign) or node.value is not None or not isinstance(node.target, ast.Name):
                raise ValueError("Only declared connector result fields are supported")
            fields.append(identifier(node.target.id))
    params = [a.arg for a in entry.args.args]
    if len(set(params)) != len(params) or len(set(fields)) != len(fields):
        raise ValueError("Duplicate connector names")
    terminals, panel_terminals, bindings = [], [], []
    for direction, targets in (("input", params), ("output", fields)):
        pins = [p for p in connector_pane if p["direction"] == direction]
        for name in targets:
            matches = [p for p in pins if p.get("arg_name") == name]
            if not matches and re.fullmatch(r"connector_slot_\d+", name):
                matches = [p for p in pins if p["slot"] == int(name.rsplit("_", 1)[1])]
            if not matches and name.startswith("output_"):
                matches = [p for p in pins if p.get("arg_name") == name[len("output"):]]
            if len(matches) != 1:
                raise ValueError("Saved connector name is missing or ambiguous: " + name)
            pin = matches[0]
            terminal = Terminal(pin["arg_name"], TerminalDirection(direction), saved_type(pin.get("type")))
            panel_terminals.append(terminal)
            if pin["slot"] is not None:
                terminals.append(terminal)
            bindings.append({"name": name, "public_name": pin["arg_name"], "label": pin.get("label"), "direction": direction,
                             "slot": pin["slot"], "uid": pin.get("uid")})
            if pin.get("wiring_rule") is not None:
                bindings[-1]["wiring_rule"] = pin["wiring_rule"]
    imports = []
    for node in lowered_tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                continue
            module = node.module if isinstance(node, ast.ImportFrom) else None
            level = node.level if isinstance(node, ast.ImportFrom) else 0
            if module and any(not part.isidentifier() for part in module.split(".")):
                raise ValueError("Invalid dependency module")
            imports.append({"module": module, "level": level,
                            "names": [(identifier(a.name), identifier(a.asname) if a.asname else None) for a in node.names]})
        elif not isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
                raise ValueError("Unsupported top-level graph operation")
    json_intrinsics = [alias or name for record in imports
                       if record["module"] == "runtime_support" and record["level"] == 1
                       for name, alias in record["names"] if name == "flatten_json"]
    lowerer = _ProgramLowerer(result_name, fields, json_intrinsics)
    header = TypedIrNode(IrNodeKind.COMMENT, attrs={
        "structured_profile": PROFILE, "entry": entry.name, "result_name": result_name,
        "result_fields": fields, "imports": imports, "connector_bindings": bindings,
        "source_sha256": source_sha256, "graph_sha256": _digest(graph_record),
        "lowering_ast_sha256": hashlib.sha256(ast.dump(lowered_tree, include_attributes=False).encode()).hexdigest(),
        "saved_graph": copy.deepcopy(graph_record),
        "provenance_scope": "saved graph and qualified lowering program; no universal node lowering claim",
    })
    output_names = [b["public_name"] for b in bindings if b["direction"] == "output" and b["slot"] is not None]
    module = IrModule(str(vi_path), Path(vi_path).stem, "function", terminals=terminals, panel_terminals=panel_terminals,
        capability_strategy=PROFILE, interface_status="declared", dataflow_status="complete",
        extraction_source="lvkit_saved_graph_lowering", output_slots={n: i for i, n in enumerate(output_names)},
        callees=list(dict.fromkeys(c["callee"] for c in graph_record.get("calls", [])
                                  if c.get("callee") and c.get("frame_scope") == "enabled")),
        body=[header] + [lowerer.function(f, entry=f is entry, implicit_empty_result=f is entry and implicit_empty_result)
                         for f in functions])
    validate_program(module)
    header.attrs["type_contract"] = {
        "version": 1, "value_model": "tagged-values",
        "connectors": [{"name": t.name, "direction": t.direction.value,
                         "type": type_to_dict(t.lv_type)} for t in module.terminals],
        "saved_terminals": copy.deepcopy(graph_record.get("terminal_types", {})),
        "type_pool": copy.deepcopy(graph_record.get("type_pool", {})),
        "unknown_is_dynamic": True,
    }
    return module
