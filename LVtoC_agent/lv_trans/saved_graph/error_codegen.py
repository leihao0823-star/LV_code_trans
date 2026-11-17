"""Lower the qualified saved operations in the NI error handling chain."""

from .._vendor import ast_compat as ast


RUNTIME = "from . import error_runtime as _errors"
_PANEL_SOURCES = {
    "98a8b51f90c066a9ed33f60543bfd47df375db1db8b9cbbdc71adec98bfc94a7": "Details Display Dialog.vi",
    "af893a255fb2dedbe9bc72a6787d2ea52a52fa76b393c76191825d0600373b88": "Three Button Dialog CORE.vi",
}
_TEXT_WRITES = {
    ("Visible",): "Boolean",
    ("Text", "Selection"): "Cluster",
    ("Text", "Selection:Start"): "NumUInt32",
    ("Text", "Selection:End"): "NumUInt32",
    ("Text", "Font:Bold"): "Boolean",
}


def _slots(node):
    return {term.index: term for term in node.terminals}


def _operand(ctx, term, default):
    value = ctx.resolve(term.id)
    if value is None and ctx.is_wired(term.id):
        raise ValueError("Unresolved error handling operand: " + term.id)
    return value if value is not None else default


def help_fragment(node, ctx):
    from .._vendor.lvkit.codegen.fragment import CodeFragment

    slots = _slots(node)
    expected = ("Cluster", "Cluster", "Path", "String", "UnitUInt16")
    if (len(slots) != len(expected) or any(
            i not in slots or slots[i].lv_type is None
            or slots[i].lv_type.underlying_type != encoding
            or slots[i].direction != ("output" if i == 0 else "input")
            for i, encoding in enumerate(expected))):
        raise ValueError("Unqualified Control Online Help connector: " + node.id)
    args = [_operand(ctx, slots[i], default) for i, default in ((2, "None"), (3, "''"), (4, "0"), (1, "None"))]
    result = ctx.make_output_var("help_error", node.id, terminal_id=slots[0].id)
    code = "{} = _errors.show_help({})".format(result, ", ".join(args))
    return CodeFragment(ast.parse(code).body, {slots[0].id: result}, imports={RUNTIME})


def string_property_fragment(node, ctx):
    from .._vendor.lvkit.codegen.ast_utils import to_var_name
    from .._vendor.lvkit.codegen.fragment import CodeFragment

    slots = _slots(node)
    paths = [tuple(s.name for s in prop.segments) for prop in node.properties]
    if slots.keys() >= {0, 1, 2, 3} and not node.bound_control_uid and paths and all(path in _TEXT_WRITES for path in paths):
        fixed = [slots[i] for i in range(4)]
        values = [ctx.graph.get_terminal(uid) for uid in node.property_value_terminal_ids]
        if (len(values) == len(paths) and all(t and t.lv_type for t in fixed + values)
                and fixed[0].lv_type.ref_type == "LVObjCtl"
                and tuple(t.lv_type.underlying_type for t in fixed) == ("Refnum", "Refnum", "Cluster", "Cluster")
                and tuple(t.direction for t in fixed) == ("input", "output", "input", "output")
                and all(t.direction == "input" and t.lv_type.underlying_type == _TEXT_WRITES[path]
                        for t, path in zip(values, paths))):
            reference = _operand(ctx, fixed[0], "None")
            error = _operand(ctx, fixed[2], "None")
            changes = ["({!r}, {})".format(tuple(map(to_var_name, path)), _operand(ctx, t, "None"))
                       for t, path in zip(values, paths)]
            result = ctx.make_output_var("property_error", node.id, terminal_id=fixed[3].id)
            code = "{} = _errors.write_text_properties({}, {}, [{}])".format(
                result, reference, error, ", ".join(changes))
            return CodeFragment(ast.parse(code).body, {fixed[1].id: reference, fixed[3].id: result}, imports={RUNTIME})
    if (node.bound_control_uid or len(node.properties) != 1
            or tuple(s.name for s in node.properties[0].segments) != ("Value",)
            or set(slots) != {0, 1, 2, 3, 4}
            or node.property_value_terminal_ids != [slots[4].id]
            or tuple(t.lv_type.underlying_type if t.lv_type else None for t in (slots[i] for i in range(5)))
                != ("Refnum", "Refnum", "Cluster", "Cluster", "String")
            or slots[0].lv_type.ref_type != "LVObjCtl"):
        return None
    reference = _operand(ctx, slots[0], "None")
    error = _operand(ctx, slots[2], "None")
    result = ctx.make_output_var("property_result", node.id)
    bindings = {slots[1].id: reference}
    if slots[4].direction == "output":
        code = "{} = _errors.get_string_value({}, {})".format(result, reference, error)
        bindings[slots[4].id] = result + "[0]"
        bindings[slots[3].id] = result + "[1]"
    else:
        value = _operand(ctx, slots[4], "''")
        code = "{} = _errors.set_string_value({}, {}, {})".format(result, reference, error, value)
        bindings[slots[3].id] = result
    return CodeFragment(ast.parse(code).body, bindings, imports={RUNTIME})


def details_panel_module(source_sha256, context):
    """Keep this saved modal panel as one host operation with its saved field contract."""
    vi_name = _PANEL_SOURCES.get(source_sha256)
    if vi_name is None:
        return None
    from .._vendor.lvkit.codegen.ast_utils import parameter_names, result_field_names, to_function_name
    from .._vendor.lvkit.codegen.builder import build_args, build_result_class_name

    inputs = context.inputs + context.off_pane_inputs
    outputs = context.outputs + context.off_pane_outputs
    params = parameter_names(inputs)
    names = result_field_names(context.outputs, context.off_pane_outputs)
    result_type = build_result_class_name(context.name)
    field_lines = "\n".join("    {}: Any".format(names[t.id]) for t in outputs)
    inputs_expr = ", ".join("{!r}: {}".format(t.name, params[t.id]) for t in inputs)
    outputs_expr = ", ".join("{}=panel[{!r}]".format(names[t.id], t.name) for t in outputs)
    tree = ast.parse(
        "from typing import Any, NamedTuple\n{}\n"
        "class {}(NamedTuple):\n{}\n"
        "def {}():\n"
        "    panel = _errors.show_saved_panel({!r}, {{{}}})\n"
        "    return {}({})\n".format(RUNTIME, result_type, field_lines,
                                    to_function_name(context.name), vi_name, inputs_expr, result_type, outputs_expr))
    tree.body[-1].args = build_args(context.inputs, context.off_pane_inputs)
    return tree
