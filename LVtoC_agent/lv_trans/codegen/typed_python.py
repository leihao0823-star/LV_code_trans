"""Python emission from the shared typed value/control-flow records."""
from __future__ import annotations

import ast
from pathlib import Path

from ..bridge.agent import TargetLanguage
from ..ir.dataflow import expression_type
from ..ir.nodes import IrNodeKind
from ..ir.types import LvTypeKind, TerminalDirection
from ..lowering.report import LoweringReport, UnsupportedEntry
from ..types.naming import vi_to_function_name
from ..types.type_system import terminal_py_name
from .python_runtime import emit_runtime


def _annotation(typ):
    if typ.kind == LvTypeKind.ARRAY:
        return "List[{}]".format(_annotation(typ.element_type))
    return {LvTypeKind.DBL: "float", LvTypeKind.I32: "int", LvTypeKind.I64: "int",
            LvTypeKind.U32: "int", LvTypeKind.BOOLEAN: "bool", LvTypeKind.STRING: "str",
            LvTypeKind.TIMESTAMP: "Dict[str, int]", LvTypeKind.WAVEFORM: "Dict[str, Any]"}.get(typ.kind, "Any")


class TypedPythonEmitter:
    def __init__(self, prepared):
        self.prepared = prepared
        self.module = prepared.module
        self.names = prepared.name_plan.mapping("python")
        terminals = self.module.terminals or self.module.panel_terminals
        self.parameters = {terminal_py_name(item) for item in terminals if item.direction != TerminalDirection.OUTPUT}
        self.features = set()
        self.indices = {}
        self.next_states = []
        self.lines = []

    def name(self, value):
        return self.names.get(value, value)

    def define_name(self, value):
        identifier = self.name(value)
        if identifier in self.parameters:
            candidate = identifier + "_value"
            while candidate in self.parameters or candidate in self.names.values():
                candidate += "_value"
            self.names[value] = identifier = candidate
        return identifier

    def expr(self, value):
        operation = value["op"]
        args = value.get("args", [])
        if operation == "symbol":
            return value["name"] if value.get("binding") == "parameter" else self.name(value["name"])
        if operation == "literal":
            return value["literal"]
        operands = [self.expr(argument) for argument in args]
        if operation == "unary":
            result = "({}{})".format(value["operator"], operands[0])
            if expression_type(value).kind == LvTypeKind.I32:
                self.features.add("i32")
                return "_lv_i32({})".format(result)
            return result
        if operation in ("binary", "compare"):
            operator = value["operator"]
            if expression_type(value).kind == LvTypeKind.ARRAY:
                self.features.add("array_binary")
                typ = expression_type(value)
                while typ.kind == LvTypeKind.ARRAY:
                    typ = typ.element_type
                if typ.kind == LvTypeKind.I32:
                    self.features.add("i32")
                    return "_lv_array_binary({}, {}, {!r}, True)".format(*operands, operator)
                return "_lv_array_binary({}, {}, {!r})".format(*operands, operator)
            if operator == "/":
                self.features.add("divide")
                return "_lv_divide({}, {})".format(*operands)
            result = "({} {} {})".format(operands[0], operator, operands[1])
            if expression_type(value).kind == LvTypeKind.I32 and operator in ("+", "-", "*"):
                self.features.add("i32")
                return "_lv_i32({})".format(result)
            return result
        if operation == "array_length":
            return "len({})".format(operands[0])
        if operation == "array_item":
            return "{}[{}]".format(*operands)
        if operation == "array_literal":
            return "[{}]".format(", ".join(operands))
        if operation in ("array_concat", "array_stack"):
            self.features.add("array_build")
            typ = expression_type(args[0])
            leaf = typ
            while leaf.kind == LvTypeKind.ARRAY:
                leaf = leaf.element_type
            default = {LvTypeKind.STRING: "''", LvTypeKind.BOOLEAN: "False", LvTypeKind.DBL: "0.0"}.get(leaf.kind, "0")
            return "_lv_array_build([{}], {}, {}, {})".format(", ".join(operands), typ.rank, operation == "array_stack", default)
        if operation == "sin":
            self.features.add("sin")
            return "_lv_sin({})".format(operands[0])
        if operation == "timestamp":
            self.features.add("timestamp")
            return "_lv_timestamp({})".format(operands[0])
        if operation == "clock":
            self.features.add("timestamp")
            return "_lv_clock()"
        if operation == "waveform":
            return '{{"t0": {}, "dt": {}, "Y": {}}}'.format(*operands)
        raise ValueError("typed Python operation is not supported: " + operation)

    def emit(self, text, depth):
        self.lines.append("    " * depth + text)

    def nodes(self, nodes, depth):
        for node in nodes:
            if node.attrs.get("structured"):
                from ..ir.structured_program import PROFILE

                if self.module.capability_strategy != PROFILE:
                    raise ValueError("Structured statements require an explicit saved-graph profile")
                from .structured_python import statement

                statement(self, node, depth)
                continue
            before = len(self.lines)
            operand = None
            attrs = node.attrs
            if attrs.get("disposition", {}).get("status") == "consumed":
                if attrs.get("role") == "branch":
                    self.nodes(node.children, depth)
                continue
            if attrs.get("role") == "structure":
                if node.kind == IrNodeKind.FOR:
                    self.loop(node, depth)
                elif node.kind == IrNodeKind.CASE:
                    self.case(node, depth)
                else:
                    raise ValueError("typed Python structure is unsupported")
                continue
            if "call_expression" in attrs:
                call = attrs["call_expression"]
                invocation = "{}({})".format(call["function"], ", ".join(self.expr(argument) for argument in call["args"]))
                if call["generated_slot"] is not None and call["return_arity"] > 1:
                    invocation += "[{}]".format(call["generated_slot"])
                targets = ", ".join(self.define_name(target) for target in attrs.get("targets", []))
                self.emit((targets + " = " if targets else "") + invocation, depth)
                continue
            value = attrs.get("expression")
            if value is None:
                raise ValueError("typed Python node has no expression")
            operation = attrs.get("operation")
            if operation == "output_wire":
                # The final ordered return is the output-wire projection.
                continue
            if operation == "collect":
                self.emit("{}.append({})".format(self.name(attrs["target"]), self.expr(value)), depth)
            elif operation == "next_state":
                temporary = "next_" + self.name(attrs["register"])
                self.emit("{} = {}".format(temporary, self.expr(value)), depth)
                self.next_states[-1].append((self.name(attrs["register"]), temporary))
            else:
                operand = self.expr(value)
                self.emit("{} = {}".format(self.define_name(attrs["target"]), operand), depth)
            from ..ir.source_ledger import record_emission
            record_emission(self, node, before, operand, "python")

    def loop(self, node, depth):
        attrs = node.attrs
        counter = "index_" + attrs["struct_id"]
        self.names[counter] = "iteration_{}".format(len(self.indices) + 1)
        self.indices[attrs["struct_id"]] = self.names[counter]
        for state in attrs["states"]:
            initial = self.expr(state["initial"])
            self.emit("{} = {}".format(self.define_name(state["target"]), initial), depth)
        for output in attrs.get("outputs", []):
            self.emit("{} = []".format(self.define_name(output["target"])), depth)
        bounds = [self.expr(bound) for bound in attrs["bounds"]]
        bound = bounds[0] if len(bounds) == 1 else "min({})".format(", ".join(bounds))
        self.emit("for {} in range(max(0, int({}))):".format(self.name(counter), bound), depth)
        before = len(self.lines)
        self.next_states.append([])
        self.nodes(node.children, depth + 1)
        updates = self.next_states.pop()
        if updates:
            targets, values = zip(*updates)
            self.emit("{} = {}".format(", ".join(targets), ", ".join(values)), depth + 1)
        if len(self.lines) == before:
            self.emit("pass", depth + 1)

    def case(self, node, depth):
        selector = self.expr(node.attrs["selector_expression"])
        for index, branch in enumerate(node.children):
            frame = ast.literal_eval(str(branch.attrs["frame"]))
            self.emit("{} {} == {!r}:".format("if" if index == 0 else "elif", selector, frame), depth)
            before = len(self.lines)
            self.nodes(branch.children, depth + 1)
            if len(self.lines) == before:
                self.emit("pass", depth + 1)
        self.emit("else:", depth)
        self.emit('raise ValueError("Case selector has no supported frame")', depth + 1)

    def generate(self):
        from ..ir.structured_program import PROFILE

        if self.module.capability_strategy == PROFILE:
            from .structured_python import generate

            return generate(self)
        from ..ir.source_ledger import begin_emission, emission_receipt, record_python_outputs
        begin_emission(self, "python")
        module = self.module
        fn = vi_to_function_name(Path(module.vi_path), TargetLanguage.PYTHON)
        adapter = module.interface_status == "declared" and not module.terminals and bool(module.panel_terminals)
        terminals = module.panel_terminals if adapter else module.terminals
        inputs = [terminal for terminal in terminals if terminal.direction != TerminalDirection.OUTPUT]
        outputs = [terminal for terminal in terminals if terminal.direction != TerminalDirection.INPUT]
        params = ", ".join("{}: {}".format(terminal_py_name(item), _annotation(item.lv_type)) for item in inputs)
        return_types = [_annotation(item.lv_type) for item in outputs]
        annotation = "None" if not return_types else return_types[0] if len(return_types) == 1 else "Tuple[{}]".format(", ".join(return_types))
        execution_fn = fn + "_panel" if adapter else fn
        signature = "def {}({}) -> {}:".format(execution_fn, params, annotation)
        if len(signature) <= 100:
            self.emit(signature, 0)
        else:
            self.emit("def {}(".format(execution_fn), 0)
            for item in inputs:
                self.emit("{}: {},".format(terminal_py_name(item), _annotation(item.lv_type)), 1)
            self.emit(") -> {}:".format(annotation), 0)
        self.emit('"""{}; outputs follow the declared {} order."""'.format(
            "Panel execution adapter (not a public SubVI signature)" if adapter else "Converted VI algorithm",
            "panel" if adapter else "connector"), 1)
        lowering = LoweringReport(module.vi_name, module.vi_path)
        if module.dataflow_status != "complete":
            for diagnostic in module.dataflow_diagnostics:
                lowering.add(UnsupportedEntry(kind="TypedDataflow", detail=diagnostic["detail"], source_line=diagnostic["source_line"]))
            self.emit('raise NotImplementedError("UNLOWERED: TypedDataflow")', 1)
        else:
            self.nodes(module.body, 1)
            values = [self.expr(module.execution_outputs[item.name]) for item in outputs]
            before = len(self.lines)
            self.emit("return " + (", ".join(values) if values else "None"), 1)
            record_python_outputs(self, outputs, values, before)
        if adapter:
            self.emit("", 0)
            self.emit("def {}() -> None:".format(fn), 0)
            self.emit('"""Zero-pin connector; run panel defaults and discard panel indicators."""', 1)
            defaults = [repr(module.panel_defaults.get(item.name, [] if item.lv_type.kind == LvTypeKind.ARRAY else 0)) for item in inputs]
            self.emit("{}({})".format(execution_fn, ", ".join(defaults)), 1)
            self.emit("return None", 1)
        imports, helpers = emit_runtime(self.features)
        referenced = {node.id for node in ast.walk(ast.parse(helpers + '\n' + '\n'.join(self.lines))) if isinstance(node, ast.Name)}
        typing_names = sorted(referenced & {"Any", "Dict", "List", "Tuple"})
        typing_import = ["from typing import " + ", ".join(typing_names)] if typing_names else []
        source = '\n'.join([
            '"""Converted from LabVIEW VI: {} (typed dataflow)."""'.format(module.vi_name),
            "from __future__ import annotations", *typing_import,
            *imports,
            *["from {} import {}".format(Path(item.source_file).stem, item.function_name) for item in self.prepared.subvis],
            "", helpers, "", *self.lines, "",
        ])
        self.source_ledger_receipt = emission_receipt(self, source)
        return source, lowering


# Definition-time observations for optional native typed-emission reuse.
from ..common.native_snapshot import capture_native_namespace as _capture_emission_namespace

_EMISSION_NATIVE = _capture_emission_namespace(globals())
