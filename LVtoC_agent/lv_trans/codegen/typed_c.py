"""C11 emission of the same typed values and canonical structures as Python."""
from __future__ import annotations

import ast
from pathlib import Path

from ..bridge.agent import TargetLanguage
from ..ir.dataflow import expression_type
from ..ir.nodes import IrNodeKind, walk_ir_nodes
from ..ir.type_codec import array_type, type_from_dict
from ..ir.types import LvType, LvTypeKind, TerminalDirection
from ..lowering.report import LoweringReport, UnsupportedEntry
from ..types.naming import vi_to_function_name
from ..types.type_system import terminal_py_name
from .c_runtime import ABI_VERSION, c_type, parameter_declarations, runtime_header

_COMPOSITE = (LvTypeKind.ARRAY, LvTypeKind.TIMESTAMP, LvTypeKind.WAVEFORM)
_OWNED = (LvTypeKind.ARRAY, LvTypeKind.WAVEFORM)


class TypedCEmitter:
    def __init__(self, prepared):
        self.prepared = prepared
        self.module = prepared.module
        self.names = prepared.name_plan.mapping("c")
        self.types = {}
        self.declarations = {}
        self.resources = {}
        self.lines = []
        self.serial = 0
        self.loops = []
        self.next_states = []
        self.input_symbols = set()
        self.public_names = set()

    def name(self, value):
        return self.names.get(value, value)

    def emit(self, text, depth=1):
        self.lines.append("    " * depth + text)

    def declare(self, name, typ):
        identifier = self.name(name)
        self.types[name] = typ
        if identifier in self.public_names:
            candidate = identifier + "_value"
            while candidate in self.public_names or candidate in self.declarations:
                candidate += "_value"
            self.names[name] = identifier = candidate
        previous = self.declarations.get(identifier)
        declaration = "{} {} = {{0}};".format(c_type(typ), identifier)
        if previous is not None and previous != declaration:
            raise ValueError("typed C binding has conflicting types: " + identifier)
        self.declarations[identifier] = declaration
        if typ.kind in _OWNED:
            self.resources[identifier] = c_type(typ)
        return identifier

    def temporary(self, typ, role="value"):
        self.serial += 1
        return self.declare("lv_{}_{}".format(role, self.serial), typ)

    def check(self, invocation, depth):
        self.emit("status = {};".format(invocation), depth)
        self.emit("if (status != LV_OK) goto cleanup;", depth)

    def assign(self, name, value, typ, depth):
        identifier = self.declare(name, typ)
        if typ.kind in _OWNED:
            self.emit("{}_release(&{});".format(c_type(typ), identifier), depth)
            self.emit("{} = {};".format(identifier, value), depth)
            self.emit("{}.{}owned = false;".format(identifier, "Y." if typ.kind == LvTypeKind.WAVEFORM else ""), depth)
        else:
            self.emit("{} = {};".format(identifier, value), depth)
        # Retained wire aliases intentionally remain visible without unused warnings.
        self.emit("(void){};".format(identifier), depth)
        return identifier

    def expr(self, value, depth=1):
        operation = value["op"]
        args = value.get("args", [])
        typ = expression_type(value)
        if operation == "symbol":
            parameter = value.get("binding") == "parameter"
            identifier = value["name"] if parameter else self.name(value["name"])
            return "(*{})".format(identifier) if parameter and value["name"] in self.input_symbols else identifier
        if operation == "literal":
            literal = value["literal"]
            if typ.kind == LvTypeKind.BOOLEAN:
                return "true" if ast.literal_eval(literal) else "false"
            if typ.kind == LvTypeKind.I32 and getattr(self, "_source_operation_plan", None) is not None:
                # This profile already checked spelling/value identity. Python's
                # octal/binary/separator spellings are not portable C literals.
                return str(value["value"])
            # A DBL-typed integer lexeme must not trigger integer division in C.
            return "((double)({}))".format(literal) if typ.kind == LvTypeKind.DBL else literal
        operands = [self.expr(argument, depth) for argument in args]
        if operation in ("binary", "compare"):
            operator = value["operator"]
            if typ.kind == LvTypeKind.ARRAY:
                if c_type(typ) != "lv_array_dbl" or operator not in ("+", "-", "*", "/"):
                    raise ValueError("typed C array arithmetic requires DBL and a supported operator")
                arrays = [expression_type(argument).kind == LvTypeKind.ARRAY for argument in args]
                if sum(arrays) != 1:
                    raise ValueError("typed C array-array arithmetic has no verified shape rule")
                index = arrays.index(True)
                if c_type(expression_type(args[index])) != "lv_array_dbl":
                    raise ValueError("typed C array element conversion is not lowered")
                result = self.temporary(typ, "array")
                self.emit("lv_array_dbl_release(&{});".format(result), depth)
                self.check("lv_array_dbl_scalar(&{}, {}, '{}', {}, &{})".format(
                    operands[index], operands[1 - index], operator, "true" if index == 1 else "false", result), depth)
                return result
            if operator not in ("+", "-", "*", "/", "<", "<=", ">", ">=", "==", "!="):
                raise ValueError("typed C scalar operator is unsupported: " + operator)
            if typ.kind == LvTypeKind.I32 and operator in ("+", "-", "*"):
                helper = {"+": "add", "-": "subtract", "*": "multiply"}[operator]
                return "lv_i32_{}({}, {})".format(helper, *operands)
            if typ.kind in (LvTypeKind.I64, LvTypeKind.U32) and operator in ("+", "-", "*", "/"):
                raise ValueError("typed C integer arithmetic requires a verified overflow policy")
            if operator == "/":
                return "((double)({}) / (double)({}))".format(*operands)
            return "({} {} {})".format(operands[0], operator, operands[1])
        if operation == "unary":
            if value["operator"] not in ("+", "-") or typ.kind != LvTypeKind.DBL:
                raise ValueError("typed C unary numeric boundary is not verified")
            return "({}{})".format(value["operator"], operands[0])
        if operation == "array_length":
            return "({}).dimensions[0]".format(operands[0])
        if operation == "array_item":
            if expression_type(args[0]).rank != 1:
                raise ValueError("typed C indexed input requires rank one")
            self.emit("if ((double)({}) < 0 || (double)({}) >= (double)({}).length) {{ status = LV_SHAPE_ERROR; goto cleanup; }}".format(
                operands[1], operands[1], operands[0]), depth)
            return "({}).data[(size_t)({})]".format(*operands)
        if operation == "array_literal":
            if typ.rank != 1:
                raise ValueError("typed C literal array requires rank one")
            result = self.temporary(typ, "array")
            self.emit("{}_release(&{});".format(c_type(typ), result), depth)
            self.check("{}_allocate(&{}, 1, (const size_t[]){{{}}})".format(c_type(typ), result, len(operands)), depth)
            for index, operand in enumerate(operands):
                self.emit("{}.data[{}] = {};".format(result, index, operand), depth)
            return result
        if operation in ("array_concat", "array_stack"):
            result = self.temporary(typ, "array")
            self.emit("{}_release(&{});".format(c_type(typ), result), depth)
            if any(c_type(expression_type(argument)) != c_type(typ) for argument in args):
                raise ValueError("typed C array build element conversion is not lowered")
            inputs = ", ".join("&{}".format(operand) for operand in operands)
            self.check("{}_build((const {} *const[]){{{}}}, {}, {}, &{})".format(
                c_type(typ), c_type(typ), inputs, len(args), "true" if operation == "array_stack" else "false", result), depth)
            return result
        if operation == "sin":
            return "lv_sin({})".format(operands[0])
        if operation in ("timestamp", "clock"):
            result = self.temporary(typ, "timestamp")
            invocation = "lv_timestamp_from_number({}, &{})".format(operands[0], result) if operands else "lv_clock(context, &{})".format(result)
            self.check(invocation, depth)
            return result
        if operation == "waveform":
            result = self.temporary(typ, "waveform")
            self.emit("lv_waveform_dbl_release(&{});".format(result), depth)
            self.emit("{}.t0 = {};".format(result, operands[0]), depth)
            self.emit("{}.dt = {};".format(result, operands[1]), depth)
            self.check("lv_array_dbl_copy(&{}, &{}.Y)".format(operands[2], result), depth)
            return result
        raise ValueError("typed C operation is unsupported: " + operation)

    def nodes(self, nodes, depth=1):
        for node in nodes:
            before = len(self.lines)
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
                    raise ValueError("typed C structure is unsupported")
                continue
            if "call_expression" in attrs:
                self.call(node, depth)
                continue
            operation = attrs.get("operation")
            if operation == "output_wire":
                continue
            value = attrs.get("expression")
            if value is None:
                raise ValueError("typed C node has no expression")
            operand = self.expr(value, depth)
            typ = expression_type(value)
            if operation == "collect":
                self.emit("{}.data[{}] = {};".format(self.name(attrs["target"]), self.loops[-1][0], operand), depth)
            elif operation == "next_state":
                if typ.kind in _OWNED:
                    raise ValueError("typed C aggregate shift state requires value-copy lowering")
                temporary = self.declare("next_" + self.name(attrs["register"]), typ)
                self.emit("{} = {};".format(temporary, operand), depth)
                self.next_states[-1].append((self.name(attrs["register"]), temporary))
            else:
                self.assign(attrs["target"], operand, typ, depth)
            from ..ir.source_ledger import record_emission
            record_emission(self, node, before, operand, "c")

    def loop(self, node, depth):
        attrs = node.attrs
        number = len(self.loops) + self.serial + 1
        iteration = "iteration_{}".format(number)
        count = "iteration_count_{}".format(number)
        self.declarations[iteration] = "size_t {} = 0;".format(iteration)
        self.declarations[count] = "size_t {} = 0;".format(count)
        self.names["index_" + attrs["struct_id"]] = "((int32_t){})".format(iteration)
        for state in attrs["states"]:
            typ = expression_type(state["initial"])
            if typ.kind in _OWNED:
                raise ValueError("typed C aggregate shift state requires value-copy lowering")
            self.assign(state["target"], self.expr(state["initial"], depth), typ, depth)
        bounds = [self.expr(bound, depth) for bound in attrs["bounds"]]
        for index, bound in enumerate(bounds):
            self.emit("if (!isfinite((double)({})) || (double)({}) > INT32_MAX) {{ status = LV_OVERFLOW; goto cleanup; }}".format(bound, bound), depth)
            converted = "((double)({}) > 0 ? (size_t)({}) : 0)".format(bound, bound)
            self.emit("{} = {};".format(count, converted) if index == 0 else "if ({} < {}) {} = {};".format(converted, count, count, converted), depth)
        for output in attrs.get("outputs", []):
            # Indexed scalar output is preallocated using the constrained loop count.
            value = next((child.attrs.get("expression") for child in walk_ir_nodes(node.children)
                          if child.attrs.get("operation") == "collect" and child.attrs.get("target") == output["target"]), None)
            if value is None or expression_type(value).kind in _COMPOSITE:
                raise ValueError("typed C indexed output requires a scalar element")
            typ = array_type(expression_type(value))
            target = self.declare(output["target"], typ)
            self.emit("{}_release(&{});".format(c_type(typ), target), depth)
            self.check("{}_allocate(&{}, 1, (const size_t[]){{{}}})".format(c_type(typ), target, count), depth)
        self.emit("for ({} = 0; {} < {}; ++{}) {{".format(iteration, iteration, count, iteration), depth)
        self.loops.append((iteration, count))
        self.next_states.append([])
        self.nodes(node.children, depth + 1)
        updates = self.next_states.pop()
        for target, temporary in updates:
            self.emit("{} = {};".format(target, temporary), depth + 1)
        self.loops.pop()
        self.emit("}", depth)

    def case(self, node, depth):
        selector = self.expr(node.attrs["selector_expression"], depth)
        for index, branch in enumerate(node.children):
            frame = ast.literal_eval(str(branch.attrs["frame"]))
            if not isinstance(frame, (int, bool)):
                raise ValueError("typed C Case frame requires an integer or Boolean selector")
            frame_text = str(int(frame))
            self.emit("{} ({} == {}) {{".format("if" if index == 0 else "else if", selector, frame_text), depth)
            self.nodes(branch.children, depth + 1)
            self.emit("}", depth)
        self.emit("else { status = LV_VALUE_ERROR; goto cleanup; }", depth)

    def call(self, node, depth):
        call = node.attrs["call_expression"]
        if call.get("c_abi") != ABI_VERSION:
            raise ValueError("SubVI has no compatible typed C ABI declaration")
        args = []
        for value in call["args"]:
            operand = self.expr(value, depth)
            args.append("&{}".format(operand) if expression_type(value).kind in _COMPOSITE else operand)
        types = call.get("all_return_types", [])
        if len(types) != call["return_arity"]:
            raise ValueError("SubVI lacks a complete C output type contract")
        results = [self.temporary(type_from_dict(typ), "call_result") for typ in types]
        for result, typ in zip(results, types):
            if type_from_dict(typ).kind in _OWNED:
                self.emit("{}_release(&{});".format(c_type(type_from_dict(typ)), result), depth)
        self.check("{}_with_context({})".format(call["function"], ", ".join(["context"] + args + ["&" + result for result in results])), depth)
        selected = results if call["generated_slot"] is None else [results[call["generated_slot"]]]
        for target, result, typ in zip(node.attrs.get("targets", []), selected, call["types"]):
            self.assign(target, result, type_from_dict(typ), depth)

    def function(self, name, terminals):
        from ..ir.source_ledger import begin_emission, record_output, record_output_staging
        begin_emission(self, "c")
        self.lines = []
        self.declarations = {}
        self.resources = {}
        self.input_symbols = {terminal_py_name(item) for item in terminals
                              if item.direction != TerminalDirection.OUTPUT and item.lv_type.kind in _COMPOSITE}
        inputs = [item for item in terminals if item.direction != TerminalDirection.OUTPUT]
        outputs = [item for item in terminals if item.direction != TerminalDirection.INPUT]
        self.public_names = {terminal_py_name(item) for item in inputs} | {"out_" + terminal_py_name(item) for item in outputs}
        for item in inputs:
            identifier = terminal_py_name(item)
            self.emit("(void){};".format(identifier))
            if item.lv_type.kind in _COMPOSITE:
                self.emit("if (!{}) return LV_VALUE_ERROR;".format(identifier))
            if item.lv_type.kind == LvTypeKind.ARRAY:
                self.check("{}_valid({})".format(c_type(item.lv_type), identifier), 1)
                self.emit("if ({}->rank != {}) {{ status = LV_SHAPE_ERROR; goto cleanup; }}".format(identifier, item.lv_type.rank))
        for item in outputs:
            identifier = "out_" + terminal_py_name(item)
            self.emit("if (!{}) {{ status = LV_VALUE_ERROR; goto cleanup; }}".format(identifier))
            if item.lv_type.kind in _OWNED:
                view = identifier + "->Y" if item.lv_type.kind == LvTypeKind.WAVEFORM else "(*" + identifier + ")"
                self.emit("if (({}).data || ({}).owned || ({}).length || ({}).rank) {{ status = LV_VALUE_ERROR; goto cleanup; }}".format(view, view, view, view))
        for index, item in enumerate(outputs):
            output = "out_" + terminal_py_name(item)
            aliases = ["out_" + terminal_py_name(other) for other in outputs[:index]]
            aliases += [terminal_py_name(other) for other in inputs if other.lv_type.kind in _COMPOSITE]
            for alias in aliases:
                self.emit("if ((const void *){} == (const void *){}) {{ status = LV_VALUE_ERROR; goto cleanup; }}".format(output, alias))
        self.nodes(self.module.body)
        staged = []
        for item in outputs:
            value = self.module.execution_outputs[item.name]
            operand = self.expr(value)
            temporary = self.temporary(item.lv_type, "output")
            before = len(self.lines)
            if item.lv_type.kind == LvTypeKind.ARRAY:
                self.check("{}_copy(&{}, &{})".format(c_type(item.lv_type), operand, temporary), 1)
            elif item.lv_type.kind == LvTypeKind.WAVEFORM:
                self.emit("{}.t0 = ({}).t0;".format(temporary, operand))
                self.emit("{}.dt = ({}).dt;".format(temporary, operand))
                self.check("lv_array_dbl_copy(&({}).Y, &{}.Y)".format(operand, temporary), 1)
            else:
                self.emit("{} = {};".format(temporary, operand))
            record_output_staging(self, item.name, temporary, operand, before)
            staged.append((item, temporary))
        for item, temporary in staged:
            before = len(self.lines)
            self.emit("*out_{} = {};".format(terminal_py_name(item), temporary))
            record_output(self, item.name, before, "out_" + terminal_py_name(item), temporary)
            if item.lv_type.kind in _OWNED:
                self.emit("memset(&{}, 0, sizeof({}));".format(temporary, temporary))
        self.emit("cleanup:", 0)
        for resource, typ in self.resources.items():
            self.emit("{}_release(&{});".format(typ, resource))
        self.emit("return status;")
        declarations = ["    lv_status status = LV_OK;", "    (void)context;"] + ["    " + text for text in self.declarations.values()]
        params = parameter_declarations(terminals)
        contextual = "lv_status {}_with_context({})".format(name, ", ".join(["const lv_context *context"] + params))
        public = "lv_status {}({})".format(name, ", ".join(params) or "void")
        arguments = [terminal_py_name(item) for item in inputs] + ["out_" + terminal_py_name(item) for item in outputs]
        source = [contextual, "{", *declarations, *self.lines, "}", "", public, "{",
                  "    return {}_with_context({});".format(name, ", ".join(["NULL"] + arguments)), "}", ""]
        return [public + ";", contextual + ";"], source

    def panel_wrapper(self, name, terminals):
        """The zero-pin connector executes defaults without exporting panel pins."""
        inputs = [item for item in terminals if item.direction != TerminalDirection.OUTPUT]
        outputs = [item for item in terminals if item.direction != TerminalDirection.INPUT]
        lines = ["lv_status {}(void)".format(name), "{"]
        args = []
        for index, item in enumerate(inputs):
            default = self.module.panel_defaults.get(item.name)
            if item.lv_type.kind == LvTypeKind.ARRAY:
                if item.lv_type.rank != 1 or not isinstance(default, list):
                    raise ValueError("C panel adapter requires a literal rank-one default")
                local = "panel_input_{}".format(index + 1)
                leaf = item.lv_type.element_type
                if any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in default):
                    raise ValueError("C panel adapter default element is not numeric")
                if default:
                    lines.append("    {} {}_data[] = {{{}}};".format(c_type(leaf), local, ", ".join(repr(value) for value in default)))
                lines.append("    {} {} = {{{}, {}, 1, {{{}}}, false}};".format(
                    c_type(item.lv_type), local, local + "_data" if default else "NULL", len(default), len(default)))
                args.append("&" + local)
            else:
                if not isinstance(default, (int, float, bool)):
                    raise ValueError("C panel adapter lacks a literal scalar default")
                args.append(str(int(default)) if isinstance(default, bool) else repr(default))
        for index, item in enumerate(outputs):
            local = "panel_output_{}".format(index + 1)
            lines.append("    {} {} = {{0}};".format(c_type(item.lv_type), local))
            args.append("&" + local)
        lines.append("    lv_status status = {}_panel({});".format(name, ", ".join(args)))
        for index, item in enumerate(outputs):
            if item.lv_type.kind in _OWNED:
                lines.append("    {}_release(&panel_output_{});".format(c_type(item.lv_type), index + 1))
        lines.extend(["    return status;", "}", ""])
        return lines

    def generate(self):
        from ..ir.source_ledger import SourceLedgerError, emission_receipt
        fn = vi_to_function_name(Path(self.module.vi_path), TargetLanguage.C)
        guard = fn.upper() + "_H"
        report = LoweringReport(self.module.vi_name, self.module.vi_path)
        adapter = not self.module.terminals and bool(self.module.panel_terminals)
        terminals = self.module.panel_terminals if adapter else self.module.terminals
        execution = fn + "_panel" if adapter else fn
        try:
            if self.module.dataflow_status != "complete":
                raise ValueError("typed dataflow is not complete")
            declarations, source = self.function(execution, terminals)
            if adapter:
                declarations.append("lv_status {}(void);".format(fn))
                source += self.panel_wrapper(fn, terminals)
        except SourceLedgerError:
            raise
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            report.add(UnsupportedEntry("TypedC", detail=str(exc)))
            try:
                params = ", ".join(parameter_declarations(self.module.terminals)) or "void"
            except ValueError:
                declarations = []
                source = ["/* UNLOWERED: unknown connector ABI; no callable C artifact. */"]
            else:
                declarations = ["lv_status {}({});".format(fn, params)]
                ignored = [terminal_py_name(item) for item in self.module.terminals if item.direction != TerminalDirection.OUTPUT]
                ignored += ["out_" + terminal_py_name(item) for item in self.module.terminals if item.direction != TerminalDirection.INPUT]
                source = ["lv_status {}({})".format(fn, params), "{", *["    (void){};".format(item) for item in ignored],
                          "    /* UNLOWERED: TypedC; diagnostic is retained in the lowering report. */", "    return LV_UNSUPPORTED;", "}"]
        header = "\n".join(["#ifndef " + guard, "#define " + guard, runtime_header(),
                            "/* ABI: " + ABI_VERSION + "; outputs are transactional, owned and initially zero. */", *declarations, "#endif", ""])
        dependencies = ['#include "{}.h"'.format(item.function_name) for item in self.prepared.subvis]
        text = "\n".join(['#include "{}.h"'.format(fn), *dependencies, "", *source, ""])
        self.source_ledger_receipt = emission_receipt(self, text, header)
        return header, text, report


# Definition-time observations for optional native typed-emission reuse.
from ..common.native_snapshot import capture_native_namespace as _capture_emission_namespace

_EMISSION_NATIVE = _capture_emission_namespace(globals())
