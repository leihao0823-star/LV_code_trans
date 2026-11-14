"""Finite primitive supplements driven by fresh terminal roles and saved types."""

from __future__ import annotations

from lv_trans._vendor import ast_compat as ast
import math
from contextlib import contextmanager


RUNTIME = "from . import graph_runtime as _front"


def default_expression(lv_type):
    from .._vendor.lvkit.codegen.ast_utils import to_var_name
    if lv_type is None:
        raise ValueError("Unwired value lacks a saved default type")
    if lv_type.kind == "array":
        return "[]"
    if lv_type.kind == "cluster":
        values = [default_expression(f.type) for f in lv_type.fields]
        if lv_type.typedef_name:
            return "_front.SimpleNamespace(" + ", ".join(
                to_var_name(f.name) + "=" + value for f, value in zip(lv_type.fields, values)) + ")"
        names = [to_var_name(f.name) for f in lv_type.fields]
        return "_front.make_cluster([{}], {!r})".format(", ".join(values), names)
    if lv_type.underlying_type in ("Variant", "LVVariant"):
        return "None"
    if lv_type.underlying_type == "Path":
        return "''"
    if lv_type.underlying_type == "String":
        return "''"
    if lv_type.underlying_type == "Boolean":
        return "False"
    if lv_type.kind in ("enum", "ring") or (lv_type.underlying_type or "").startswith(("Num", "Unit", "FixedPoint")):
        return "0"
    raise ValueError("Unqualified saved default type: " + str(lv_type))


def cluster_constant(typ, value):
    from .._vendor.lvkit.codegen.ast_utils import to_var_name
    if value is None:
        return default_expression(typ)
    if typ.kind == "cluster":
        if isinstance(value, str):
            value = saved_literal(value)
        names = [to_var_name(f.name) for f in typ.fields]
        values = []
        for i, field in enumerate(typ.fields):
            child = value.get(field.name, value.get(names[i])) if isinstance(value, dict) else value[i]
            values.append(cluster_constant(field.type, child))
        return "_front.make_cluster([{}], {!r})".format(", ".join(values), names)
    if typ.kind == "array":
        return "[" + ", ".join(cluster_constant(typ.element_type, v) for v in value) + "]"
    if isinstance(value, float) and not math.isfinite(value):
        return "float({!r})".format(str(value))
    return repr(value)


def _fragment(node, ctx, values, imports=()):
    from .._vendor.lvkit.codegen.fragment import CodeFragment
    statements, bindings = [], {}
    for terminal, expression in values:
        name = ctx.make_output_var("value_" + terminal.id.rsplit("::", 1)[-1], node.id, terminal_id=terminal.id)
        statements.extend(ast.parse(name + " = " + expression).body)
        bindings[terminal.id] = name
    return CodeFragment(statements=statements, bindings=bindings, imports=set(imports))


def _field_paths(fields):
    from .._vendor.lvkit.codegen.ast_utils import to_var_name
    result = []
    def walk(items, prefix):
        for index, field in enumerate(items):
            path = prefix + [(index, to_var_name(field.name))]
            result.append((path, field.type))
            if field.type.kind == "cluster":
                walk(field.type.fields, path)
    walk(fields, [])
    return result


def nmux(node, ctx):
    from .._vendor.lvkit.codegen.fragment import CodeFragment
    agg_in = [t for t in node.terminals if t.nmux_role == "agg" and t.direction == "input"]
    agg_out = [t for t in node.terminals if t.nmux_role == "agg" and t.direction == "output"]
    ins = [t for t in node.terminals if t.nmux_role == "list" and t.direction == "input"]
    outs = [t for t in node.terminals if t.nmux_role == "list" and t.direction == "output"]
    aggregate = (agg_in or agg_out)[0]
    fields = ctx.graph.get_type_fields(aggregate.lv_type, caller_vi_key=ctx.vi_name) or []
    paths = _field_paths(fields)
    if node.node_type in ("mux", "demux"):
        from .._vendor.lvkit.codegen.ast_utils import to_var_name
        paths = [([(i, to_var_name(f.name))], f.type) for i, f in enumerate(fields)]
    value = ctx.resolve(agg_in[0].id) if agg_in else None
    has_aggregate = value is not None
    if ins and outs:
        return CodeFragment(bindings={b.id: ctx.resolve(a.id) or default_expression(b.lv_type)
                                      for a, b in zip(sorted(ins, key=lambda t:t.index), sorted(outs, key=lambda t:t.index))})
    def field_path(term):
        index = term.nmux_field_index
        if index is None or not 0 <= index < len(paths):
            raise ValueError("Unresolved saved cluster field at " + term.id)
        return paths[index]
    if outs:
        if value is None:
            value = default_expression(aggregate.lv_type)
        values = []
        for terminal in outs:
            expression = value
            for index, name in field_path(terminal)[0]:
                expression = "_front.field({}, {}, {!r})".format(expression, index, name)
            values.append((terminal, expression))
        return _fragment(node, ctx, values, [RUNTIME])
    if ins:
        if value is None:
            value = default_expression(aggregate.lv_type)
        updates = []
        for terminal in ins:
            path, typ = field_path(terminal)
            expression = ctx.resolve(terminal.id)
            if expression is None and not ctx.is_wired(terminal.id) and has_aggregate:
                continue
            if expression is None and ctx.is_wired(terminal.id):
                raise ValueError("Unresolved wired bundle input: " + terminal.id)
            expression = expression if expression is not None else default_expression(typ)
            encoding = typ.underlying_type or ""
            if encoding.startswith(("NumInt", "NumUInt")):
                signed = encoding.startswith("NumInt")
                width = int(encoding[6:] if signed else encoding[7:])
                expression = "_front.integer_coerce({}, {}, {})".format(expression, width, signed)
            updates.append("({!r}, {})".format(path, expression))
        expression = "_front.replace_fields({}, [{}])".format(value, ", ".join(updates))
        return _fragment(node, ctx, [(t, expression) for t in agg_out], [RUNTIME])
    return CodeFragment(bindings={t.id:value for t in agg_out if value is not None})


@contextmanager
def graph_rules(saved):
    from .._vendor.lvkit.codegen import nodes
    from .._vendor.lvkit.codegen.nodes import primitive, loop, case
    from .._vendor.lvkit.codegen.context import CodeGenContext
    from .._vendor.lvkit.codegen.nodes.ops import index_array
    from .._vendor.lvkit.codegen.ast_utils import to_var_name
    original = primitive.generate
    previous = {k:nodes._PRIM_CODEGEN.get(k) for k in ("nMux", "mux", "demux", "aBuild", "aIndx", "aReplace", "aInit")}
    old_default = index_array.default_value_expr
    old_loop = loop.generate
    old_error_case = case._generate_error_case

    def error_case(node, ctx, ops_by_frame):
        selector = ctx.resolve(node.selector_terminal)
        if selector is None:
            raise ValueError("Unresolved error Case selector")
        old_values = [(f, f.boolean_value, f.is_default) for f in node.frames]
        for f in node.frames:
            f.boolean_value = not f.is_no_error
            f.is_default = False
        try:
            fragment = case._generate_if_else(node, "_front.field({}, 0, 'status')".format(selector), ctx, ops_by_frame)
            fragment.imports.add(RUNTIME)
            return fragment
        finally:
            for f, value, is_default in old_values:
                f.boolean_value = value
                f.is_default = is_default
    old_constant = CodeGenContext.constant_expression

    def constant(ctx, item):
        if item.lv_type and item.lv_type.kind in ("enum", "ring"):
            return repr(int(item.value))
        if item.lv_type and item.lv_type.kind == "cluster":
            ctx.imports.add(RUNTIME)
            return cluster_constant(item.lv_type, item.value)
        return old_constant(ctx, item)

    def generate_loop(node, ctx):
        fragment = old_loop(node, ctx)
        names = {fragment.bindings.get(t.outer_terminal_uid) for t in ctx.tunnels(node)
                 if t.mode == "CONCATENATING"}
        for statement in fragment.statements:
            for item in ast.walk(statement):
                if (isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute)
                        and item.func.attr == "append" and isinstance(item.func.value, ast.Name)
                        and item.func.value.id in names):
                    item.func.attr = "extend"
        return fragment

    def array_build(node, ctx):
        output = next(t for t in node.terminals if t.direction == "output")
        rank = output.lv_type.dimensions if output.lv_type else None
        if rank is None:
            raise ValueError("Build Array lacks output rank")
        parts = []
        for term in sorted((t for t in node.terminals if t.direction == "input"), key=lambda t:t.index):
            value = ctx.resolve(term.id)
            value = value if value is not None else default_expression(term.lv_type)
            input_rank = term.lv_type.dimensions if term.lv_type and term.lv_type.kind == "array" else 0
            parts.append(value if input_rank == rank else "[" + value + "]")
        return _fragment(node, ctx, [(output, "_front.concatenate([{}])".format(", ".join(parts)))], [RUNTIME])

    def array_init(node, ctx):
        inputs = sorted((t for t in node.terminals if t.direction == "input"), key=lambda t: t.index)
        output = next(t for t in node.terminals if t.direction == "output")
        element = next(t for t in inputs if t.index < 2)
        value = ctx.resolve(element.id) or default_expression(element.lv_type)
        dimensions = []
        for term in inputs:
            if term.index >= 2:
                if not term.lv_type or term.lv_type.underlying_type != "NumInt32":
                    raise ValueError("Initialize Array dimension lacks saved I32 type")
                dimensions.append(ctx.resolve(term.id) or "0")
        return _fragment(node, ctx, [(output, "_front.initialize_array({}, [{}])".format(value, ", ".join(dimensions)))], [RUNTIME])

    def array_index(node, ctx):
        from .._vendor.lvkit.codegen.nodes.terminal_roles import laid_out_roles
        roles = laid_out_roles(node, "aIndx")
        array = roles[0][0][1]
        if array.lv_type.dimensions == 1:
            fragment = (previous["aIndx"] or original)(node, ctx)
            fragment.imports.add(RUNTIME)
            return fragment
        if array.lv_type.dimensions != 2:
            raise ValueError("Unqualified multidimensional Index Array")
        values, last = [], None
        for placed, output in roles[1]:
            indices = [(p, t) for p, t in roles[2] if p.set_number == placed.set_number]
            if output.lv_type.kind != "array" or any(ctx.is_wired(t.id) for p, t in indices if p.dimension != 0):
                raise ValueError("Only saved row slices are qualified for 2D Index Array")
            row = next(t for p, t in indices if p.dimension == 0)
            index = ctx.resolve(row.id)
            if index is None:
                index = "0" if last is None else "({}) + 1".format(last)
            last = index
            values.append((output, "_front.index_row({}, {})".format(ctx.resolve(array.id) or "[]", index)))
        return _fragment(node, ctx, values, [RUNTIME])

    def array_replace(node, ctx):
        from .._vendor.lvkit.codegen.nodes.terminal_roles import laid_out_roles
        roles = laid_out_roles(node, "aReplace")
        array = roles[0][0][1]
        if array.lv_type.dimensions != 1:
            return previous["aReplace"](node, ctx)
        updates = []
        for placed, item in roles.get(2, []):
            indices = [t for p, t in roles[3] if p.set_number == placed.set_number]
            if len(indices) != 1:
                raise ValueError("Invalid saved replacement index")
            expression = ctx.resolve(item.id)
            if expression is None:
                raise ValueError("Missing saved replacement value")
            is_array = item.lv_type.kind == "array"
            updates.append("({}, {}, {})".format(ctx.resolve(indices[0].id) or "None", expression, is_array))
        output = roles[1][0][1]
        schema = aggregate_schema(output.lv_type.element_type)
        return _fragment(node, ctx, [(output, "_front.replace_typed({}, [{}], {!r})".format(
            ctx.resolve(array.id) or "[]", ", ".join(updates), schema))], [RUNTIME])

    def generate(node, ctx):
        by_index = {t.index:t for t in node.terminals}
        outputs = [t for t in node.terminals if t.direction == "output"]
        def resolved(index, default="0"):
            term = by_index.get(index)
            return (ctx.resolve(term.id) if term else None) or default
        if node.prim_id == 1184:
            typ = by_index[0].lv_type
            name = typ.underlying_type if typ else ""
            if not name.startswith(("NumInt", "NumUInt")):
                raise ValueError("Decimal String To Number requires qualified integer output")
            signed = name.startswith("NumInt")
            width = int(name[6:] if signed else name[7:])
            call = "_front.decimal_number({}, {}, {}, {}, {})".format(resolved(4, "''"), resolved(3), resolved(2), width, signed)
            return _fragment(node, ctx, [(t, call + "[{}]".format(t.index)) for t in outputs], [RUNTIME])
        if node.prim_id == 1535:
            call = "_match_pattern({}, {}, {})".format(resolved(0, "''"), resolved(1, "''"), resolved(2))
            return _fragment(node, ctx, [(t, call + "[{}]".format(t.index - 3)) for t in outputs],
                             ["from lvkit.runtime.match_pattern import match_pattern as _match_pattern"])
        if node.prim_id == 2147:
            arguments = [ctx.resolve(t.id) or "None" for t in sorted(node.terminals, key=lambda t: t.index) if t.direction == "input"]
            return _fragment(node, ctx, [(t, "_front.merge_errors([{}])".format(", ".join(arguments))) for t in outputs], [RUNTIME])
        if node.prim_id == 1164:
            typ = by_index[11].lv_type
            if typ.kind != "primitive" or typ.underlying_type != "NumUInt8":
                raise ValueError("Flatten To String currently requires saved U8 input")
            if any(t.index not in (0, 3) and ctx.is_wired(t.id) for t in outputs):
                raise ValueError("Flatten To String type descriptor output is unqualified")
            call = "_front.flatten_u8({}, {})".format(resolved(11), resolved(8, "None"))
            return _fragment(node, ctx, [(t, call + "[{}]".format({0: 0, 3: 1}[t.index]))
                for t in outputs if ctx.is_wired(t.id)], [RUNTIME])
        if node.prim_id == 1165:
            call = "_front.unflatten({}, {!r}, {}, {}, {}, {})".format(
                resolved(11, "''"), aggregate_schema(by_index[2].lv_type), resolved(9), resolved(10, "True"), resolved(8, "None"), resolved(7, default_expression(by_index[2].lv_type)))
            return _fragment(node, ctx, [(t, call + "[{}]".format({0:0, 2:1, 3:2}[t.index])) for t in outputs], [RUNTIME])
        if node.prim_id == 3913:
            call = "_front.replace_substring({}, {}, {}, {})".format(resolved(5, "''"), resolved(4, "''"), resolved(3), resolved(2, "None"))
            return _fragment(node, ctx, [(t, call + "[{}]".format(t.index)) for t in outputs], [RUNTIME])
        if node.prim_id == 1146:
            return _fragment(node, ctx, [(by_index[0], "_num.sgl({})".format(resolved(1)))],
                             ["from . import numeric_semantics as _num"])
        if node.prim_id == 1901:
            return _fragment(node, ctx, [(outputs[0], "_front.search_array({}, {}, {})".format(
                resolved(3, "[]"), resolved(2), resolved(1)))], [RUNTIME])
        if node.prim_id in (1140, 1141, 1142, 1143, 1144, 1145):
            width, signed = {1140:(8, True), 1141:(16, True), 1142:(32, True),
                             1143:(8, False), 1144:(16, False), 1145:(32, False)}[node.prim_id]
            return _fragment(node, ctx, [(by_index[0], "_front.integer_convert({}, {}, {})".format(
                resolved(1), width, signed))], [RUNTIME])
        if node.prim_id == 1169:
            typ = by_index[1].lv_type
            fields = ctx.graph.get_type_fields(typ, caller_vi_key=ctx.vi_name) or []
            if not fields:
                raise ValueError("Cluster To Array lacks saved fields: " + node.id)
            names = [to_var_name(f.name) for f in fields]
            return _fragment(node, ctx, [(by_index[0], "_front.cluster_array({}, {!r})".format(resolved(1), names))], [RUNTIME])
        if node.prim_id == 24201:
            return _fragment(node, ctx, [(t, "flatten_json({}, {!r})".format(resolved(0, "[]"), node.id))
                                         for t in outputs if t.lv_type and t.lv_type.underlying_type == "String"],
                             ["from .runtime_support import flatten_json"])
        if node.prim_id == 1187:
            call = "_front.fractional_number({}, {}, {})".format(resolved(5, "''"), resolved(4), resolved(3, "0.0"))
            return _fragment(node, ctx, [(t, call + "[{}]".format(t.index)) for t in outputs], [RUNTIME])
        if node.prim_id == 1166:
            def spec(term):
                typ = term.lv_type
                array = typ.kind == "array"
                return ((typ.element_type if array else typ).underlying_type, array)
            source_fixed = saved.fixed.get(by_index[0].id.rsplit("::", 1)[-1])
            if source_fixed:
                return _fragment(node, ctx, [(by_index[2], "_num.fixed_bits({}, {})".format(
                    resolved(0), ", ".join(map(repr, source_fixed))))],
                    ["from . import numeric_semantics as _num"])
            return _fragment(node, ctx, [(by_index[2], "_front.numeric_cast({}, {!r}, {!r})".format(
                resolved(0), spec(by_index[0]), spec(by_index[2])))], [RUNTIME])
        return original(node, ctx)

    primitive.generate = generate
    loop.generate = generate_loop
    case._generate_error_case = error_case
    CodeGenContext.constant_expression = constant
    for key in ("nMux", "mux", "demux"):
        nodes._PRIM_CODEGEN[key] = nmux
    nodes._PRIM_CODEGEN["aBuild"] = array_build
    nodes._PRIM_CODEGEN["aInit"] = array_init
    nodes._PRIM_CODEGEN["aIndx"] = array_index
    nodes._PRIM_CODEGEN["aReplace"] = array_replace
    index_array.default_value_expr = lambda typ: ast.parse(default_expression(typ), mode="eval").body
    try:
        yield
    finally:
        primitive.generate = original
        loop.generate = old_loop
        case._generate_error_case = old_error_case
        CodeGenContext.constant_expression = old_constant
        for key, handler in previous.items():
            if handler is None:
                nodes._PRIM_CODEGEN.pop(key, None)
            else:
                nodes._PRIM_CODEGEN[key] = handler
        index_array.default_value_expr = old_default


def aggregate_schema(typ):
    from .._vendor.lvkit.codegen.ast_utils import to_var_name
    if typ is None:
        raise ValueError("Missing saved replacement type")
    if typ.kind == "cluster":
        return ("cluster", [(to_var_name(f.name), aggregate_schema(f.type)) for f in typ.fields])
    if typ.kind == "array":
        return ("array", aggregate_schema(typ.element_type))
    return ("scalar", typ.underlying_type)


def saved_literal(text):
    """Decode parser-rendered constants without executing constructors or code."""
    def read(node):
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, (ast.List, ast.Tuple)):
            values = [read(x) for x in node.elts]
            return tuple(values) if isinstance(node, ast.Tuple) else values
        if isinstance(node, ast.Dict):
            return {read(k): read(v) for k, v in zip(node.keys, node.values)}
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = read(node.operand)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.Name) and node.id in ("nan", "inf"):
            return float(node.id)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            if node.func.id == "Variant" and not node.args:
                return None
            if node.func.id == "Path" and len(node.args) == 1:
                value = read(node.args[0])
                if not isinstance(value, str):
                    raise ValueError("Saved Path requires text")
                return value
        raise ValueError("Unsupported saved constant expression: " + type(node).__name__)
    return read(ast.parse(text, mode="eval").body)
