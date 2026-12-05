"""Structured saved-graph operations for the existing typed Python emitter."""

from __future__ import annotations

from pathlib import Path

from ..contracts.targets import TargetLanguage
from ..ir.nodes import IrNodeKind
from ..ir.structured_program import identifier, validate_program
from ..lowering.report import LoweringReport
from ..types.naming import vi_to_function_name
from ..types.type_system import terminal_py_name
from ..ir.types import TerminalDirection
from .structured_python_format import LINE_WIDTH, string_literal, wrap_generated_python


def expression(emitter, value):
    op = value["op"]
    args = value.get("args", [])
    render = lambda x: expression(emitter, x)
    if op == "flatten_i32_json":
        emitter.features.add("json_i32")
        return "_lv_flatten_i32_json({})".format(", ".join(render(x) for x in args))
    if op == "constant":
        literal = value["value"]
        return string_literal(literal) if isinstance(literal, str) else repr(literal)
    if op == "read":
        return identifier(value["name"])
    if op == "member":
        return "({}).{}".format(render(args[0]), identifier(value["name"]))
    if op == "element":
        return "({})[{}]".format(render(args[0]), render(args[1]))
    if op == "slice":
        parts = [render(x) if x is not None else "" for x in args]
        return ":".join(parts if args[2] is not None else parts[:2])
    if op in ("list", "tuple"):
        body = ", ".join(render(x) for x in args)
        return "[{}]".format(body) if op == "list" else "({}{})".format(body, "," if len(args) == 1 else "")
    if op == "map":
        return "{" + ", ".join(render(args[i]) + ": " + render(args[i + 1]) for i in range(0, len(args), 2)) + "}"
    if op in ("binary_value", "boolean"):
        return "(" + (" " + value["operator"] + " ").join(render(x) for x in args) + ")"
    if op == "unary_value":
        return "({} {})".format(value["operator"], render(args[0]))
    if op == "comparison":
        parts = [render(args[0])]
        for operator, argument in zip(value["operators"], args[1:]):
            parts.extend((operator, render(argument)))
        return "(" + " ".join(parts) + ")"
    if op == "choose":
        return "({} if {} else {})".format(render(args[1]), render(args[0]), render(args[2]))
    if op == "invoke":
        parameters = [render(x) for x in args[1:]]
        parameters.extend(identifier(k) + "=" + render(v) for k, v in value.get("keywords", []))
        return "{}({})".format(render(args[0]), ", ".join(parameters))
    if op == "comprehension":
        body = render(args[0])
        for generator in value["generators"]:
            body += " for {} in {}".format(render(generator["target"]), render(generator["iterable"]))
            body += "".join(" if " + render(c) for c in generator["conditions"])
        return "[{}]".format(body) if value["materialized"] else "({})".format(body)
    raise ValueError("Unsupported structured Python expression: " + op)


def statement(emitter, node, depth):
    attrs = node.attrs
    op = attrs["operation"]
    render = lambda x: expression(emitter, x)
    emit = lambda text: emitter.emit(text, depth)
    if op == "assign":
        prefix = " = ".join(render(t) for t in attrs["targets"]) + " = "
        value = render(attrs["expression"])
        emit(prefix + ("(" + value + ")" if len(prefix + value) + 4 * depth > LINE_WIDTH else value))
    elif op == "effect":
        emit(render(attrs["expression"]))
    elif op == "return":
        emit(_return_text([render(x) for x in attrs["values"]], depth))
    elif op == "if":
        split = attrs["then_count"]
        emit("if {}:".format(render(attrs["condition"])))
        emitter.nodes(node.children[:split], depth + 1)
        if not split:
            emitter.emit("pass", depth + 1)
        if node.children[split:]:
            emit("else:")
            emitter.nodes(node.children[split:], depth + 1)
    elif op == "while":
        emit("while {}:".format(render(attrs["condition"])))
        emitter.nodes(node.children, depth + 1)
        if not node.children:
            emitter.emit("pass", depth + 1)
    elif op == "for":
        emit("for {} in {}:".format(render(attrs["target_expression"]), render(attrs["iterable"])))
        emitter.nodes(node.children, depth + 1)
        if not node.children:
            emitter.emit("pass", depth + 1)
    elif op == "case":
        selector = "_lv_case_" + attrs["id"]
        emit(selector + " = " + render(attrs["selector"]))
        for index, branch in enumerate(node.children):
            if branch.attrs["default"]:
                if index != len(node.children) - 1:
                    raise ValueError("Saved Case default must be last")
                emit("else:" if index else "if True:")
            else:
                test = " or ".join(selector + " == " + render(v) for v in branch.attrs["matches"])
                emit(("if " if index == 0 else "elif ") + test + ":")
            emitter.nodes(branch.children, depth + 1)
            if not branch.children:
                emitter.emit("pass", depth + 1)
    elif op in ("break", "pass"):
        emit(op)
    elif op == "raise":
        emit("raise " + render(attrs["expression"]))
    else:
        raise ValueError("Unsupported structured Python statement: " + op)


def _return_text(values, depth):
    payload = ", ".join(values) or "None"
    text = "return " + payload
    return "return (" + payload + ")" if len(text) + 4 * depth > LINE_WIDTH else text


def generate(emitter):
    """Use the common emitter's statement dispatch and connector ABI contract."""
    module = emitter.module
    metadata = validate_program(module)
    public_name = vi_to_function_name(Path(module.vi_path), TargetLanguage.PYTHON)
    entry_name = metadata["entry"]
    if public_name == entry_name:
        raise ValueError("Saved-result adapter name collides with the public connector symbol")
    body_name = "_lv_body_" + entry_name
    if len(body_name) > 72:
        used = {n.attrs["name"] for n in module.body if n.kind == IrNodeKind.FUNCTION and not n.attrs["entry"]}
        body_name = body_name[:72].rstrip("_")
        if body_name in used:
            raise ValueError("Shortened saved body name collides with a helper function")
    emitter.emit('"""Converted from a hash-bound saved graph through the shared IR."""', 0)
    emitter.emit("from __future__ import annotations", 0)
    emitter.emit("from typing import Any, NamedTuple", 0)
    for record in metadata["imports"]:
        if record["module"] == "typing":
            continue
        record = dict(record)
        if record["module"] == "lvkit.runtime.lv":
            record.update(module="lv_runtime", level=1)
        elif record["module"] == "lvkit.runtime.match_pattern":
            record.update(module="match_pattern", level=1)
        elif record["module"] == "lvkit.runtime":
            record.update(module=None, level=1,
                          names=[("lv_runtime" if n == "lv" else n, a or n)
                                 for n, a in record["names"]])
        names = ", ".join(n + (" as " + a if a else "") for n, a in record["names"])
        if record["module"] is None and record["level"] == 0 and any(
                name == "lvkit.runtime.lv" for name, _ in record["names"]):
            raise ValueError("Unsupported saved runtime import form")
        if record["module"] is None and not record["level"]:
            if len(names) + len("import ") > LINE_WIDTH:
                for name, alias in record["names"]:
                    emitter.emit("import " + name + (" as " + alias if alias else ""), 0)
                continue
            line = "import " + names
        else:
            prefix = "from " + "." * record["level"] + (record["module"] or "") + " import "
            line = prefix + names
            if len(line) > LINE_WIDTH:
                line = prefix + "(" + names + ")"
        emitter.emit(line, 0)
    emitter.emit("", 0)
    emitter.emit("class {}(NamedTuple):".format(metadata["result_name"]), 0)
    for name in metadata["result_fields"]:
        emitter.emit(name + ": Any", 1)
    if not metadata["result_fields"]:
        emitter.emit("pass", 1)
    for node in module.body:
        if node.kind != IrNodeKind.FUNCTION:
            continue
        attrs = node.attrs
        name = body_name if attrs["entry"] else attrs["name"]
        parameters = []
        for p in attrs["parameters"]:
            parameter = p["name"]
            if not attrs["entry"] and p["default"] is not None:
                parameter += "=" + expression(emitter, p["default"])
            parameters.append(parameter)
        emitter.emit("", 0)
        emitter.emit("def {}({}):".format(name, ", ".join(parameters)), 0)
        emitter.nodes(node.children, 1)
        if not node.children:
            emitter.emit("pass", 1)
    entry = next(n for n in module.body if n.kind == IrNodeKind.FUNCTION and n.attrs["entry"])
    scoped = metadata["saved_graph"].get("saved_execution_scope", False)

    def body_call(arguments):
        chain_name = metadata["saved_graph"].get("call_chain_name")
        if chain_name:
            return "_front.run_named_saved_vi({})".format(", ".join([repr(chain_name), body_name] + list(arguments)))
        if scoped:
            return "_front.run_saved_vi({})".format(", ".join([body_name] + list(arguments)))
        return "{}({})".format(body_name, ", ".join(arguments))

    inputs = [t for t in module.terminals if t.direction == TerminalDirection.INPUT]
    public_parameters = {t.name: terminal_py_name(t) for t in inputs}
    input_bindings = {b["name"]: b for b in metadata["connector_bindings"] if b["direction"] == "input"}
    body_arguments = []
    for parameter in entry.attrs["parameters"]:
        binding = input_bindings[parameter["name"]]
        if binding["slot"] is not None:
            body_arguments.append(public_parameters[binding["public_name"]])
        elif parameter["default"] is not None:
            body_arguments.append(expression(emitter, parameter["default"]))
        else:
            raise ValueError("Off-pane input lacks a saved default")
    emitter.emit("", 0)
    emitter.emit("def {}({}):".format(public_name, ", ".join(public_parameters[t.name] for t in inputs)), 0)
    emitter.emit("result = " + body_call(body_arguments), 1)
    outputs = [b for b in metadata["connector_bindings"] if b["direction"] == "output" and b["slot"] is not None]
    projection = ["result[{}]".format(metadata["result_fields"].index(b["name"]))
                  if len(metadata["result_fields"]) > 1 else "result" for b in outputs]
    emitter.emit(_return_text(projection, 1), 1)
    parameters = [p["name"] + ("=" + expression(emitter, p["default"]) if p["default"] is not None else "")
                  for p in entry.attrs["parameters"]]
    emitter.emit("", 0)
    emitter.emit("def {}({}):".format(entry_name, ", ".join(parameters)), 0)
    emitter.emit('"""Saved connector and panel results; shares the same emitted IR body."""', 1)
    emitter.emit("result = " + body_call(p["name"] for p in entry.attrs["parameters"]), 1)
    unpack = "*result" if len(metadata["result_fields"]) > 1 else "result" if metadata["result_fields"] else ""
    emitter.emit("return {}({})".format(metadata["result_name"], unpack), 1)
    from .python_runtime import emit_runtime

    imports, helpers = emit_runtime(emitter.features)
    lines = emitter.lines[:2] + imports + ([helpers] if helpers else []) + emitter.lines[2:]
    source = wrap_generated_python("\n".join(lines) + "\n")
    return source, LoweringReport(module.vi_name, module.vi_path)
