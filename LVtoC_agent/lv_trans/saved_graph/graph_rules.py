"""Finite primitive supplements driven by fresh terminal roles and saved types."""

from __future__ import annotations

from lv_trans._vendor import ast_compat as ast
import math
from contextlib import contextmanager
from xml.etree import ElementTree as ET

from .aggregate_evidence import SavedAggregateLayouts, waveform_layout

RUNTIME = "from . import graph_runtime as _front"
ARRAY_RUNTIME = "from . import lv_runtime as _lv"
_BOOLEAN_OPERATIONS = {1061: "and", 1062: "or", 1063: "xor", 1064: "not",
                       1071: "nand", 1072: "nor", 1073: "xnor"}
_NUMERIC_UNARY = {1059: "reciprocal", 1060: "sqrt", 23059: "square"}
_REAL_TRANSCENDENTALS = {1209: "log", 1211: "exp", 1212: "pow10", 1221: "log1p", 1222: "expm1"}
_ARRAY_ARITHMETIC = {1050: "add", 1051: "sub", 1052: "mul"}
_REAL_ENCODINGS = {"NumFloat32", "NumFloat64"}
_INTEGER_ENCODINGS = {"Num{}Int{}".format(sign, width) for sign in ("", "U") for width in (8, 16, 32, 64)}
_COMPLEX_ENCODINGS = {"NumComplex64", "NumComplex128"}


def call_wire_coercion(source, destination):
    """Numeric representation changes evidenced at both ends of a saved call wire."""
    if source is None or destination is None or source.kind != destination.kind:
        return None
    if destination.kind == "cluster" and source.fields and destination.fields:
        from .._vendor.lvkit.codegen.ast_utils import to_var_name
        if len(source.fields) != len(destination.fields):
            return None
        fields = []
        layout = []
        renamed = False
        for index, (src, dst) in enumerate(zip(source.fields, destination.fields)):
            source_name = to_var_name(src.name)
            target_name = to_var_name(dst.name)
            conversion = call_wire_coercion(src.type, dst.type)
            if conversion:
                fields.append((index, target_name, conversion))
            renamed = renamed or source_name != target_name
            layout.append((target_name, conversion or ("scalar", ""), source_name))
        if renamed:
            return ("cluster", layout)
        return ("fields", fields) if fields else None
    if destination.kind == "array" and source.dimensions == destination.dimensions:
        conversion = call_wire_coercion(source.element_type, destination.element_type)
        if conversion:
            for _ in range(destination.dimensions or 1):
                conversion = ("array", conversion)
        return conversion
    old, new = source.underlying_type, destination.underlying_type
    numeric = _INTEGER_ENCODINGS | _REAL_ENCODINGS
    return ("scalar", new) if old != new and old in numeric and new in numeric else None


def default_expression(lv_type, *, positional_clusters=False):
    from .._vendor.lvkit.codegen.ast_utils import to_var_name
    if lv_type is None:
        raise ValueError("Unwired value lacks a saved default type")
    if lv_type.kind == "array":
        return "[]"
    if lv_type.kind == "cluster":
        values = [default_expression(f.type, positional_clusters=positional_clusters) for f in lv_type.fields]
        if lv_type.typedef_name and not positional_clusters:
            return "_front.SimpleNamespace(" + ", ".join(
                to_var_name(f.name) + "=" + value for f, value in zip(lv_type.fields, values)) + ")"
        names = [to_var_name(f.name) for f in lv_type.fields]
        return "_front.make_cluster([{}], {!r})".format(", ".join(values), names)
    if lv_type.underlying_type in ("Variant", "LVVariant", "Picture"):
        return "None"
    if lv_type.underlying_type == "Refnum" and lv_type.ref_type == "Queue":
        return "None"
    if lv_type.underlying_type == "Path":
        return "''"
    if lv_type.underlying_type == "String":
        return "''"
    if lv_type.underlying_type == "Boolean":
        return "False"
    if lv_type.measure_flavor == "TimeStamp":
        return "(0, 0)"
    waveform = waveform_layout(lv_type) if lv_type.measure_flavor else None
    if waveform is not None:
        return cluster_constant(waveform, {"dt": 1.0})
    if lv_type.underlying_type in _REAL_ENCODINGS:
        return "0.0"
    if lv_type.underlying_type in _COMPLEX_ENCODINGS:
        return "0j"
    if lv_type.kind in ("enum", "ring") or (lv_type.underlying_type or "").startswith(("Num", "Unit", "FixedPoint")):
        return "0"
    raise ValueError("Unqualified saved default type: " + str(lv_type))


def cluster_constant(typ, value):
    from .._vendor.lvkit.codegen.ast_utils import to_var_name
    waveform = waveform_layout(typ) if typ.measure_flavor else None
    if waveform is not None and value is not None:
        return cluster_constant(waveform, value)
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
        return _array_constant(typ.element_type, value, typ.dimensions or 1)
    if typ.underlying_type in _REAL_ENCODINGS and type(value) is int and value == 0:
        return "0.0"
    if isinstance(value, float) and not math.isfinite(value):
        return "float({!r})".format(str(value))
    return repr(value)


def _array_constant(element_type, values, rank):
    if not isinstance(values, (list, tuple)) or rank < 1 or element_type is None:
        raise ValueError("saved array default does not match its declared rank and element type")
    if rank == 1:
        entries = [cluster_constant(element_type, value) for value in values]
    else:
        entries = [_array_constant(element_type, value, rank - 1) for value in values]
    return "[" + ", ".join(entries) + "]"


def _fragment(node, ctx, values, imports=()):
    from .._vendor.lvkit.codegen.fragment import CodeFragment
    statements, bindings = [], {}
    for terminal, expression in values:
        name = ctx.make_output_var("value_" + terminal.id.rsplit("::", 1)[-1], node.id, terminal_id=terminal.id)
        statements.extend(ast.parse(name + " = " + expression).body)
        bindings[terminal.id] = name
    return CodeFragment(statements=statements, bindings=bindings, imports=set(imports))


def _logic_schema(typ):
    from .._vendor.lvkit.codegen.ast_utils import to_var_name

    if typ is not None and typ.kind == "array" and typ.dimensions:
        schema = _logic_schema(typ.element_type)
        for _ in range(typ.dimensions):
            schema = ("array", schema)
        return schema
    if typ is not None and typ.kind == "cluster" and typ.fields:
        return ("cluster", [(to_var_name(f.name), _logic_schema(f.type)) for f in typ.fields])
    if typ is not None and typ.underlying_type == "Boolean":
        return ("boolean", None)
    if typ is not None and typ.underlying_type and typ.underlying_type.startswith(("NumInt", "NumUInt")):
        signed = typ.underlying_type.startswith("NumInt")
        width = int(typ.underlying_type[6 if signed else 7:])
        return ("integer", (width, signed))
    raise ValueError("Aggregate Boolean operation lacks saved Boolean or integer output type")


def _numeric_shape(term):
    typ = term.lv_type
    if typ and typ.kind == "array" and typ.dimensions and not typ.typedef_name and not typ.typedef_path:
        return typ.dimensions, typ.element_type.underlying_type if typ.element_type else None
    return 0, typ.underlying_type if typ else None


def _exponential_schema(typ):
    from .._vendor.lvkit.codegen.ast_utils import to_var_name

    if typ is None:
        return None
    if typ.kind == "array" and typ.dimensions:
        child = _exponential_schema(typ.element_type)
        if child is not None:
            return ("array", typ.dimensions, child)
    if typ.kind == "cluster" and typ.fields:
        fields = [(to_var_name(f.name), _exponential_schema(f.type)) for f in typ.fields]
        if all(child is not None for _, child in fields) and len({name for name, _ in fields}) == len(fields):
            return ("cluster", fields)
    if typ.underlying_type in _REAL_ENCODINGS | _COMPLEX_ENCODINGS:
        return typ.underlying_type
    return None


def _complex_primitive(node, ctx, slots):
    operation, input_slots, output_slots = {
        1044: ("components", (0,), (1, 2)),
        1045: ("polar", (0,), (1, 2)),
        1046: ("rectangular", (2, 1), (0,)),
        1047: ("from_polar", (2, 1), (0,)),
        1048: ("conjugate", (1,), (0,)),
    }[node.prim_id]
    if not all(index in slots for index in input_slots + output_slots):
        raise ValueError("Incomplete saved {} terminal layout: {}".format(operation, node.id))
    inputs = [slots[index] for index in input_slots]
    outputs = [slots[index] for index in output_slots]
    source_encodings = _REAL_ENCODINGS | _INTEGER_ENCODINGS if operation in ("rectangular", "from_polar") else _COMPLEX_ENCODINGS
    target_encodings = _COMPLEX_ENCODINGS if operation in ("rectangular", "from_polar", "conjugate") else _REAL_ENCODINGS
    shapes = [_numeric_shape(term) for term in inputs]
    rank = max(shape[0] for shape in shapes)
    if (any(term.direction != "input" or encoding not in source_encodings or dimension not in (0, rank)
            for term, (dimension, encoding) in zip(inputs, shapes))
            or any(term.direction != "output" or _numeric_shape(term)[0] != rank
                   or _numeric_shape(term)[1] not in target_encodings for term in outputs)):
        raise ValueError("Unqualified saved {} terminal shape: {}".format(operation, node.id))
    arguments = [_arithmetic_operand(term, ctx) for term in inputs]
    input_ranks = tuple(dim for dim, _ in shapes)
    values = []
    for position, output in enumerate(outputs):
        encoding = _numeric_shape(output)[1]
        expression = "_front.complex_numeric({!r}, [{}], {!r}, {!r}, {})".format(
            operation, ", ".join(arguments), input_ranks, encoding, position)
        values.append((output, expression))
    return _fragment(node, ctx, values, [RUNTIME])


def _array_arithmetic_encoding(output, inputs):
    rank, encoding = _numeric_shape(output)
    shapes = [_numeric_shape(term) for term in inputs]
    allowed = (encoding, "NumInt32") if encoding == "NumFloat64" else (encoding,)
    if (rank and any(dim == rank for dim, _ in shapes) and any(name == encoding for _, name in shapes)
            and all(dim in (0, rank) and name in allowed for dim, name in shapes)):
        return encoding
    return None


def _arithmetic_operand(term, ctx):
    value = ctx.resolve(term.id)
    if value is not None:
        return value
    if ctx.is_wired(term.id):
        raise ValueError("Unresolved wired numeric operand: " + term.id)
    return default_expression(term.lv_type)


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


def nmux(node, ctx, layouts, class_values=None, indicator_reads=None):
    from .._vendor.lvkit.codegen.ast_utils import to_var_name
    from .._vendor.lvkit.codegen.fragment import CodeFragment
    agg_in = [t for t in node.terminals if t.nmux_role == "agg" and t.direction == "input"]
    agg_out = [t for t in node.terminals if t.nmux_role == "agg" and t.direction == "output"]
    ins = [t for t in node.terminals if t.nmux_role == "list" and t.direction == "input"]
    outs = [t for t in node.terminals if t.nmux_role == "list" and t.direction == "output"]
    aggregate = (agg_in or agg_out)[0]
    aggregate_type = aggregate.lv_type
    owner = aggregate_type.classname if aggregate_type else None
    waveform = waveform_layout(aggregate_type)
    value = ctx.resolve(agg_in[0].id) if agg_in else None
    if value is None and agg_in and indicator_reads:
        source = ctx.get_source(agg_in[0].id)
        if source is not None:
            value = indicator_reads.get(source.src_terminal)
    has_aggregate = value is not None
    if ins and outs:
        return CodeFragment(bindings={b.id: ctx.resolve(a.id) or default_expression(b.lv_type)
                                      for a, b in zip(sorted(ins, key=lambda t:t.index), sorted(outs, key=lambda t:t.index))})
    if not ins and not outs:
        return CodeFragment(bindings={t.id: value for t in agg_out if value is not None})
    if owner:
        fields = layouts.class_fields(owner) or []
    elif waveform is not None:
        fields = waveform.fields
    else:
        fields = (ctx.graph.get_type_fields(aggregate_type, caller_vi_key=ctx.vi_name) or []) if aggregate_type else []
    paths = _field_paths(fields)
    if node.node_type in ("mux", "demux") or waveform is not None:
        paths = [([(i, to_var_name(f.name))], f.type) for i, f in enumerate(fields)]

    def field_path(term):
        index = term.nmux_field_index
        if waveform is not None and node.node_type == "nMux":
            index, _ = _waveform_field(aggregate_type, waveform, term)
        if index is None or not 0 <= index < len(paths):
            raise ValueError("Unresolved saved cluster field at " + term.id)
        return paths[index]

    resolved_paths = {terminal.id: field_path(terminal) for terminal in ins + outs}
    if value is None and agg_in and ctx.is_wired(agg_in[0].id):
        raise ValueError("Unresolved wired aggregate at " + aggregate.id)
    if owner and _unavailable_class_operand(value):
        detail = class_values.failures.get(owner) if class_values is not None else None
        raise ValueError("Saved class default or constant is unavailable for " + owner + (": " + detail if detail else ""))
    if outs:
        if value is None:
            value = default_expression(aggregate_type)
        original_value = value
        if owner:
            value = "_front.class_fields({}, {!r})".format(value, owner)
        values = []
        for terminal in outs:
            expression = value
            for index, name in resolved_paths[terminal.id][0]:
                expression = "_front.field({}, {}, {!r})".format(expression, index, name)
            values.append((terminal, expression))
        fragment = _fragment(node, ctx, values, [RUNTIME])
        fragment.bindings.update({t.id: original_value for t in agg_out})
        return fragment
    if ins:
        if value is None:
            value = default_expression(aggregate_type)
        updates = []
        imports = {RUNTIME}
        for terminal in ins:
            path, typ = resolved_paths[terminal.id]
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
            elif encoding == "NumFloat32":
                expression = "_num.sgl({})".format(expression)
                imports.add("from . import numeric_semantics as _num")
            elif typ.kind in ("cluster", "array"):
                incoming = ctx.graph.incoming_edges(terminal.id)
                if len(incoming) == 1:
                    source = ctx.graph.get_terminal(incoming[0].terminal_id)
                    schema = call_wire_coercion(source.lv_type if source else None, typ)
                    if schema:
                        expression = "_front.coerce_shape({}, {!r})".format(expression, schema)
            updates.append("({!r}, {})".format(path, expression))
        if owner:
            expression = "_front.replace_class_fields({}, {!r}, [{}])".format(value, owner, ", ".join(updates))
        else:
            expression = "_front.replace_fields({}, [{}])".format(value, ", ".join(updates))
        return _fragment(node, ctx, [(t, expression) for t in agg_out], imports)


def _waveform_field(aggregate_type, layout, terminal):
    from .._vendor.lvkit.codegen.ast_utils import to_var_name
    from .._vendor.lvkit.measure_data import measure_data_field_name

    component = measure_data_field_name(aggregate_type.measure_flavor, terminal.nmux_field_index)
    for index, field in enumerate(layout.fields):
        if field.name == component:
            return index, to_var_name(component)
    raise ValueError("Unresolved saved waveform component at " + terminal.id)


def _unavailable_class_operand(value):
    if value is None:
        return True
    expression = ast.parse(value, mode="eval").body
    return isinstance(expression, ast.Constant) and (expression.value is None or isinstance(expression.value, str))


def _string_subset(node, ctx):
    slots = {term.index: term for term in node.terminals}
    if set(slots) != {0, 1, 2, 3} or slots[0].direction != "output":
        raise ValueError("Unqualified String Subset terminal layout: " + node.id)
    values = {}
    for index, default in ((1, None), (2, "0"), (3, "''")):
        term = slots[index]
        if term.direction != "input":
            raise ValueError("Unqualified String Subset input slot: " + term.id)
        if ctx.is_wired(term.id):
            values[index] = ctx.resolve(term.id)
            if values[index] is None:
                raise ValueError("Unresolved wired String Subset input: " + term.id)
        else:
            values[index] = default
    result = "({})[max(0, {}):]".format(values[3], values[2])
    if values[1] is not None:
        result += "[:max(0, {})]".format(values[1])
    return _fragment(node, ctx, [(slots[0], result)])


def _scan_from_string(node, ctx):
    terminals = sorted(node.terminals, key=lambda t: t.index)
    directions = ["input", "input", "output", "input", "output", "input", "output", "input", "output"]
    if ([t.index for t in terminals] != list(range(9))
            or [t.direction for t in terminals] != directions
            or any(ctx.is_wired(terminals[i].id) for i in (2, 3, 4, 5, 6))
            or any(not terminals[i].lv_type or terminals[i].lv_type.underlying_type != "NumUInt8"
                   for i in (7, 8))):
        raise ValueError("Unqualified Scan From String terminal layout: " + node.id)
    fmt = ctx.resolve(terminals[0].id)
    expression = ast.parse(fmt, mode="eval").body if fmt else None
    if not isinstance(expression, ast.Constant) or not isinstance(expression.value, str):
        raise ValueError("Scan From String requires a saved literal format: " + node.id)
    prefix, specifier, suffix = expression.value.partition("%d")
    if (not specifier or any(c == "%" or c.isspace() or ord(c) >= 128 for c in prefix + suffix)):
        raise ValueError("Unqualified Scan From String format: " + repr(expression.value))
    values = []
    for i, default in ((1, "''"), (7, "0")):
        value = ctx.resolve(terminals[i].id)
        if value is None and ctx.is_wired(terminals[i].id):
            raise ValueError("Unresolved wired Scan From String input: " + terminals[i].id)
        values.append(value if value is not None else default)
    call = "_front.scan_decimal_u8({}, {!r}, {!r}, {})".format(values[0], prefix, suffix, values[1])
    return _fragment(node, ctx, [(terminals[8], call)], [RUNTIME])


def _format_into_string(node, ctx):
    terminals = {term.index: term for term in node.terminals}
    for slot, direction in ((0, "input"), (1, "input"), (2, "output"),
                            (3, "input"), (4, "output")):
        if slot not in terminals or terminals[slot].direction != direction:
            raise ValueError("Unqualified Format Into String terminal layout: " + node.id)

    def operand(term, default):
        if not ctx.is_wired(term.id):
            return default
        expression = ctx.resolve(term.id)
        if expression is None:
            raise ValueError("Unresolved Format Into String input: " + term.id)
        return expression

    arguments = []
    for slot, term in sorted(terminals.items()):
        if slot >= 5:
            if term.direction != "input":
                raise ValueError("Unqualified Format Into String argument: " + term.id)
            arguments.append(operand(term, default_expression(term.lv_type) if not ctx.is_wired(term.id) else None))
    if len(arguments) == 1 and 5 in terminals and not any(ctx.is_wired(terminals[i].id) for i in (3, 4)):
        fmt = ast.parse(operand(terminals[0], "None"), mode="eval").body
        typ = terminals[5].lv_type
        if (typ and typ.underlying_type in {"NumInt8", "NumUInt8", "NumInt16", "NumUInt16",
                                             "NumInt32", "NumUInt32"}
                and isinstance(fmt, ast.Constant) and isinstance(fmt.value, str)):
            prefix, specifier, suffix = fmt.value.partition("%d")
            if specifier and "%" not in prefix + suffix and '\\' not in prefix + suffix:
                value = "{} + {!r} + str({}) + {!r}".format(
                    operand(terminals[1], "''"), prefix, arguments[0], suffix)
                return _fragment(node, ctx, [(terminals[2], value)])

    call = "_front.format_into_string({}, {}, [{}], {})".format(
        operand(terminals[0], "None"), operand(terminals[1], "''"),
        ", ".join(arguments), operand(terminals[3], "None"))
    from .._vendor.lvkit.codegen.fragment import CodeFragment

    result = ctx.make_output_var("formatted", node.id, terminal_id=terminals[2].id)
    return CodeFragment(ast.parse(result + " = " + call).body,
                        {terminals[2].id: result + "[0]", terminals[4].id: result + "[1]"},
                        imports={RUNTIME})


@contextmanager
def graph_rules(saved, main_xml=None, class_values=None, diagram=None, indicator_reads=None):
    from .._vendor.lvkit.codegen import nodes
    from .._vendor.lvkit.codegen.nodes import primitive, loop, case, in_place, property_node, queue_ops
    from .._vendor.lvkit.codegen.context import CodeGenContext
    from .._vendor.lvkit.codegen.nodes.ops import index_array
    from .._vendor.lvkit.codegen.ast_utils import to_var_name
    from .analysis_codegen import SavedLibraryCalls
    from .error_codegen import help_fragment, string_property_fragment
    from .queue_codegen import generate_queue
    original = primitive.generate
    previous = {k:nodes._PRIM_CODEGEN.get(k) for k in ("nMux", "mux", "demux", "aBuild", "aIndx", "aInsert", "aReplace", "aInit", "cpdArith", "printf", "scanf")}
    old_default = index_array.default_value_expr
    old_loop = loop.generate
    old_error_case = case._generate_error_case
    old_queue = queue_ops.generate
    old_property = property_node.generate
    old_take_elements = in_place._take_elements_out
    old_take_element = in_place._take_element_out
    old_bind_data_outputs = in_place._bind_data_outputs
    old_write_elements = in_place._write_elements_back
    layouts = SavedAggregateLayouts(main_xml)
    library_calls = SavedLibraryCalls(diagram)
    array_lane_nodes = None

    def dvr_error_term(tile):
        if tile.kind == in_place._DVR:
            return next((t for t in tile.op.terminals if t.index == 2 and t.direction == "output"
                         and t.lv_type and t.lv_type.kind == "cluster"
                         and [(f.name.lower(), f.type.underlying_type) for f in (t.lv_type.fields or [])]
                         == [("status", "Boolean"), ("code", "NumInt32"), ("source", "String")]), None)
        return None

    def take_elements(tiles, data, ctx):
        elements = old_take_elements(tiles, data, ctx)
        for tile in tiles:
            terminal = dvr_error_term(tile)
            if terminal is None or not ctx.is_wired(terminal.id):
                continue
            element = in_place._element_of(tile, elements)
            if element is None:
                raise ValueError("Unresolved data value reference: " + tile.op.id)
            vi_name = tile.op.id.rsplit("::", 1)[0].replace("\\", "/").rsplit("/", 1)[-1]
            ctx.bind(terminal.id, "_front.dvr_error({}, {!r})".format(element.whole, vi_name))
            ctx.imports.add(RUNTIME)
        return elements

    def take_element(tile, data, ctx):
        terminal = in_place._role_terminal(tile.op, "agg", "input") if tile.kind == in_place._CLUSTER else None
        layout = waveform_layout(terminal.lv_type) if terminal is not None else None
        if layout is None:
            return old_take_element(tile, data, ctx)
        value = ctx.resolve(terminal.id) or data
        if value is None:
            raise ValueError("Unresolved saved in-place waveform input: " + terminal.id)
        for output in in_place._field_terminals(tile.op, "output"):
            index, name = _waveform_field(terminal.lv_type, layout, output)
            ctx.bind(output.id, "_front.field({}, {}, {!r})".format(value, index, name))
        ctx.imports.add(RUNTIME)
        return in_place._Element(value)

    def write_waveform(tile, element, aggregate, layout, ctx):
        updates = []
        for terminal in in_place._field_terminals(tile.op, "input"):
            value = ctx.resolve(terminal.id)
            if value is None:
                if ctx.is_wired(terminal.id):
                    raise ValueError("Unresolved saved in-place waveform output: " + terminal.id)
                continue
            path = [_waveform_field(aggregate.lv_type, layout, terminal)]
            updates.append("({!r}, {})".format(path, value))
        output = ctx.make_output_var("updated_waveform", tile.op.id)
        ctx.bind(aggregate.id, output)
        return ast.parse("{} = _front.replace_fields({}, [{}])".format(
            output, element.whole, ", ".join(updates))).body

    def write_elements(tiles, elements, ctx):
        statements = []
        for tile in tiles:
            aggregate = in_place._role_terminal(tile.op, "agg", "output") if tile.kind == in_place._CLUSTER else None
            layout = waveform_layout(aggregate.lv_type) if aggregate is not None else None
            element = in_place._element_of(tile, elements)
            if layout is not None and tile.side == in_place.InPlaceBorderSide.WRITE and element is not None:
                writes = write_waveform(tile, element, aggregate, layout, ctx)
            else:
                writes = old_write_elements([tile], elements, ctx)
            if writes and dvr_error_term(tile) is not None:
                test = ast.parse("_front.dvr_valid({})".format(element.whole), mode="eval").body
                writes = [ast.If(test=test, body=writes, orelse=[])]
                ctx.imports.add(RUNTIME)
            statements.extend(writes)
        return statements

    def bind_data_outputs(node, tiles, data, tunnels, bindings, ctx):
        old_bind_data_outputs(node, tiles, data, tunnels, bindings, ctx)
        waveform_outputs = [terminal for tile in tiles for terminal in in_place._carried_outputs(tile)
                            if waveform_layout(terminal.lv_type) is not None]
        if not waveform_outputs:
            return
        for port in node.terminals:
            if (port.direction == "output" and port.id not in tunnels and port.dco_uid is None
                    and waveform_layout(port.lv_type) is not None):
                if len(waveform_outputs) != 1:
                    raise ValueError("Ambiguous saved in-place waveform output: " + port.id)
                value = ctx.resolve(waveform_outputs[0].id)
                if value is None:
                    raise ValueError("Unresolved saved in-place waveform output: " + port.id)
                bindings[port.id] = value

    old_predeclare = case._pre_declare_outputs

    def predeclare_outputs(node, bindings, ctx):
        statements = old_predeclare(node, bindings, ctx)
        defaults = {bindings[t.id]: t.lv_type for t in node.terminals if t.id in bindings and t.lv_type
                    and (t.lv_type.underlying_type in _COMPLEX_ENCODINGS
                         or (t.lv_type.kind == "cluster" and t.lv_type.fields))}
        for statement in statements:
            name = statement.targets[0].id
            if name in defaults and isinstance(statement.value, ast.Constant) and statement.value.value is None:
                value = default_expression(defaults[name], positional_clusters=True)
                statement.value = ast.parse(value, mode="eval").body
                ctx.add_import(RUNTIME)
        return statements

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
            if indicator_reads:
                # SI Create System Model's error frame uses the output tunnel's
                # type default, distinct from the indicator's saved template.
                cluster_defaults = {fragment.bindings[t.id]: t.lv_type for t in node.terminals
                                    if t.id in fragment.bindings and t.direction == "output"
                                    and t.lv_type and t.lv_type.kind == "cluster"}
                for item in fragment.statements:
                    if (isinstance(item, ast.Assign) and len(item.targets) == 1
                            and isinstance(item.targets[0], ast.Name) and item.targets[0].id in cluster_defaults
                            and isinstance(item.value, ast.Constant) and item.value.value is None):
                        item.value = ast.parse(default_expression(cluster_defaults[item.targets[0].id],
                                                                  positional_clusters=True), mode="eval").body
            fragment.imports.add(RUNTIME)
            return fragment
        finally:
            for f, value, is_default in old_values:
                f.boolean_value = value
                f.is_default = is_default
    old_constant = CodeGenContext.constant_expression

    def constant(ctx, item):
        if (class_values is not None and item.lv_type and item.lv_type.underlying_type == "VIRefnum"
                and item.value):
            caller, tokens = class_values.static_vi_reference(item.value)
            ctx.imports.add(RUNTIME)
            return "_front.open_saved_vi_reference({!r}, {!r})".format(caller, tokens)
        if class_values is not None and item.lv_type and item.lv_type.classname:
            expression = class_values.default_constant(
                item.lv_type, item.raw_value, layouts.class_fields(item.lv_type.classname))
            if expression is not None:
                ctx.imports.add(RUNTIME)
                return expression
        if item.lv_type and item.lv_type.kind in ("enum", "ring"):
            return repr(int(item.value))
        if item.lv_type and item.lv_type.underlying_type in _COMPLEX_ENCODINGS:
            # The saved constant model stores a formatted complex scalar as text.
            return "complex({!r})".format(str(complex(item.value)))
        if item.lv_type and item.lv_type.kind == "cluster":
            ctx.imports.add(RUNTIME)
            return cluster_constant(item.lv_type, item.value)
        if (item.lv_type and item.lv_type.kind == "array" and item.lv_type.element_type
                and item.lv_type.element_type.kind == "cluster"):
            value = saved_literal(item.value) if isinstance(item.value, str) else item.value
            ctx.imports.add(RUNTIME)
            return cluster_constant(item.lv_type, value)
        if item.lv_type and item.lv_type.measure_flavor and waveform_layout(item.lv_type) is not None:
            ctx.imports.add(RUNTIME)
            return cluster_constant(item.lv_type, item.value)
        return old_constant(ctx, item)

    def generate_loop(node, ctx):
        def indexed_default(typ):
            expression = default_expression(typ, positional_clusters=True)
            if "_front." in expression:
                ctx.add_import(RUNTIME)
            return ast.parse(expression, mode="eval").body

        fragment = old_loop(node, ctx, indexed_default=indexed_default)
        tunnels = ctx.tunnels(node)
        outputs = {t.id: t for t in node.terminals if t.direction == "output"}
        inputs = {t.id: t for t in node.terminals if t.direction == "input"}
        for tunnel in tunnels:
            if tunnel.tunnel_type != "lSR":
                continue
            target = inputs.get(tunnel.outer_terminal_uid)
            if (target is None or not target.lv_type or target.lv_type.kind != "array"
                    or not tunnel.inner_terminal_uid or getattr(ctx, "graph", None) is None):
                continue
            sources = ctx.graph.incoming_edges(target.id)
            if len(sources) != 1 or ctx.resolve(target.id) != "[]":
                continue
            source = ctx.graph.get_terminal(sources[0].terminal_id)
            layout = call_wire_coercion(source.lv_type if source else None, target.lv_type)
            if not layout:
                continue
            name = ctx.resolve(tunnel.inner_terminal_uid)
            for stmt in fragment.statements:
                if isinstance(stmt, (ast.For, ast.While)):
                    break
                if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
                        and stmt.targets[0].id == name and isinstance(stmt.value, ast.List) and not stmt.value.elts):
                    stmt.value = ast.parse("_front.coerce_shape([], {!r})".format(layout), mode="eval").body
                    fragment.imports.add(RUNTIME)
                    break
        concatenating = {fragment.bindings.get(t.outer_terminal_uid) for t in tunnels if t.mode == "CONCATENATING"}
        collected = set()
        for statement in fragment.statements:
            for item in ast.walk(statement):
                if (isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute)
                        and item.func.attr == "append" and isinstance(item.func.value, ast.Name)):
                    name = item.func.value.id
                    collected.add(name)
                    if name in concatenating:
                        item.func.attr = "extend"
        for tunnel in tunnels:
            output = outputs.get(tunnel.outer_terminal_uid)
            name = fragment.bindings.get(tunnel.outer_terminal_uid)
            if not output or name not in collected or tunnel.tunnel_type != "lpTun" or tunnel.mode == "LAST_VALUE":
                continue
            typ = output.lv_type
            if typ and typ.kind == "array" and (typ.dimensions or 1) > 1:
                # An indexed array output is rectangular, including the rows produced by empty cases.
                padding = default_expression(typ.element_type)
                fragment.statements.append(ast.parse("{} = _front.concatenate([{}], {}, {})".format(
                    name, name, typ.dimensions, padding)).body[0])
                fragment.imports.add(RUNTIME)
        return fragment

    def array_build(node, ctx):
        output = next(t for t in node.terminals if t.direction == "output")
        rank = output.lv_type.dimensions if output.lv_type else None
        if not rank:
            raise ValueError("Build Array lacks output rank")
        parts = []
        for term in sorted((t for t in node.terminals if t.direction == "input"), key=lambda t:t.index):
            value = ctx.resolve(term.id)
            value = value if value is not None else default_expression(term.lv_type)
            input_rank = term.lv_type.dimensions if term.lv_type and term.lv_type.kind == "array" else 0
            if input_rank not in (rank, rank - 1):
                raise ValueError("Build Array input rank does not match its saved output")
            parts.append(value if input_rank == rank else "[" + value + "]")
        arguments = "[{}]".format(", ".join(parts))
        if rank > 1:
            arguments += ", {}, {}".format(rank, default_expression(output.lv_type.element_type))
        return _fragment(node, ctx, [(output, "_front.concatenate({})".format(arguments))], [RUNTIME])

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
        array_value = ctx.resolve(array.id)
        if array_value is None and ctx.is_wired(array.id):
            raise ValueError("Unresolved wired 2D Index Array input")
        array_value = array_value if array_value is not None else "[]"
        values, previous_row = [], None
        for placed, output in roles[1]:
            indices = {p.dimension: t for p, t in roles[2] if p.set_number == placed.set_number}
            if set(indices) != {0, 1} or output.lv_type is None:
                raise ValueError("2D Index Array lacks saved index roles or output type")
            expressions = [ctx.resolve(indices[i].id) for i in (0, 1)]
            if any(expr is None and ctx.is_wired(indices[i].id) for i, expr in enumerate(expressions)):
                raise ValueError("Unresolved wired 2D Index Array index")
            row, column = expressions
            if row is not None and column is not None and output.lv_type.kind != "array":
                call = "_front.index_cell({}, {}, {}, {})".format(
                    array_value, row, column, default_expression(output.lv_type))
            elif row is None and column is not None and output.lv_type.dimensions == 1:
                call = "_front.index_column({}, {})".format(array_value, column)
            elif column is None and output.lv_type.dimensions == 1:
                row = row if row is not None else "0" if previous_row is None else "({}) + 1".format(previous_row)
                call = "_front.index_row({}, {})".format(array_value, row)
            else:
                raise ValueError("2D Index Array index roles do not match the saved output")
            previous_row = row
            values.append((output, call))
        return _fragment(node, ctx, values, [RUNTIME])

    def array_insert(node, ctx):
        from .._vendor.lvkit.codegen.nodes.terminal_roles import laid_out_roles
        roles = laid_out_roles(node, "aInsert")
        array = roles[0][0][1]
        indices = {placed.dimension: term for placed, term in roles[2]}
        if array.lv_type.dimensions != 2 or not ctx.is_wired(indices[1].id):
            return previous["aInsert"](node, ctx)
        if ctx.is_wired(indices[0].id):
            raise ValueError("Insert Into Array allows only one wired index")
        column = indices[1]
        output = roles[1][0][1]
        shape = _numeric_shape(array)
        if (shape[1] not in _REAL_ENCODINGS | _INTEGER_ENCODINGS or _numeric_shape(output) != shape
                or _numeric_shape(column) != (0, "NumInt32")):
            raise ValueError("Unqualified saved column insertion types")
        parts = []
        for _, term in roles[3]:
            rank, encoding = _numeric_shape(term)
            if rank not in (1, 2) or encoding != shape[1]:
                raise ValueError("Column insertion requires a matching saved vector or matrix")
            value = _arithmetic_operand(term, ctx)
            parts.append("({}, {})".format(value, rank))
        zero = "0.0" if shape[1] in _REAL_ENCODINGS else "0"
        call = "_front.insert_columns({}, {}, [{}], {})".format(
            _arithmetic_operand(array, ctx), _arithmetic_operand(column, ctx), ", ".join(parts), zero)
        return _fragment(node, ctx, [(output, call)], [RUNTIME])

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

    def compound_arithmetic(node, ctx):
        operation = node.operation or "add"
        output = next((t for t in node.terminals if t.direction == "output"), None)
        inputs = sorted((t for t in node.terminals if t.direction == "input"), key=lambda t: t.index)
        if output is None or operation != "add" or _array_arithmetic_encoding(output, inputs) != "NumFloat64":
            return previous["cpdArith"](node, ctx)
        values = [_arithmetic_operand(t, ctx) for t in inputs]
        values = ["_lv.neg({})".format(value) if t.inverted else value for t, value in zip(inputs, values)]
        expression = values[0]
        for value in values[1:]:
            expression = "_lv.add({}, {})".format(expression, value)
        if output.inverted:
            expression = "_lv.neg({})".format(expression)
        return _fragment(node, ctx, [(output, expression)], [ARRAY_RUNTIME])

    def generate(node, ctx):
        nonlocal array_lane_nodes
        if node.node_type in ("decimate", "interLeave"):
            split = node.node_type == "decimate"
            operation = "Decimate 1D Array" if split else "Interleave 1D Arrays"
            if array_lane_nodes is None:
                if diagram is None:
                    raise ValueError("Missing saved {} layout: {}".format(operation, node.id))
                array_lane_nodes = {e.get("uid"): e for e in ET.parse(diagram).iter()
                                    if e.get("class") in ("decimate", "interLeave") and e.find("termList") is not None}
            saved_node = array_lane_nodes.get(node.id.rsplit("::", 1)[-1])
            if saved_node is None:
                raise ValueError("Missing saved {} layout: {}".format(operation, node.id))
            by_uid = {t.id.rsplit("::", 1)[-1]: t for t in node.terminals}
            by_dco = {t.find("dco").get("uid"): by_uid.get(t.get("uid"))
                      for t in saved_node.findall("termList/*") if t.find("dco") is not None}
            aggregate_dco = saved_node.find("dcoAgg")
            aggregate = by_dco.get(aggregate_dco.get("uid")) if aggregate_dco is not None else None
            lanes = [by_dco.get(ref.get("uid")) for ref in saved_node.findall("dcoList/*")]
            lane_direction = "output" if split else "input"
            if (aggregate is None or aggregate.direction != ("input" if split else "output") or not aggregate.lv_type
                    or aggregate.lv_type.kind != "array" or aggregate.lv_type.dimensions != 1
                    or aggregate.lv_type.element_type is None or not lanes
                    or any(t is None or t.direction != lane_direction or not t.lv_type
                           or t.lv_type.kind != "array" or t.lv_type.dimensions != 1
                           or t.lv_type.element_type != aggregate.lv_type.element_type for t in lanes)
                    or len({t.id for t in lanes}) != len(lanes) or len(lanes) + 1 != len(node.terminals)):
                raise ValueError("Unresolved {} terminals: {}".format(operation, node.id))
            if not split:
                inputs = ", ".join(_arithmetic_operand(t, ctx) for t in lanes)
                return _fragment(node, ctx, [(aggregate, "_front.interleave_arrays([{}])".format(inputs))], [RUNTIME])
            value = _arithmetic_operand(aggregate, ctx)
            return _fragment(node, ctx, [(t, "_front.decimate_lane({}, {}, {})".format(value, i, len(lanes)))
                                         for i, t in enumerate(lanes) if ctx.is_wired(t.id)], [RUNTIME])
        if node.node_type == "extFunc":
            return library_calls.generate(node, ctx)
        if node.node_type == "subset":
            from .._vendor.lvkit.codegen.nodes.terminal_roles import laid_out_roles
            roles = laid_out_roles(node, "subset")
            array, output = roles[0][0][1], roles[1][0][1]
            rank = array.lv_type.dimensions
            if not rank or not output.lv_type or output.lv_type.dimensions != rank:
                raise ValueError("Array Subset requires matching saved array ranks")
            starts, lengths = [], []
            for slot, values, default in ((2, starts, "0"), (3, lengths, "None")):
                for _, term in roles[slot]:
                    values.append(_arithmetic_operand(term, ctx) if ctx.is_wired(term.id) else default)
            value = _arithmetic_operand(array, ctx)
            if rank == 1:
                call = "_lv.array_subset({}, {}, {})".format(value, starts[0], lengths[0])
            else:
                spans = ", ".join("({}, {})".format(i, n) for i, n in zip(starts, lengths))
                call = "_lv.array_subset_nd({}, [{}])".format(value, spans)
            return _fragment(node, ctx, [(output, call)], [ARRAY_RUNTIME])
        if node.prim_id == 1503:
            return _string_subset(node, ctx)
        if node.prim_id == 1355:
            return help_fragment(node, ctx)
        by_index = {t.index:t for t in node.terminals}
        outputs = [t for t in node.terminals if t.direction == "output"]
        def resolved(index, default="0"):
            term = by_index.get(index)
            return (ctx.resolve(term.id) if term else None) or default
        if node.prim_id == 1102 and any(t.lv_type and t.lv_type.kind == "array" for t in outputs):
            if set(by_index) != {0, 1, 2} or len(outputs) != 1 or outputs[0].index != 0:
                raise ValueError("Unresolved Equal? array terminal layout: " + node.id)
            left, right = by_index[2], by_index[1]
            rank, result_type = _numeric_shape(outputs[0])
            left_rank, left_type = _numeric_shape(left)
            right_rank, right_type = _numeric_shape(right)
            if (result_type != "Boolean" or not rank or max(left_rank, right_rank) != rank
                    or left_rank not in (0, rank) or right_rank not in (0, rank) or left_type != right_type
                    or left_type not in _INTEGER_ENCODINGS | _REAL_ENCODINGS | {"Boolean", "String"}):
                raise ValueError("Unsupported Equal? element types or dimensions: " + node.id)
            call = "_lv.eq({}, {})".format(_arithmetic_operand(left, ctx), _arithmetic_operand(right, ctx))
            return _fragment(node, ctx, [(outputs[0], call)], [ARRAY_RUNTIME])
        if node.prim_id == 1902:
            output, source = by_index.get(0), by_index.get(1)
            if (set(by_index) != {0, 1} or outputs != [output] or source.direction != "input"
                    or not all(term.lv_type and term.lv_type.kind == "array"
                               and term.lv_type.dimensions == 2 for term in (source, output))):
                raise ValueError("Transpose 2D Array requires saved matrix terminals")
            call = "_front.transpose_matrix({})".format(_arithmetic_operand(source, ctx))
            return _fragment(node, ctx, [(output, call)], [RUNTIME])
        if node.node_type == "prim" and node.prim_id == 3914 and diagram is not None:
            # A default-mode saved primitive has no extra configuration record.
            # Qualify its literal first-match operation before binding every output.
            uid = node.id.rsplit("::", 1)[-1]
            raw = next((e for e in ET.parse(diagram).iter() if e.get("uid") == uid
                        and e.findtext("primResID") == "3914"), None)
            options = (1, 2, 3, 9)
            if (raw is not None and all(e.tag in ("bounds", "shortCount", "clumpNum", "primResID",
                                                  "primIndex", "termList") for e in raw)
                    and all(k in by_index and not ctx.is_wired(by_index[k].id) for k in options)):
                from .._vendor.lvkit.codegen.fragment import CodeFragment
                result = ctx.make_output_var("replacement", node.id)
                inputs = [resolved(k, default) for k, default in ((0, "''"), (5, "''"), (7, "''"), (11, "None"))]
                statement = "{} = _front.replace_first_literal({})".format(result, ", ".join(inputs))
                bindings = {by_index[k].id: "{}[{}]".format(result, i) for i, k in enumerate((4, 8, 10, 15))}
                return CodeFragment(statements=ast.parse(statement).body, bindings=bindings, imports={RUNTIME})
        if node.node_type == "prim" and node.prim_id == 1999:
            output = by_index.get(0)
            if not output or output.direction != "output":
                raise ValueError("Call Chain requires its saved output terminal")
            return _fragment(node, ctx, [(output, "_front.call_chain()")], [RUNTIME])
        if node.node_type == "prim" and node.prim_id in _REAL_TRANSCENDENTALS:
            operation = _REAL_TRANSCENDENTALS[node.prim_id]
            source, output = by_index.get(1), by_index.get(0)
            if (source is None or output is None or len(node.terminals) != 2
                    or source.direction != "input" or output.direction != "output"):
                raise ValueError("{} requires matching saved real terminals (input 1, output 0): {}".format(
                    operation, node.id))
            if _numeric_shape(source) != _numeric_shape(output) or _numeric_shape(output)[1] not in _REAL_ENCODINGS:
                if operation == "exp":
                    schema = _exponential_schema(output.lv_type)
                    if schema is not None and schema == _exponential_schema(source.lv_type):
                        call = "_front.numeric_exp({}, {!r})".format(_arithmetic_operand(source, ctx), schema)
                        return _fragment(node, ctx, [(output, call)], [RUNTIME])
                from .._vendor.lvkit.codegen.errors import CodeGenError
                from .._vendor.lvkit.codegen.nodes.base import node_execution_intent

                formula = {"log": "ln(x)", "exp": "exp(x)", "pow10": "10^x",
                           "log1p": "ln(1+x)", "expm1": "exp(x)-1"}[operation]
                error = CodeGenError("Unqualified {} representation for input slot 1 and output slot 0".format(
                    operation), node)
                intent = node_execution_intent(node, ctx, "numeric_primitive")
                intent.update({"operation": operation, "formula": formula, "input": source.id, "output": output.id})
                error.execution_intent = intent
                raise error
            call = "_front.numeric_unary({!r}, {}, {!r})".format(
                operation, _arithmetic_operand(source, ctx), _numeric_shape(output)[1])
            return _fragment(node, ctx, [(output, call)], [RUNTIME])
        if node.prim_id == 2401:
            values = (1, 3, 12, 14)
            if (set(by_index) != {*values, 13} or {terminal.index for terminal in outputs} != {1, 3}
                    or not by_index[13].lv_type or by_index[13].lv_type.underlying_type != "Boolean"
                    or any(_numeric_shape(by_index[i]) != (1, "NumFloat64") for i in values)):
                raise ValueError("Unsupported saved Swap Values layout: " + node.id)
            left, right = (ctx.resolve(by_index[i].id) for i in (12, 14))
            condition = ctx.resolve(by_index[13].id) if ctx.is_wired(by_index[13].id) else "True"
            if left is None or right is None or condition is None:
                raise ValueError("Unresolved saved Swap Values input: " + node.id)
            return _fragment(node, ctx, [(by_index[1], "({} if {} else {})".format(right, condition, left)),
                                         (by_index[3], "({} if {} else {})".format(left, condition, right))])
        if node.prim_id == 1220:
            if (set(by_index) != {0, 1, 2} or by_index[0].direction != "input"
                    or {terminal.index for terminal in outputs} != {1, 2}
                    or any(not term.lv_type or term.lv_type.underlying_type != "NumFloat64"
                           for term in by_index.values())):
                raise ValueError("Unsupported saved Sine & Cosine layout: " + node.id)
            value = ctx.resolve(by_index[0].id)
            if value is None:
                raise ValueError("Unresolved Sine & Cosine input: " + node.id)
            from .._vendor.lvkit.codegen.fragment import CodeFragment

            result = ctx.make_output_var("sine_cosine_result", node.id)
            return CodeFragment(ast.parse(result + " = _front.sine_cosine(" + value + ")").body,
                                {term.id: "{}[{}]".format(result, term.index - 1) for term in outputs},
                                imports={RUNTIME})
        if node.prim_id in (1227, 5560):
            source = by_index.get(1)
            output = by_index.get(0)
            timestamp = node.prim_id == 5560
            if (set(by_index) != {0, 1} or outputs != [output] or not source.lv_type or not output.lv_type
                    or source.direction != "input" or source.lv_type.underlying_type != "NumFloat64"
                    or (output.lv_type.measure_flavor != "TimeStamp" if timestamp
                        else output.lv_type.underlying_type != "NumFloat64")):
                raise ValueError("Unsupported saved Sinc or To Time Stamp layout: " + node.id)
            value = ctx.resolve(source.id)
            if value is None:
                raise ValueError("Unresolved Sinc or To Time Stamp input: " + source.id)
            operation = "to_timestamp" if timestamp else "sinc"
            return _fragment(node, ctx, [(output, "_front.{}({})".format(operation, value))], [RUNTIME])
        if node.prim_id in (1340, 1341):
            two_buttons = node.prim_id == 1341
            message_slot = 3 if two_buttons else 2
            if (set(by_index) != set(range(message_slot + 1)) or len(outputs) != 1
                    or outputs[0].index != 0):
                raise ValueError("Unqualified saved dialog terminal layout: " + node.id)

            def dialog_input(slot, default):
                term = by_index[slot]
                if not ctx.is_wired(term.id):
                    return repr(default)
                value = ctx.resolve(term.id)
                if value is None:
                    raise ValueError("Unresolved wired dialog input: " + term.id)
                return value

            buttons = ([dialog_input(2, "OK"), dialog_input(1, "Cancel")] if two_buttons
                       else [dialog_input(1, "OK")])
            expression = "_dialog.choose_dialog_button({}, ({},))".format(
                dialog_input(message_slot, ""), ", ".join(buttons))
            return _fragment(node, ctx, [(outputs[0], expression)], ["from . import dialog_runtime as _dialog"])
        if node.prim_id == 2452 and set(by_index) == {2, 3, 10, 11}:
            # Insert Into Set. Specialize only the saved String element encoding.
            roles = [(by_index[i].direction, getattr(by_index[i].lv_type, "underlying_type", None))
                     for i in (2, 3, 10, 11)]
            if (roles == [("output", "Boolean"), ("output", "Set"), ("input", "String"), ("input", "Set")]
                    and all(getattr(by_index[i].lv_type.element_type, "underlying_type", None) == "String"
                            for i in (3, 11))):
                from .._vendor.lvkit.codegen.fragment import CodeFragment
                element, source = (ctx.resolve(by_index[i].id) for i in (10, 11))
                if element is None or source is None:
                    raise ValueError("Unresolved wired String set insertion: " + node.id)
                result = ctx.make_output_var("set_insert_result", node.id)
                stmt = "{} = _front.insert_string_set({}, {})".format(result, source, element)
                return CodeFragment(ast.parse(stmt).body, {by_index[2].id: result + "[0]", by_index[3].id: result + "[1]"},
                                    imports={RUNTIME})
        if node.prim_id == 2081:
            return _format_into_string(node, ctx)
        if node.prim_id == 1350:
            from .._vendor.lvkit.codegen.fragment import CodeFragment

            terminal = by_index.get(0)
            if terminal is None or terminal.direction != "input" or outputs or not terminal.lv_type:
                raise ValueError("Unqualified Stop terminal layout: " + node.id)
            value = ctx.resolve(terminal.id) if ctx.is_wired(terminal.id) else "True"
            if value is None:
                raise ValueError("Unresolved wired Stop input: " + terminal.id)
            if terminal.lv_type.kind == "cluster":
                names = tuple(field.name.strip().casefold() for field in terminal.lv_type.fields or [])
                if names != ("status", "code", "source"):
                    raise ValueError("Stop requires a Boolean or saved error cluster")
                value = "_front.field({}, 0, 'status')".format(value)
            elif terminal.lv_type.underlying_type != "Boolean":
                raise ValueError("Stop requires a Boolean or saved error cluster")
            return CodeFragment(ast.parse("_front.stop_vi({})".format(value)).body, imports={RUNTIME})
        if node.prim_id in (1044, 1045, 1046, 1047, 1048):
            return _complex_primitive(node, ctx, by_index)
        if node.prim_id in _BOOLEAN_OPERATIONS and (
                any(t.lv_type and t.lv_type.kind in ("array", "cluster") for t in node.terminals)
                or (node.prim_id in (1071, 1072, 1073) and set(by_index) == {0, 1, 2}
                    and len(outputs) == 1 and outputs[0].index == 0
                    and all(t.lv_type and t.lv_type.underlying_type == "Boolean" for t in node.terminals))):
            operation = _BOOLEAN_OPERATIONS[node.prim_id]
            inputs = [by_index[i] for i in ((1,) if operation == "not" else (1, 2))]
            values = [ctx.resolve(t.id) for t in inputs]
            if any(value is None for value in values):
                raise ValueError("Aggregate Boolean operand is unresolved")
            schema = _logic_schema(by_index[0].lv_type)
            call = "_front.aggregate_logic({!r}, [{}], {!r})".format(operation, ", ".join(values), schema)
            return _fragment(node, ctx, [(by_index[0], call)], [RUNTIME])
        if node.prim_id == 1540:
            array_type = by_index[2].lv_type
            rank = array_type.dimensions if array_type is not None and array_type.kind == "array" else None
            if rank not in (1, 2):
                raise ValueError("Array To Spreadsheet String requires a saved 1D or 2D array")
            fmt = ctx.resolve(by_index[3].id)
            if fmt is None:
                raise ValueError("Array To Spreadsheet String format is unresolved")
            call = "_front.array_to_spreadsheet_string({}, {}, {}, {})".format(
                resolved(2, "[]"), fmt, resolved(1, "'\\t'"), rank)
            return _fragment(node, ctx, [(by_index[0], call)], [RUNTIME])
        if node.prim_id == 1053 and set(by_index) == {0, 1, 2}:
            output, divisor, dividend = (by_index[i] for i in (0, 1, 2))
            if (_numeric_shape(output) == _numeric_shape(dividend) == (0, "NumComplex128")
                    and _numeric_shape(divisor)[0] == 0 and _numeric_shape(divisor)[1] in _REAL_ENCODINGS | _INTEGER_ENCODINGS
                    and output.direction == "output" and divisor.direction == dividend.direction == "input"):
                call = "_front.complex_real_divide({}, {})".format(
                    _arithmetic_operand(dividend, ctx), _arithmetic_operand(divisor, ctx))
                return _fragment(node, ctx, [(output, call)], [RUNTIME])
        if node.prim_id == 1056:
            left, right = by_index[3], by_index[2]
            if (all(_array_arithmetic_encoding(by_index[i], [left, right]) == "NumInt32" for i in (0, 1))
                    and _numeric_shape(by_index[0]) == _numeric_shape(by_index[1])):
                x, y = _arithmetic_operand(left, ctx), _arithmetic_operand(right, ctx)
                return _fragment(node, ctx, [(by_index[i], "_lv.{}({}, {})".format(name, x, y))
                                             for i, name in enumerate(("quotient_i32", "remainder_i32"))],
                                 [ARRAY_RUNTIME])
        if node.prim_id == 1152 and len(node.terminals) == 2:
            source, output = by_index[1], by_index[0]
            rank, encoding = _numeric_shape(source)
            if (rank and encoding in _REAL_ENCODINGS | _COMPLEX_ENCODINGS | _INTEGER_ENCODINGS
                    and _numeric_shape(output) == (rank, "NumComplex128")
                    and source.direction == "input" and output.direction == "output"):
                call = "_front.complex_numeric('rectangular', [{}], ({},), 'NumComplex128', 0)".format(
                    _arithmetic_operand(source, ctx), rank)
                return _fragment(node, ctx, [(output, call)], [RUNTIME])
        if node.prim_id == 1069 and len(node.terminals) == 2:
            source, output = by_index[1], by_index[0]
            rank, encoding = _numeric_shape(output)
            if (rank and encoding in _REAL_ENCODINGS and _numeric_shape(source) == (rank, encoding)
                    and source.direction == "input" and output.direction == "output"):
                call = "_front.numeric_unary('negate', {}, {!r})".format(_arithmetic_operand(source, ctx), encoding)
                return _fragment(node, ctx, [(output, call)], [RUNTIME])
        if node.prim_id in (1054, 1147, 1225):
            rank, source_encoding = _numeric_shape(by_index[1])
            out_rank, encoding = _numeric_shape(by_index[0])
            if rank == out_rank and source_encoding in _REAL_ENCODINGS | _INTEGER_ENCODINGS:
                operation = {1054: "abs", 1147: "to_double", 1225: "log2"}[node.prim_id]
                if ((operation == "abs" and encoding == source_encoding)
                        or (operation != "abs" and encoding == "NumFloat64" and source_encoding != "NumUInt64")):
                    value = _arithmetic_operand(by_index[1], ctx)
                    call = "_front.numeric_unary({!r}, {}, {!r})".format(operation, value, encoding)
                    return _fragment(node, ctx, [(by_index[0], call)], [RUNTIME])
        if node.prim_id in (1057, 1058, 1076):
            rank, encoding = _numeric_shape(by_index[0])
            if rank and _numeric_shape(by_index[1]) == (rank, encoding):
                value = _arithmetic_operand(by_index[1], ctx)
                if node.prim_id == 1076 and encoding in _REAL_ENCODINGS:
                    call = "_front.numeric_unary('ceil', {}, {!r})".format(value, encoding)
                    return _fragment(node, ctx, [(by_index[0], call)], [RUNTIME])
                if node.prim_id in (1057, 1058) and encoding in _INTEGER_ENCODINGS:
                    signed = encoding.startswith("NumInt")
                    width = int(encoding[6 if signed else 7:])
                    op = "add" if node.prim_id == 1057 else "sub"
                    call = "_front.integer_coerce(_lv.{}({}, 1), {}, {})".format(op, value, width, signed)
                    return _fragment(node, ctx, [(by_index[0], call)], [ARRAY_RUNTIME, RUNTIME])
        if node.prim_id in _NUMERIC_UNARY:
            operation = _NUMERIC_UNARY[node.prim_id]
            source, output = by_index[1], by_index[0]
            input_rank, input_encoding = _numeric_shape(source)
            output_rank, encoding = _numeric_shape(output)
            supported = _REAL_ENCODINGS | _INTEGER_ENCODINGS
            if (input_rank != output_rank or input_encoding not in supported
                    or encoding not in (supported if operation == "square" else _REAL_ENCODINGS)):
                raise ValueError("{} lacks a qualified saved real or integer shape".format(operation))
            value = _arithmetic_operand(source, ctx)
            call = "_front.numeric_unary({!r}, {}, {!r})".format(operation, value, encoding)
            return _fragment(node, ctx, [(output, call)], [RUNTIME])
        if node.prim_id in _ARRAY_ARITHMETIC:
            output = by_index[0]
            inputs = [by_index[2], by_index[1]]
            encoding = _array_arithmetic_encoding(output, inputs)
            if encoding == "NumFloat64" or encoding in _INTEGER_ENCODINGS:
                left, right = [_arithmetic_operand(t, ctx) for t in inputs]
                call = "_lv.{}({}, {})".format(_ARRAY_ARITHMETIC[node.prim_id], left, right)
                if encoding == "NumFloat64":
                    return _fragment(node, ctx, [(output, call)], [ARRAY_RUNTIME])
                signed = encoding.startswith("NumInt")
                call = "_front.integer_coerce({}, {}, {})".format(call, int(encoding[6 if signed else 7:]), signed)
                return _fragment(node, ctx, [(output, call)], [ARRAY_RUNTIME, RUNTIME])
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
        if node.prim_id == 1168 and node.node_type == "prim":
            source, output = by_index.get(1), by_index.get(0)
            if (source is None or output is None or len(by_index) != 2 or source.direction != "input"
                    or output.direction != "output" or not source.lv_type or source.lv_type.kind != "array"
                    or source.lv_type.dimensions != 1 or not output.lv_type or output.lv_type.kind != "cluster"):
                raise ValueError("Array To Cluster lacks saved array and cluster terminals: " + node.id)
            fields = ctx.graph.get_type_fields(output.lv_type, caller_vi_key=ctx.vi_name) or []
            element = source.lv_type.element_type
            if (not fields or element is None or element.kind != "primitive"
                    or any(f.type.kind != element.kind or f.type.underlying_type != element.underlying_type
                           for f in fields)
                    or element.underlying_type not in (_INTEGER_ENCODINGS | _REAL_ENCODINGS | {"String", "Boolean"})):
                raise ValueError("Unqualified saved Array To Cluster fields: " + node.id)
            names = [to_var_name(f.name) for f in fields]
            call = "_front.array_cluster({}, {!r}, {})".format(_arithmetic_operand(source, ctx), names,
                                                               default_expression(element))
            return _fragment(node, ctx, [(output, call)], [RUNTIME])
        if node.prim_id == 1169:
            typ = by_index[1].lv_type
            fields = ctx.graph.get_type_fields(typ, caller_vi_key=ctx.vi_name) or []
            if not fields:
                raise ValueError("Cluster To Array lacks saved fields: " + node.id)
            names = [to_var_name(f.name) for f in fields]
            return _fragment(node, ctx, [(by_index[0], "_front.cluster_array({}, {!r})".format(resolved(1), names))], [RUNTIME])
        if node.prim_id == 24201:
            if _numeric_shape(by_index[0]) == (1, "String"):
                if any(t.index != 0 and ctx.is_wired(t.id) for t in node.terminals if t.direction == "input"):
                    raise ValueError("Wired Flatten To JSON options on string arrays are not qualified")
                if any(ctx.is_wired(t.id) and t.index != 8 for t in outputs):
                    raise ValueError("Wired Flatten To JSON error output is not qualified")
                return _fragment(node, ctx, [(by_index[8], "_front.flatten_string_array_json({})".format(resolved(0, "[]")))], [RUNTIME])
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
    property_node.generate = lambda node, ctx: string_property_fragment(node, ctx) or old_property(node, ctx)
    in_place._take_elements_out = take_elements
    in_place._take_element_out = take_element
    in_place._bind_data_outputs = bind_data_outputs
    in_place._write_elements_back = write_elements
    queue_ops.generate = lambda node, ctx: generate_queue(node, ctx, default_expression)
    loop.generate = generate_loop
    case._generate_error_case = error_case
    CodeGenContext.constant_expression = constant
    for key in ("nMux", "mux", "demux"):
        nodes._PRIM_CODEGEN[key] = lambda node, ctx: nmux(node, ctx, layouts, class_values, indicator_reads)
    nodes._PRIM_CODEGEN["aBuild"] = array_build
    nodes._PRIM_CODEGEN["aInit"] = array_init
    nodes._PRIM_CODEGEN["aIndx"] = array_index
    nodes._PRIM_CODEGEN["aInsert"] = array_insert
    nodes._PRIM_CODEGEN["aReplace"] = array_replace
    nodes._PRIM_CODEGEN["cpdArith"] = compound_arithmetic
    nodes._PRIM_CODEGEN["printf"] = _format_into_string
    nodes._PRIM_CODEGEN["scanf"] = _scan_from_string
    case._pre_declare_outputs = predeclare_outputs
    index_array.default_value_expr = lambda typ: ast.parse(default_expression(typ), mode="eval").body
    try:
        yield
    finally:
        primitive.generate = original
        property_node.generate = old_property
        in_place._take_elements_out = old_take_elements
        in_place._take_element_out = old_take_element
        in_place._bind_data_outputs = old_bind_data_outputs
        in_place._write_elements_back = old_write_elements
        queue_ops.generate = old_queue
        loop.generate = old_loop
        case._generate_error_case = old_error_case
        case._pre_declare_outputs = old_predeclare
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
