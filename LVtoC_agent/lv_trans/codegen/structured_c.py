"""Native C emission for the finite saved-graph program and value ABI.

Expressions are sequenced into temporaries: C's unspecified argument evaluation
order must not reorder LabVIEW dataflow effects. Public connectors and saved
panel results use distinct symbols, as in the Python backend.
"""

from __future__ import annotations

from pathlib import Path

from ..contracts.targets import TargetLanguage
from ..ir.nodes import IrNodeKind
from ..ir.structured_program import validate_program
from ..lowering.report import LoweringReport
from ..types.naming import vi_to_function_name


ABI_VERSION = "saved-graph-value-c-v1"


def c_string(value, encoding="utf-8"):
    data = value.encode(encoding)
    return '"' + ''.join(chr(x) if 32 <= x < 127 and x not in (34, 92)
                         else "\\{:03o}".format(x) for x in data) + '"'


def runtime_header():
    root = Path(__file__).parent
    return "\n".join((root / name).read_text(encoding="utf-8") for name in (
        "saved_graph_runtime.h", "saved_graph_variant.h", "saved_graph_arrays.h", "saved_graph_builtins.h"))


class StructuredCEmitter:
    def __init__(self, prepared):
        self.prepared = prepared
        self.module = prepared.module
        self.metadata = validate_program(self.module)
        if any(record["module"] in ("queue_runtime", "lvkit.labview_queue") for record in self.metadata["imports"]):
            raise ValueError("Saved queue operations are not qualified for native C")
        self.lines = []
        self.serial = 0
        self.depth = 1
        self.callables = {}
        self.builtins = {}
        self.dependencies = set()
        for record in self.metadata["imports"]:
            for name, alias in record["names"]:
                alias = alias or name
                if record["level"] == 1 and record["module"] not in (None, "runtime_support"):
                    self.callables[alias] = "lvsg_" + name
                    self.dependencies.add("lvsg_" + name)
                elif name == "hls_preprocess":
                    self.builtins[alias] = "hls_preprocess"
                elif name == "match_pattern":
                    self.builtins[alias] = "match_pattern"
        for node in self.module.body:
            if node.kind == IrNodeKind.FUNCTION:
                self.callables[node.attrs["name"]] = "lvsg_" + node.attrs["name"]

    def emit(self, line):
        self.lines.append("    " * self.depth + line)

    def temp(self, expression):
        self.serial += 1
        name = "t_" + str(self.serial)
        self.emit("sg_value *{} = {};".format(name, expression))
        self.emit("(void){};".format(name))
        self.emit("if (c->status) return NULL;")
        return name

    def array(self, args, prefix="values", ctype="sg_value *"):
        if not args:
            return "NULL"
        self.serial += 1
        name = prefix + "_" + str(self.serial)
        self.emit("{} {}[] = {{{}}};".format(ctype, name, ", ".join(args)))
        return name

    def expr(self, value):
        if value is None:
            return "NULL"
        op = value["op"]
        args = value.get("args", [])
        if op == "constant":
            v = value["value"]
            if v is None:
                return "NULL"
            if type(v) is bool:
                call = "sg_bool(c, {})".format(int(v))
            elif type(v) is int:
                if not -(1 << 63) <= v < 1 << 64:
                    raise ValueError("C value integer exceeds 64 bits")
                call = "sg_int(c, (int64_t)UINT64_C({}))".format(v & ((1 << 64) - 1))
            elif type(v) is float:
                call = "sg_real(c, {})".format(repr(v))
            else:
                call = "sg_string(c, {}, {})".format(c_string(v, "latin-1"), len(v.encode("latin-1")))
            return self.temp(call)
        if op == "read":
            return "v_" + value["name"]
        if op == "member":
            return self.temp("sg_field(c, {}, {})".format(self.expr(args[0]), c_string(value["name"])))
        if op == "element":
            base = self.expr(args[0])
            if args[1]["op"] == "slice":
                parts = [self.expr(v) for v in args[1]["args"]]
                return self.temp("sg_slice(c, {}, {})".format(base, ", ".join(parts)))
            return self.temp("sg_at(c, {}, sg_i({}))".format(base, self.expr(args[1])))
        if op in ("tuple", "list", "map"):
            values = [self.expr(a) for a in args]
            kind = {"tuple": "SG_CLUSTER", "list": "SG_ARRAY", "map": "SG_MAP"}[op]
            return self.temp("sg_seq(c, {}, {}, {}, NULL)".format(kind, len(values), self.array(values)))
        if op == "binary_value":
            left, right = [self.expr(a) for a in args]
            return self.temp("sg_binary(c, {}, {}, {})".format(c_string(value["operator"]), left, right))
        if op == "unary_value":
            return self.temp("sg_unary(c, {}, {})".format(c_string(value["operator"]), self.expr(args[0])))
        if op in ("choose", "boolean"):
            result = self.temp(self.expr(args[0]))
            if op == "choose":
                self.emit("if (sg_truth({})) {{".format(result))
                self.depth += 1
                self.emit("{} = {};".format(result, self.expr(args[1])))
                self.depth -= 1
                self.emit("} else {")
                self.depth += 1
                self.emit("{} = {};".format(result, self.expr(args[2])))
                self.depth -= 1
                self.emit("}")
            else:
                for a in args[1:]:
                    self.emit("if ({}sg_truth({})) {{".format("!" if value["operator"] == "or" else "", result))
                    self.depth += 1
                    self.emit("{} = {};".format(result, self.expr(a)))
                    self.depth -= 1
                    self.emit("}")
            return result
        if op == "comparison":
            left = self.temp(self.expr(args[0]))
            result = self.temp("sg_bool(c, 1)")
            for operator, arg in zip(value["operators"], args[1:]):
                self.emit("if (sg_truth({})) {{".format(result))
                self.depth += 1
                right = self.expr(arg)
                self.emit("{} = sg_cmp(c, {}, {}, {});".format(result, c_string(operator), left, right))
                # Chained comparisons evaluate their middle operand only once.
                self.emit("{} = {};".format(left, right))
                self.depth -= 1
                self.emit("}")
            return result
        if op == "comprehension":
            result = self.temp("sg_seq(c, SG_ARRAY, 0, NULL, NULL)")
            def generate(level):
                if level == len(value["generators"]):
                    element = self.expr(args[0])
                    array = self.array(["{NULL, " + element + "}"], "append_args", "sg_arg")
                    self.emit('sg_method(c, {}, "append", 1, {});'.format(result, array))
                    return
                generator = value["generators"][level]
                sequence = self.expr(generator["iterable"])
                self.serial += 1
                index = "comp_" + str(self.serial)
                self.emit("if (!{}) return sg_fail(c, SG_TYPE, \"null comprehension\");".format(sequence))
                self.emit("for (size_t {0}=0; {0}<{1}->length && sg_tick(c); {0}++) {{".format(index, sequence))
                self.depth += 1
                self.assign(generator["target"], self.temp("sg_at(c, {}, (int64_t){})".format(sequence, index)))
                for condition in generator["conditions"]:
                    self.emit("if (!sg_truth({})) continue;".format(self.expr(condition)))
                generate(level + 1)
                self.depth -= 1
                self.emit("}")
            generate(0)
            return result
        if op == "flatten_i32_json":
            return self.invoke_builtin("flatten_i32_json", args, [])
        if op == "invoke":
            func = args[0]
            if (func["op"] == "member" and func["name"] == "call_saved_vi"
                    and func["args"][0] == {"op": "read", "name": "_front"}):
                if (len(args) != 3 or args[1]["op"] != "read" or args[1]["name"] not in self.callables
                        or args[2]["op"] != "constant" or not isinstance(args[2]["value"], str)):
                    raise ValueError("Invalid saved subVI execution scope")
                return self.expr({**value, "args": [args[1]]})
            values = [self.expr(a) for a in args[1:]]
            pairs = ["{NULL, " + v + "}" for v in values]
            pairs.extend("{" + c_string(k) + ", " + self.expr(v) + "}" for k, v in value.get("keywords", []))
            array = self.array(pairs, "args", "sg_arg")
            suffix = "{}, {}".format(len(pairs), array)
            if func["op"] == "read":
                name = func["name"]
                if name == "complex" and name not in self.callables:
                    raise ValueError("Saved complex values are not qualified for native C")
                if name in self.callables:
                    return self.temp("{}(c, {})".format(self.callables[name], suffix))
                return self.temp("sg_builtin(c, {}, {})".format(c_string(self.builtins.get(name, name)), suffix))
            if func["op"] == "member":
                base = func["args"][0]
                if base["op"] == "read" and base["name"] == "_dialog":
                    raise ValueError("Saved modal dialogs are not qualified for native C")
                if base["op"] == "read" and base["name"] == "_analysis":
                    if func["name"] in ("ramp_pattern", "special_matrix"):
                        return self.temp("sg_builtin(c, {}, {})".format(c_string("_analysis." + func["name"]), suffix))
                    raise ValueError("Saved NI analysis calls require the Python runtime")
                if base["op"] == "read" and base["name"] == "_errors":
                    raise ValueError("Saved error handling services require the Python runtime")
                if base["op"] == "read" and base["name"] == "_shared_variable":
                    raise ValueError("Saved shared variables require the Python runtime")
                if base["op"] == "read" and base["name"] in ("_front", "_num", "_lv", "math"):
                    if base["name"] == "_front" and func["name"] == "open_saved_vi_reference":
                        raise ValueError("Saved VI references require the Python runtime")
                    if base["name"] == "_front" and func["name"] in ("to_timestamp", "sinc", "sine_cosine"):
                        raise ValueError("Saved timestamp and trigonometric operations require the Python runtime")
                    if base["name"] == "_front" and func["name"] in ("read_vi_state", "write_vi_state"):
                        raise ValueError("Saved clone state requires the Python runtime")
                    if base["name"] == "_front" and func["name"] in ("dvr_valid", "dvr_error"):
                        raise ValueError("Saved Data Value Reference operations require the Python runtime")
                    if base["name"] == "_front" and func["name"] == "array_to_spreadsheet_string":
                        raise ValueError("Array To Spreadsheet String is not qualified for native C")
                    if base["name"] == "_front" and func["name"] == "format_into_string":
                        raise ValueError("Format Into String is not qualified for native C")
                    if base["name"] == "_front" and func["name"] == "complex_numeric":
                        raise ValueError("Saved complex values are not qualified for native C")
                    if base["name"] == "_front" and func["name"] == "stop_vi":
                        raise ValueError("Stop is not qualified for native C")
                    if base["name"] == "_front" and func["name"] in ("class_fields", "replace_class_fields", "extend_class_value"):
                        raise ValueError("Saved class values are not qualified for native C")
                    return self.temp("sg_builtin(c, {}, {})".format(c_string(base["name"] + "." + func["name"]), suffix))
                return self.temp("sg_method(c, {}, {}, {})".format(self.expr(base), c_string(func["name"]), suffix))
            raise ValueError("C dynamic callable is not qualified")
        raise ValueError("C structured expression is not qualified: " + op)

    def invoke_builtin(self, name, args, keywords):
        pairs = ["{NULL, " + self.expr(a) + "}" for a in args]
        pairs.extend("{" + c_string(k) + ", " + self.expr(v) + "}" for k, v in keywords)
        array = self.array(pairs, "args", "sg_arg")
        return self.temp("sg_builtin(c, {}, {}, {})".format(c_string(name), len(pairs), array))

    def assign(self, target, value):
        op = target["op"]
        if op == "read":
            self.emit("v_{} = {};".format(target["name"], value))
        elif op in ("tuple", "list"):
            self.emit("if (!sg_sequence({0}) || {0}->length != {1}) return sg_fail(c, SG_ARGUMENT, \"unpack arity\");".format(value, len(target["args"])))
            for i, child in enumerate(target["args"]):
                self.assign(child, self.temp("sg_at(c, {}, {})".format(value, i)))
        elif op == "member":
            self.emit("sg_assign_field(c, {}, {}, {});".format(self.expr(target["args"][0]), c_string(target["name"]), value))
        elif op == "element":
            self.emit("sg_assign_index(c, {}, {}, {});".format(self.expr(target["args"][0]), self.expr(target["args"][1]), value))
        else:
            raise ValueError("Invalid C assignment")

    def nodes(self, nodes):
        for node in nodes:
            a = node.attrs
            op = a["operation"]
            self.emit("c->location = {};".format(c_string(self.metadata["entry"] + ":" + str(a.get("id", op)))))
            self.emit("if (!sg_tick(c)) return NULL;")
            if op == "assign":
                value = self.expr(a["expression"])
                for t in a["targets"]:
                    self.assign(t, value)
            elif op == "effect":
                self.expr(a["expression"])
            elif op == "return":
                values = [self.expr(v) for v in a["values"]]
                if self.entry:
                    names = self.array([c_string(s) for s in self.metadata["result_fields"]], "fields", "const char *")
                    result = self.temp("sg_seq(c, SG_CLUSTER, {}, {}, {})".format(len(values), self.array(values), names))
                else:
                    result = values[0] if len(values) == 1 else self.temp("sg_seq(c, SG_CLUSTER, {}, {}, NULL)".format(len(values), self.array(values)))
                self.emit("return {};".format(result))
            elif op == "if":
                self.emit("if (sg_truth({})) {{".format(self.expr(a["condition"])))
                self.depth += 1
                self.nodes(node.children[:a["then_count"]])
                self.depth -= 1
                self.emit("} else {")
                self.depth += 1
                self.nodes(node.children[a["then_count"]:])
                self.depth -= 1
                self.emit("}")
            elif op == "while":
                self.emit("while (sg_tick(c)) {")
                self.depth += 1
                self.emit("if (!sg_truth({})) break;".format(self.expr(a["condition"])))
                self.nodes(node.children)
                self.depth -= 1
                self.emit("}")
            elif op == "for":
                iterable = self.expr(a["iterable"])
                self.serial += 1
                index = "i_" + str(self.serial)
                self.emit("if (!{0}) return sg_fail(c, SG_TYPE, \"null iterable\");".format(iterable))
                self.emit("for (size_t {0}=0; {0}<{1}->length && sg_tick(c); {0}++) {{".format(index, iterable))
                self.depth += 1
                self.assign(a["target_expression"], self.temp("sg_at(c, {}, (int64_t){})".format(iterable, index)))
                self.nodes(node.children)
                self.depth -= 1
                self.emit("}")
            elif op == "case":
                selector = self.expr(a["selector"])
                self.emit("{")
                self.depth += 1
                self.serial += 1
                matched = "matched_" + str(self.serial)
                self.emit("int {}=0;".format(matched))
                for branch in node.children:
                    matches = [self.expr(v) for v in branch.attrs.get("matches", [])]
                    test = "1" if branch.attrs["default"] else " || ".join("sg_equal({}, {})".format(selector, v) for v in matches)
                    self.emit("if (!{} && ({})) {{".format(matched, test))
                    self.depth += 1
                    self.emit("{}=1;".format(matched))
                    self.nodes(branch.children)
                    self.depth -= 1
                    self.emit("}")
                self.depth -= 1
                self.emit("}")
            elif op == "break":
                self.emit("break;")
            elif op == "raise":
                self.emit('return sg_fail(c, SG_UNSUPPORTED, "saved graph raised an error");')
            elif op != "pass":
                raise ValueError("C structured statement is not qualified: " + op)

    def generate(self):
        functions = [n for n in self.module.body if n.kind == IrNodeKind.FUNCTION]
        signature = "sg_value *{}(sg_ctx *c, size_t argc, const sg_arg *argv)"
        declarations = [signature.format(name) + ";" for name in sorted(set(self.callables.values()) | self.dependencies)]
        for node in functions:
            a = node.attrs
            self.entry = a["entry"]
            self.depth = 0
            self.emit(signature.format(self.callables[a["name"]]) + " {")
            self.depth = 1
            names = set()
            def collect(value):
                if isinstance(value, dict):
                    if value.get("op") == "read":
                        names.add(value["name"])
                    for child in value.values():
                        collect(child)
                elif isinstance(value, (list, tuple)):
                    for child in value:
                        collect(child)
            def collect_nodes(nodes):
                for child in nodes:
                    collect(child.attrs)
                    collect_nodes(child.children)
            collect_nodes(node.children)
            names.update(p["name"] for p in a["parameters"])
            for name in sorted(names):
                self.emit("sg_value *v_{} = NULL;".format(name))
                self.emit("(void)v_{};".format(name))
            parameters = self.array([c_string(p["name"]) for p in a["parameters"]], "params", "const char *")
            self.emit("if (!sg_validate_args(c, argc, argv, {}, {})) return NULL;".format(len(a["parameters"]), parameters))
            for i, p in enumerate(a["parameters"]):
                self.emit("if (sg_has_arg(argc, argv, {}, {})) {{".format(i, c_string(p["name"])))
                self.depth += 1
                self.emit("v_{}=sg_argument(c, argc, argv, {}, {});".format(p["name"], i, c_string(p["name"])))
                self.depth -= 1
                self.emit("} else {")
                self.depth += 1
                if p["default"] is None:
                    self.emit('return sg_fail(c, SG_ARGUMENT, "missing required argument");')
                else:
                    self.emit("v_{}={};".format(p["name"], self.expr(p["default"])))
                self.depth -= 1
                self.emit("}")
            self.nodes(node.children)
            self.emit("return NULL;")
            self.depth = 0
            self.emit("}")
        public = vi_to_function_name(Path(self.module.vi_path), TargetLanguage.C)
        self.depth = 0
        self.emit(signature.format(public) + " {")
        self.depth = 1
        inputs = [b for b in self.metadata["connector_bindings"] if b["direction"] == "input" and b["slot"] is not None]
        params = self.array([c_string(b["public_name"]) for b in inputs], "public_params", "const char *")
        self.emit("if (!sg_validate_args(c, argc, argv, {}, {})) return NULL;".format(len(inputs), params))
        args = []
        for i, b in enumerate(inputs):
            self.emit("if (!sg_has_arg(argc, argv, {}, {})) return sg_fail(c, SG_ARGUMENT, \"missing connector\");".format(i, c_string(b["public_name"])))
            v = self.temp("sg_argument(c, argc, argv, {}, {})".format(i, c_string(b["public_name"])))
            args.append("{" + c_string(b["name"]) + ", " + v + "}")
        result = self.temp("lvsg_{}(c, {}, {})".format(self.metadata["entry"], len(args), self.array(args, "public_args", "sg_arg")))
        outputs = [b for b in self.metadata["connector_bindings"] if b["direction"] == "output" and b["slot"] is not None]
        values = [self.temp("sg_field(c, {}, {})".format(result, c_string(b["name"]))) for b in outputs]
        labels = self.array([c_string(b["public_name"]) for b in outputs], "public_outputs", "const char *")
        self.emit("return sg_seq(c, SG_CLUSTER, {}, {}, {});".format(len(values), self.array(values), labels))
        self.depth = 0
        self.emit("}")
        guard = "LVSG_" + public.upper() + "_H"
        header = "\n".join(["#ifndef " + guard, "#define " + guard, runtime_header(),
                            *declarations, signature.format(public) + ";", "#endif", ""])
        source = '\n'.join(['#include "{}.h"'.format(public), *self.lines, ""])
        return header, source, LoweringReport(self.module.vi_name, self.module.vi_path)
