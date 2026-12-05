"""Audit delivered Workbench answers against a frozen VI bundle and native diagrams."""
import argparse
import ast
from collections import Counter
from copy import deepcopy
import hashlib
import io
import json
import re
import math
import struct
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
import xml.etree.ElementTree as ET
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lv_trans.agent.report_pages import _array_element, _declared_type, analysis_logic
from lv_trans.agent.selector_table import selector_table
from lv_trans.saved_graph.direct_graph_frontend import scalar_case_labels
from lv_trans.agent.semantic_answer import read_group_reply, statement_contract


def digest(data):
    return hashlib.sha256(data).hexdigest()


def body(tree):
    functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("_lv_body_")]
    if len(functions) != 1:
        raise ValueError("ambiguous executable body")
    return functions[0]


def expression(value):
    return ast.parse(value, mode="eval").body


def read_code_span(text):
    start = re.match(r"`+", text)
    if not start:
        raise ValueError("expected visible inline code")
    delimiter = start[0]
    rest = text[len(delimiter):]
    for match in re.finditer(r"`+", rest):
        if match[0] == delimiter:
            content = rest[:match.start()]
            if content.startswith(" ") and content.endswith(" ") and (content[1:2] == "`" or content[-2:-1] == "`"):
                content = content[1:-1]
            return content, rest[match.end():]
    raise ValueError("unclosed visible inline code")


def visible_statements(text):
    """Decode the user's Markdown independently of the production answer renderer."""
    captions = {"赋值": "set", "条件为真": "if", "条件为假": "else", "按顺序遍历": "for", "循环条件": "while",
                "在数组末尾追加": "append", "在数组末尾连接": "extend", "求值": "effect",
                "退出当前循环": "break", "本侧无操作": "pass", "写入输出": "write"}
    header, marker, logic = text.partition("\n\n**执行逻辑与写入**\n\n")
    if not marker or not header.startswith("**接口**\n\n"):
        return None
    ports, fields, steps, labels = [], [], [], []
    expanded = []
    header, has_unused, unused = header.partition("\n\n图上未用的接线和常量\n\n")
    notes = unused.splitlines()
    if has_unused and (not notes or any(not s.startswith("- ") or len(s) == 2 for s in notes)):
        return None
    header, has_case, case_section = header.partition("\n\n整数 Case 帧\n\n")
    case_frames = {}
    if has_case:
        lines = case_section.splitlines()
        first = re.fullmatch(r"- 选择器 `(\w+)`，结构 (\d+)，默认帧 (\d+)", lines[0]) if lines else None
        frame_labels = [re.fullmatch(r"- 标签 (-?\d+) → 帧 (\d+)", line) for line in lines[1:]]
        if not first or not frame_labels or not all(frame_labels):
            return None
        case_frames = dict(selector=first[1], structure=first[2], default_diagram=first[3],
                           labels=[[int(row[1]), row[2]] for row in frame_labels])
    port_lines, _, field_lines = header[len("**接口**\n\n"):].partition("\n\n有序字段\n\n")
    try:
        for line in port_lines.splitlines():
            match = re.match(r"^- (输入|输出)(?:槽 (\d+)|仅面板) ", line)
            if not match:
                return None
            name, suffix = read_code_span(line[match.end():])
            if not suffix.startswith("，类型 "):
                return None
            kind, suffix = read_code_span(suffix[len("，类型 "):])
            port = [match[1], int(match[2]) if match[2] is not None else None, name, kind]
            if suffix.startswith("，原面板标签 "):
                label, suffix = read_code_span(suffix[len("，原面板标签 "):])
                labels.append([name, label])
            rule = re.match(r"，接线(必接|推荐|可选)(?=，入口缺省 |$)", suffix)
            if rule:
                suffix = suffix[rule.end():]
            if suffix:
                if not suffix.startswith("，入口缺省 "):
                    return None
                raw, suffix = read_code_span(suffix[len("，入口缺省 "):])
                if suffix:
                    return None
                port.append(json.loads(raw))
            if rule:
                port.append({"接线": rule[1]})
            ports.append(port)
        for line in field_lines.splitlines():
            if line.startswith("- "):
                fields.append(line[2:])
            else:
                note = re.fullmatch(r"第 ([\d、]+) 项的嵌套类型按模型返回的字段路径和类型引用展开。", line)
                if not note or expanded:
                    return None
                expanded = [int(x) for x in note[1].split("、")]
        statement_text, sep, footer = logic.partition("\n\n")
        if not sep or footer != "模型给出的端子、语句顺序、分支作用域和每个返回端子的表达式已与本 VI 的完整保存图逻辑逐项比对。":
            return None
        for line in statement_text.splitlines():
            match = re.fullmatch(r"( *)- ([^ ]+)(?: (.*))?", line)
            if not match or len(match[1]) % 4:
                return None
            op = captions[match[2]]
            tail = match[3] or ""
            target, value = "", ""
            if op in ("set", "for", "append", "extend", "write"):
                target, tail = read_code_span(tail)
                if not tail.startswith(" ← "):
                    return None
                value, tail = read_code_span(tail[len(" ← "):])
            elif op in ("if", "while", "effect"):
                value, tail = read_code_span(tail)
            if tail:
                return None
            steps.append([len(match[1]) // 4, op, target, value])
    except (KeyError, ValueError, RecursionError):
        return None
    result = dict(ports=ports, steps=steps)
    if case_frames:
        result["case_frames"] = case_frames
    if has_unused:
        result["unused_connections"] = [s[2:] for s in notes]
    if labels:
        result["panel_labels"] = labels
    if fields:
        result["fields"] = fields
    if expanded:
        result["expanded_fields"] = expanded
    return result


def visible_selector(text, table):
    header = [table.selector] + ([table.flag] if table.flag else []) + table.outputs
    lines = [line.strip().strip("|").split("|") for line in text.splitlines() if line.startswith("|")]
    if len(lines) < 3 or [v.strip() for v in lines[0]] != header or any(v.strip() != "---" for v in lines[1]):
        return None
    cases = {}
    for row in lines[2:]:
        cells = [v.strip() for v in row]
        if len(cells) != len(header):
            return None
        key = "default" if cells[0] == "其余所有值" else cells[0]
        outputs = cells[2:] if table.flag else cells[1:]
        if any(not re.fullmatch(r"-?\d+", v) for v in outputs):
            return None
        flag = cells[1] if table.flag else ""
        if table.flag and flag not in ("True", "False"):
            return None
        flags = cases.setdefault(key, {})
        if flag in flags:
            return None
        flags[flag] = [int(v) for v in outputs]
    expected = ["False", "True"] if table.flag else [""]
    if any(set(vals) != set(expected) for vals in cases.values()):
        return None
    return {key: [vals[f] for f in expected] for key, vals in cases.items()}


def reconstructed_body(rows, outputs):
    """Inverse of the answer notation. Compile it to an AST independently of the runtime matcher."""
    lines = []
    writes = []
    for depth, op, target, rhs in rows:
        if type(depth) is not int or depth < 0 or depth > 80:
            return None
        if op == "write":
            if depth or len(writes) >= len(outputs) or target != outputs[len(writes)]:
                return None
            writes.append(rhs)
            continue
        if writes:
            return None
        if op == "effect":
            line = rhs
        elif op == "set":
            line = target + " = " + rhs
        elif op in ("append", "extend"):
            line = "{}.{}({})".format(target, op, rhs)
        elif op in ("if", "while"):
            line = op + " " + rhs + ":"
        elif op == "for":
            line = "for " + target + " in " + rhs + ":"
        elif op in ("pass", "break", "else"):
            line = op + (":" if op == "else" else "")
        else:
            return None
        lines.append("    " * (depth + 1) + line)
    if len(writes) != len(outputs):
        return None
    lines.append("    return " + ", ".join("(" + v + ")" for v in writes))
    return ast.parse("def verified():\n" + "\n".join(lines)).body[0].body


def literal_match_value(text, pattern, position):
    if (not isinstance(pattern, tuple) or len(pattern) != 1 or pattern[0][0] != "literal"
            or not re.fullmatch(r"[A-Za-z0-9()_-]", pattern[0][1]) or position not in range(4)):
        raise ValueError("outside single-literal Match Pattern domain")
    return (("first_literal_match", ("before", "match", "after", "offset")[position], pattern[0][1], text),)


def native_string_outputs(root, pins, types=None, trace=None):
    """Independent symbolic traversal of saved String, Concatenate Strings and single Build Array nodes."""
    diagram = root.find("root")
    if diagram is None or sum(n.get("class") == "diag" for n in root.iter()) != 1:
        return None
    index = {n.get("uid"): n for n in diagram.iter() if n.get("uid") and n.get("class")}
    known = {}
    for p in pins:
        if p["direction"] == "input":
            if p["type"]["kind"] != "String":
                return None
            known[p["uid"].split("::")[-1]] = (("input", p["name"]),)
    wires = {}
    for signal in diagram.findall("signalList/*"):
        terms = [t.get("uid") for t in signal.findall("termList/*")]
        if len(terms) < 2 or any(t in wires for t in terms[1:]):
            return None
        wires.update({t: terms[0] for t in terms[1:]})
    operations = []
    match_nodes, graph_nodes, dependencies, constants = {}, {}, {}, set()
    for ref in diagram.findall("nodeList/*"):
        node = index.get(ref.get("uid"))
        if node is None:
            return None
        terms = node.findall("termList/*")
        if node.get("class") == "sRN":
            for term in terms:
                constant = term.find("dco")
                if constant is None or constant.get("class") != "bDConstDCO":
                    continue
                if constant.find('ddo[@class="stdString"]') is None:
                    if (constant.find('ddo[@class="typeDef"]') is None or
                            (types or {}).get(term.get("uid"), {}).get("kind") != "String"):
                        return None
                data = bytes.fromhex(constant.findtext("ConstValue", ""))
                if len(data) < 4 or int.from_bytes(data[:4], "big") != len(data) - 4 or not data[4:].isascii():
                    return None
                known[term.get("uid")] = (("literal", data[4:].decode("ascii")),)
                constants.add(term.get("uid"))
        elif node.get("class") in ("concat", "aBuild") and len(terms) >= 2:
            if node.get("class") == "aBuild" and len(terms) != 2:
                return None
            operations.append((node.get("class"), [t.get("uid") for t in terms]))
            graph_nodes[terms[0].get("uid")] = node.get("uid")
        elif node.get("class") == "prim" and node.findtext("primResID") == "1535":
            ids = [t.get("uid") for t in terms]
            if (len(ids) != 7 or ids[2] in wires or
                    [int(t.findtext("dco/parmIndex", "0")) for t in terms] != list(range(7)) or
                    [bool(int(t.findtext("dco/objFlags", "0")) & 1) for t in terms] != [False] * 3 + [True] * 4):
                return None
            for position, uid in enumerate(ids):
                typ = (types or {}).get(uid, {})
                if position in (2, 6):
                    if typ.get("numeric_format", {}).get("encoding") != "NumInt32":
                        return None
                elif typ.get("kind") != "String":
                    return None
            operations.append(("match", ids))
            match_nodes[ids[0]] = node.get("uid")
        else:
            return None
    while operations:
        pending = []
        for op, terms in operations:
            inputs = terms[:2] if op == "match" else terms[1:]
            if any(wires.get(t) not in known for t in inputs):
                pending.append((op, terms))
                continue
            values = [known[wires[t]] for t in inputs]
            if any(isinstance(v, list) for v in values):
                return None
            if op == "match":
                for position, uid in enumerate(terms[3:]):
                    try:
                        known[uid] = literal_match_value(values[0], values[1], position)
                    except ValueError:
                        return None
                    dependencies[uid] = (inputs, match_nodes[terms[0]])
            else:
                known[terms[0]] = sum(values, ()) if op == "concat" else values
                dependencies[terms[0]] = (inputs, graph_nodes[terms[0]])
        if len(pending) == len(operations):
            return None
        operations = pending
    result, sinks = {}, []
    for pin in pins:
        if pin["direction"] == "output":
            target = pin["uid"].split("::")[-1]
            if wires.get(target) not in known:
                return None
            result[(pin["name"], pin["slot"])] = known[wires[target]]
            sinks.append(target)
    used_sinks, used_nodes, used_constants = set(), set(), set()
    while sinks:
        sink = sinks.pop()
        if sink in used_sinks:
            continue
        used_sinks.add(sink)
        source = wires[sink]
        if source in constants:
            used_constants.add(source)
        inputs, owner = dependencies.get(source, ([], None))
        sinks.extend(inputs)
        if owner is not None:
            used_nodes.add(owner)
    if used_sinks != set(wires) or used_nodes != set(match_nodes.values()) | set(graph_nodes.values()):
        return None
    if trace is not None:
        trace.update(匹配原语=sorted(set(match_nodes.values())), 图形运算节点=sorted(set(graph_nodes.values())),
                     常量端=sorted(used_constants), 接线汇端=sorted(used_sinks))
    return result or None


def answer_string_outputs(answer):
    values = {p[2]: (("input", p[2]),) for p in answer["ports"] if p[0] == "输入"}
    slots = {p[2]: p[1] for p in answer["ports"] if p[0] == "输出"}
    def read(node):
        if isinstance(node, ast.Name):
            return values[node.id]
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return (("literal", node.value),)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return read(node.left) + read(node.right)
        if isinstance(node, ast.List):
            return [read(item) for item in node.elts]
        if isinstance(node, ast.Subscript):
            call = node.value
            index = node.slice.value if isinstance(node.slice, ast.Index) else node.slice
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "_match_pattern"
                    and len(call.args) == 3 and not call.keywords and isinstance(call.args[2], ast.Constant)
                    and type(call.args[2].value) is int and call.args[2].value == 0
                    and isinstance(index, ast.Constant) and type(index.value) is int):
                return literal_match_value(read(call.args[0]), read(call.args[1]), index.value)
        if (isinstance(node, ast.Call) and not node.keywords and len(node.args) == 1
                and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and (node.func.value.id, node.func.attr) == ("_front", "concatenate")):
            return sum(read(node.args[0]), [])
        raise ValueError("outside string domain")
    result = {}
    for depth, op, target, rhs in answer["steps"]:
        if depth or op not in ("set", "write", "effect"):
            return None
        value = read(expression(rhs))
        if op == "effect":
            if not (isinstance(value, tuple) and value and value[0][0] == "first_literal_match"):
                return None
            continue
        if op == "write":
            result[target, slots[target]] = value
        else:
            values[target] = value
    return result


def native_bundle_fields(node, types, sources):
    from lv_trans._vendor.lvkit.codegen.ast_utils import to_var_name
    terms = node.findall("termList/*")
    if len(terms) < 3:
        return None
    dest, base = terms[:2]
    agg = node.find("dcoAgg")
    if (agg is None or any(t.find("dco") is None or t.find("dco").get("uid") != agg.get("uid") for t in (dest, base))
            or not int(dest.findtext("dco/objFlags", "0")) & 1):
        return None
    kind = types.get(dest.get("uid"), {})
    if kind.get("kind") != "Cluster" or kind != types.get(sources.get(base.get("uid"))):
        return None
    fields = kind.get("fields", [])
    if (any(t.find("dco") is None for t in terms[2:]) or
            [r.get("uid") for r in node.findall("dcoList/*")] != [t.find("dco").get("uid") for t in terms[2:]]):
        return None
    if len(fields) != len(terms) - 2:
        return None
    positions, keys = [], []
    for term in terms[2:]:
        idx = int(term.findtext("dco/i", "0"))
        if idx not in range(len(fields)) or idx in positions or int(term.findtext("dco/objFlags", "0")) & 1:
            return None
        detail = fields[idx]["type"]
        if detail != types.get(term.get("uid")) or detail != types.get(sources.get(term.get("uid"))):
            return None
        positions.append(idx)
        keys.append(to_var_name(fields[idx]["name"]))
    if len(set(keys)) != len(keys):
        return None
    return list(zip(positions, keys))


def empty_record_defaults(detail, data):
    """Read each variable-width field's zero length prefix in declaration order."""
    defaults = []
    for field in detail.get("fields", []):
        typ = field["type"]
        if typ["kind"] == "String":
            defaults.append("")
        elif typ["kind"] == "Array" and typ.get("rank") == 1:
            defaults.append([])
        else:
            return None
    payload = "00000000" * len(defaults)
    if not defaults or data not in (payload, payload + "00"):
        return None
    return defaults


def native_array_outputs(root, pins, types, trace=None):
    """Derive straight-line array results, including a fully wired Bundle by Name feeding a singleton record array."""
    diagram = root.find("root")
    if diagram is None or sum(n.get("class") == "diag" for n in root.iter()) != 1:
        return None

    def scalar(detail):
        return (detail.get("numeric_format") or {}).get("encoding") == "NumInt32"

    def is_array(detail):
        return detail.get("kind") == "Array" and detail.get("rank") == 1 and (scalar(detail.get("element_type") or {})
                or records and (detail.get("element_type") or {}).get("kind") == "Cluster")

    records = any(n.get("class") == "nMux" for n in diagram.iter())
    if records and trace is None:
        trace = {}
    bundles = {}
    known = {}
    for p in pins:
        typ = p["type"]
        if not scalar(typ) and not is_array(typ) and not (records and typ.get("kind") == "String" and p["direction"] == "input"):
            return None
        if p["direction"] == "input":
            atom = ("input", p["name"])
            known[p["uid"].split("::")[-1]] = ("seq", atom) if is_array(typ) else atom
    nodes = {n.get("uid"): n for n in diagram.iter() if n.get("class") and n.get("uid")}
    wires = {}
    wire_ids, operations, constants = {}, {}, set()
    for w in diagram.findall("signalList/*"):
        terms = [t.get("uid") for t in w.findall("termList/*")]
        if len(terms) < 2 or any(t in wires for t in terms[1:]):
            return None
        wires.update({t: terms[0] for t in terms[1:]})
        wire_ids.update({t: w.get("uid") for t in terms[1:]})
    pending = []
    for ref in diagram.findall("nodeList/*"):
        n = nodes.get(ref.get("uid"))
        if n is None:
            return None
        terms = n.findall("termList/*")
        if n.get("class") == "sRN":
            for t in terms:
                value = t.findtext("dco/ConstValue")
                if value is not None:
                    uid, detail = t.get("uid"), types.get(t.get("uid"), {})
                    if scalar(detail) and re.fullmatch(r"[0-9A-Fa-f]{8}", value):
                        known[uid] = ("int", int.from_bytes(bytes.fromhex(value), "big", signed=True))
                    elif records and is_array(detail) and value in ("00000000", "0000000000"):
                        known[uid] = ("seq",)
                    elif records and detail.get("kind") == "Cluster" and t.find("dco").get("class") == "bDConstDCO":
                        defaults = empty_record_defaults(detail, value)
                        if defaults is None:
                            return None
                        known[uid] = ("base_record", defaults)
                    else:
                        return None
                    constants.add(t.get("uid"))
            continue
        op = n.findtext("primResID") if n.get("class") == "prim" else n.get("class")
        if (op not in ("aBuild", "23063", "1516", "nMux") or len(terms) < 2
                or op == "23063" and len(terms) != 2 or op == "1516" and len(terms) != 4):
            return None
        dest = terms[0].get("uid")
        if op in ("aBuild", "1516") and not is_array(types.get(dest, {})):
            return None
        if op == "nMux":
            bundles[dest] = native_bundle_fields(n, types, wires)
            if not bundles[dest]:
                return None
        if records and op in ("1516", "23063"):
            if ([int(t.findtext("dco/parmIndex", "0")) for t in terms] != list(range(len(terms)))
                    or [bool(int(t.findtext("dco/objFlags", "0")) & 1) for t in terms] != [True] + [False] * (len(terms) - 1)):
                return None
        if records and op == "aBuild":
            elem = types.get(dest, {}).get("element_type")
            if len(terms) != 2 or not elem or types.get(wires.get(terms[1].get("uid"))) != elem:
                return None
        pending.append((dest, op, [wires.get(t.get("uid")) for t in terms[1:]]))
        operations[dest] = (n.get("uid"), [t.get("uid") for t in terms[1:]])
    if not pending:
        return None
    while pending:
        later = []
        for dest, op, args in pending:
            if any(a not in known for a in args):
                later.append((dest, op, args))
                continue
            values = [known[a] for a in args]
            if op == "aBuild":
                elements = []
                for v in values:
                    elements.extend(v[1:] if v[0] == "seq" else [v])
                known[dest] = ("seq", *elements)
            elif op == "nMux":
                if values[0][0] != "base_record":
                    return None
                ordered = sorted((i, name, value) for (i, name), value in zip(bundles[dest], values[1:]))
                known[dest] = ("record", tuple((name, value) for _, name, value in ordered), values[0][1])
            elif op == "23063":
                if values[0][0] != "seq":
                    return None
                known[dest] = ("empty", values[0])
            else:
                # Native Select has terminal order output, false, selector, true.
                if values[1][0] != "empty" or values[0][0] != "seq" or values[2][0] != "seq":
                    return None
                known[dest] = ("if", values[1], values[2], values[0])
        if len(later) == len(pending):
            return None
        pending = later
    out = {}
    for pin in pins:
        if pin["direction"] == "output":
            uid = wires.get(pin["uid"].split("::")[-1])
            if uid not in known:
                return None
            out[pin["name"], pin["slot"]] = known[uid]
    if trace is not None:
        pending_sinks = [pin["uid"].rsplit("::", 1)[-1] for pin in pins if pin["direction"] == "output"]
        seen = set()
        trace.update(wires=set(), nodes=set(), constants=set())
        while pending_sinks:
            sink = pending_sinks.pop()
            if sink in seen:
                continue
            seen.add(sink)
            trace["wires"].add(wire_ids[sink])
            source = wires[sink]
            if source in constants:
                trace["constants"].add(source)
            if source in operations:
                node, inputs = operations[source]
                trace["nodes"].add(node)
                pending_sinks.extend(inputs)
        if records:
            if seen != set(wires) or any(node not in trace["nodes"] for node, _ in operations.values()):
                return None
            trace["bundles"] = bundles
    return out or None


def read_answer_bundle(node, read):
    if len(node.args) != 2 or node.keywords or not isinstance(node.args[1], ast.List):
        raise ValueError("invalid bundle updates")
    base = node.args[0]
    if not (isinstance(base, ast.Call) and isinstance(base.func, ast.Attribute)
            and isinstance(base.func.value, ast.Name) and base.func.value.id == "_front"
            and base.func.attr == "make_cluster" and len(base.args) == 2 and not base.keywords):
        raise ValueError("outside constant-base bundle domain")
    names = ast.literal_eval(base.args[1])
    defaults = ast.literal_eval(base.args[0])
    if not isinstance(names, list) or not isinstance(defaults, list) or len(names) != len(defaults):
        raise ValueError("invalid bundle base")
    updated = {}
    for pair in node.args[1].elts:
        if not isinstance(pair, ast.Tuple) or len(pair.elts) != 2:
            raise ValueError("invalid bundle update")
        path = ast.literal_eval(pair.elts[0])
        if not (isinstance(path, list) and len(path) == 1 and isinstance(path[0], tuple) and len(path[0]) == 2):
            raise ValueError("outside direct field domain")
        index, name = path[0]
        if type(index) is not int or index not in range(len(names)) or names[index] != name or index in updated:
            raise ValueError("invalid bundle field identity")
        updated[index] = (name, read(pair.elts[1]))
    if len(updated) != len(names):
        raise ValueError("bundle does not overwrite all fields")
    return ("record", tuple(updated[i] for i in range(len(names))), defaults)


def answer_array_outputs(answer, bindings=None):
    env = {}
    slots = {}
    for direction, slot, name, typ, *default in answer["ports"]:
        if direction == "输入":
            env[name] = ("seq", ("input", name)) if typ.startswith("Array[1D]<") else ("input", name)
        else:
            slots[name] = slot

    if bindings:
        env.update(bindings)

    def read(node):
        if isinstance(node, ast.Name):
            return env[node.id]
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return ("int", node.value)
        if isinstance(node, ast.List):
            return ("seq", *(read(v) for v in node.elts))
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or) and len(node.values) == 2:
            first, fallback = map(read, node.values)
            if first[0] == "seq" and fallback == ("seq",):
                return first
        if (isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq)
                and isinstance(node.left, ast.Call) and isinstance(node.left.func, ast.Name)
                and node.left.func.id == "len" and len(node.left.args) == 1 and not node.left.keywords
                and read(node.comparators[0]) == ("int", 0)):
            return ("empty", read(node.left.args[0]))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "_front"
                and node.func.attr == "concatenate" and not node.keywords and len(node.args) == 1
                and isinstance(node.args[0], ast.List)):
            parts = [read(v) for v in node.args[0].elts]
            if all(v[0] == "seq" for v in parts):
                return ("seq", *(entry for part in parts for entry in part[1:]))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "replace_fields"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "_front"):
            return read_answer_bundle(node, read)
        if isinstance(node, ast.IfExp):
            return ("if", read(node.test), read(node.body), read(node.orelse))
        raise ValueError("unsupported I32 array expression")

    result = {}
    for depth, op, target, text in answer["steps"]:
        if depth or op not in ("write", "set"):
            return None
        value = read(expression(text))
        if op == "write":
            result[target, slots[target]] = value
        else:
            env[target] = value
    return result


def i32_sequence_type(detail):
    if detail.get("numeric_format", {}).get("encoding") == "NumInt32":
        return "i32"
    if detail.get("kind") == "Boolean":
        return "bool"
    if detail.get("kind") == "Array" and detail.get("rank") == 1:
        element = detail.get("element_type") or {}
        if element.get("numeric_format", {}).get("encoding") == "NumInt32":
            return "array"
    return None


def array_writer_loop(loop, outer, inner, nodes, kinds, incoming, values):
    if (loop.find("srDCOList/*") is not None or loop.find("ConditionDCOList/*") is not None
            or loop.findtext("ParForNumStaticWorkers", "00") != "00"):
        return None
    counter = loop.find("loopIndexDCO")
    if counter is None or counter.get("class") != "lCnt" or len(counter.findall("termList/*")) != 1:
        return None
    index = counter.find("termList/*").get("uid")
    if kinds.get(index) != "i32":
        return None
    inputs, outputs, arrays = {}, {}, []
    limit = loop.find("loopLimitDCO")
    if limit is None:
        return None
    unwired_limit = False
    for term in loop.findall("termList/*"):
        ref = term.find("dco")
        dco = nodes.get(ref.get("uid")) if ref is not None else None
        if dco is None:
            return None
        ends = [t.get("uid") for t in dco.findall("termList/*")]
        if len(ends) != 2 or ends[-1] != term.get("uid"):
            return None
        inside, outside = ends
        if dco.get("class") == "lMax":
            if outside in incoming or limit.get("uid") != dco.get("uid"):
                return None
            unwired_limit = True
            continue
        if dco.get("class") != "lpTun":
            return None
        mode = dco.findtext("TunnelType", "00")
        if int(dco.findtext("objFlags", "0")) & 1:
            if mode != "02" or kinds.get(inside) != "array" or kinds.get(outside) != "array":
                return None
            outputs[outside] = inside
        else:
            edge = incoming.get(outside)
            if not edge or edge[2] != outer or edge[0] not in values:
                return None
            atom = values[edge[0]]
            if mode == "01" and kinds.get(outside) == "array" and kinds.get(inside) == "i32":
                array = atom[1][1]
                arrays.append((array, inside, dco.get("uid")))
                atom = ("element", array)
            elif mode != "00" or kinds.get(inside) != kinds.get(outside):
                return None
            inputs[inside] = (outside, atom)
    if not unwired_limit or len(arrays) != 1 or len(outputs) != 1:
        return None
    array, element, owner = arrays[0]
    indexed = [[wire, element, sink] for sink, (source, wire, scope) in incoming.items() if source == element and scope == inner]
    return dict(array=array, index=index, inputs=inputs, outputs=outputs, node=loop.get("uid"),
                element_owner=owner, indexed_edges=sorted(indexed))


def empty_array_field_names(source, target):
    """Return label-only changes in identical element layouts on a proven zero-length array."""
    if not isinstance(source, dict) or not isinstance(target, dict) or source.get("kind") != "Array":
        return None
    found = []
    def compare(a, b, path):
        keys = ("fields", "element_type")
        if {k: v for k, v in a.items() if k not in keys} != {k: v for k, v in b.items() if k not in keys}:
            return False
        left, right = a.get("fields", []), b.get("fields", [])
        if len(left) != len(right):
            return False
        for i, (x, y) in enumerate(zip(left, right)):
            if x["name"] != y["name"]:
                found.append(dict(path=path + [i], source=x["name"], target=y["name"]))
            if not compare(x["type"], y["type"], path + [i]):
                return False
        x, y = a.get("element_type"), b.get("element_type")
        return compare(x, y, path + ["元素"]) if x is not None and y is not None else x is y
    return found if compare(source, target, []) else None


def literal_string_array(data):
    """Decode the count and each length in a saved 1-D array of printable ASCII strings."""
    if len(data) < 4:
        return None
    pos = 4
    count = int.from_bytes(data[:4], "big")
    if count > (len(data) - pos) // 4:
        return None
    values = []
    for _ in range(count):
        if pos + 4 > len(data):
            return None
        length = int.from_bytes(data[pos:pos + 4], "big")
        pos += 4
        value = data[pos:pos + length]
        if len(value) != length or not re.fullmatch(rb"[ -~]*", value):
            return None
        values.append(value.decode("ascii"))
        pos += length
    return values if pos == len(data) else None


def native_json_array_case(root, pins, table):
    """Trace a U16 Case with literal arrays to its array and JSON indicators."""
    defs = {n.get("uid"): n for n in root.iter() if n.get("uid") and n.get("class")}
    top = root.find("root")
    nodes = [defs[n.get("uid")] for n in top.findall("nodeList/*")]
    if sorted(n.get("class") for n in nodes) != ["prim", "sRN", "select"]:
        return None
    case = next(n for n in nodes if n.get("class") == "select")
    primitive = next(n for n in nodes if n.get("class") == "prim")
    if primitive.findtext("primResID") != "24201" or len(pins) != 3:
        return None
    def ends(n):
        return [t.get("uid") for t in n.findall("termList/*")]
    def signals(n):
        return {w.get("uid"): ends(w) for w in n.findall("signalList/*")}
    flat, lookup, shift = table
    def string_array(term):
        ref = re.fullmatch(r"TypeID\((\d+)\)", term.findtext("dco/typeDesc", ""))
        if not ref:
            return False
        desc = flat[lookup[shift + int(ref[1]) - 1]]
        elem = desc.find("TypeDesc")
        return (desc.get("Type") == "Array" and len(desc.findall("Dimension")) == 1 and elem is not None
                and elem.get("TypeID") is not None and flat[int(elem.get("TypeID"))].get("Type") == "String")

    selector = case.find("termList/*/dco[@class='caseSel']")
    tunnel = case.find("termList/*/dco[@class='selTun']")
    sides = case.findall("diagramList/*")
    if selector is None or tunnel is None or len(case.findall("termList/*")) != 2 or not sides:
        return None
    if any(len(ends(dco)) != len(sides) + 1 for dco in (tunnel, selector)):
        return None
    prim = {t.findtext("dco/parmIndex", "0"): t for t in primitive.findall("termList/*")}
    if "0" not in prim or "8" not in prim or not string_array(prim["0"]):
        return None
    by_type = {(p["direction"], p["type"]["kind"]): p for p in pins}
    inp = next((p for p in pins if p["direction"] == "input"), None)
    arr, text = by_type.get(("output", "Array")), by_type.get(("output", "String"))
    if (not inp or not arr or not text or inp["type"].get("numeric_format", {}).get("encoding") != "NumUInt16"
            or arr["type"].get("rank") != 1 or arr["type"]["element_type"]["kind"] != "String"):
        return None
    uid = lambda p: p["uid"].rsplit("::", 1)[-1]
    wires = signals(top)
    expected = [[uid(inp), ends(selector)[-1]], [ends(tunnel)[-1], uid(arr), prim["0"].get("uid")],
                [prim["8"].get("uid"), uid(text)]]
    if sorted((v[0], sorted(v[1:])) for v in wires.values()) != sorted((v[0], sorted(v[1:])) for v in expected):
        return None
    cells = {}
    constants = {}
    for j, side in enumerate(sides):
        refs = side.findall("nodeList/*")
        branch = signals(side)
        if len(refs) != 1 or defs[refs[0].get("uid")].get("class") != "sRN" or len(branch) != 1:
            return None
        edge = next(iter(branch.values()))
        if len(edge) != 2 or edge[1] != ends(tunnel)[j] or edge[0] not in defs:
            return None
        source = defs[edge[0]]
        data = source.findtext("dco[@class='bDConstDCO']/ConstValue")
        if data is None or not string_array(source):
            return None
        values = literal_string_array(bytes.fromhex(data))
        if values is None:
            return None
        cells[side.get("uid")] = values
        constants[edge[0]] = side.get("uid")
        wires.update(branch)
    labels = []
    for r in case.findall("SelectRangeArray32/*"):
        start = int(r.findtext("start", "0"))
        index = int(r.findtext("diagramIdx", "0"))
        if (int(r.findtext("end", "0")) != start or not 0 <= start < 65536 or not 0 <= index < len(sides)
                or any(int(r.findtext(k, "0")) for k in ("startRangeType", "endRangeType"))):
            return None
        labels.append([start, sides[index].get("uid")])
    default = int(case.findtext("SelectDefaultCase", "0"), 16)
    if not 0 <= default < len(sides) or len({v for v, _ in labels}) != len(labels):
        return None
    frames = dict(selector=inp["name"], structure=case.get("uid"), default_diagram=sides[default].get("uid"), labels=labels)
    if set(cells) != {row[1] for row in labels} | {frames["default_diagram"]}:
        return None
    return dict(frames=frames, cells=cells, selector=selector.get("uid"), primitive=primitive.get("uid"),
                constants=constants, wires=wires, array=arr["name"], json=text["name"])


def native_json_program(source, native):
    if not native:
        return source
    # Replace only a former I32 intrinsic bound to the proven string-array wire and source node.
    pattern = r"_lv_flatten_i32_json\((" + re.escape(native["array"]) + r"), ('(?:[^'\\]|\\.)*')\)"
    def typed_call(match):
        identity = ast.literal_eval(match[2])
        return ("_front.flatten_string_array_json(" + match[1] + ")"
                if identity.endswith("::" + native["primitive"]) else match[0])
    return re.sub(pattern, typed_call, source)


def answer_json_array_case(candidate, evidence):
    if not evidence or candidate.get("case_frames") != evidence["frames"]:
        return False
    frames = evidence["frames"]
    array, selector = evidence["array"], frames["selector"]
    rows = candidate["steps"]
    if len(rows) < 8 or rows[0] != [0, "set", array, "[]"] or rows[1][:2] != [0, "set"] or rows[1][3] != selector:
        return False
    alias = rows[1][2]
    outputs = rows[-3:]
    if (not alias.isidentifier() or alias in (array, selector) or outputs[0][:2] != [0, "set"]
            or outputs[0][3] != "_front.flatten_string_array_json({})".format(array)
            or outputs[0][2] == array or outputs[1:] != [[0, "write", array, array], [0, "write", evidence["json"], outputs[0][2]]]):
        return False
    pos, depth, matched = 2, 0, {}
    default = None
    while pos < len(rows) - 3:
        test, write = rows[pos:pos + 2]
        if test[:3] != [depth, "if", ""] or write[:3] != [depth + 1, "set", array]:
            return False
        try:
            value = ast.literal_eval(write[3])
        except (SyntaxError, ValueError, TypeError):
            return False
        if not isinstance(value, list) or not all(type(x) is str for x in value):
            return False
        pos += 2
        if test[3] == "True":
            default = value
            break
        test_expr = re.fullmatch(re.escape(alias) + r" == (\d+)", test[3])
        if not test_expr or int(test_expr[1]) in matched or rows[pos] != [depth, "else", "", ""]:
            return False
        matched[int(test_expr[1])] = value
        depth += 1
        pos += 1
    if default is None or pos != len(rows) - 3:
        return False
    mapping = dict(frames["labels"])
    if not set(matched) <= set(mapping):
        return False
    return all(matched.get(value, default) == evidence["cells"][mapping.get(value, frames["default_diagram"])]
               for value in range(65536))


def native_string_pair_search(root, pins):
    """Recover a stop-on-first-match For Loop from its original wires and tunnel modes."""
    from lv_trans._vendor.lvkit.codegen.ast_utils import to_var_name

    port_types = [(p["direction"], p["type"]["kind"]) for p in pins]
    if port_types != [("input", "Array"), ("input", "String"), ("output", "String"), ("output", "Boolean")]:
        return None
    array = pins[0]["type"]
    if array.get("rank") != 1 or (array.get("element_type") or {}).get("kind") != "Cluster":
        return None
    nodes = {n.get("uid"): n for n in root.iter() if n.get("class") and n.get("uid")}
    def ends(n):
        return [t.get("uid") for t in n.findall("termList/*")]
    def members(d):
        return [nodes[n.get("uid")] for n in d.findall("nodeList/*")]
    def wires(d):
        return {w.get("uid"): ends(w) for w in d.findall("signalList/*")}
    outer = root.find("root")
    if outer is None or sorted(n.get("class") for n in members(outer)) != ["forLoop", "sRN"]:
        return None
    loop = next(n for n in members(outer) if n.get("class") == "forLoop")
    diagrams = loop.findall("diagramList/*")
    stop = loop.find("loopTestDCO[@class='lTst']")
    if (len(diagrams) != 1 or stop is None or len(ends(stop)) != 1
            or not int(stop.findtext("objFlags", "0")) & 0x10000):
        return None
    inner = nodes[diagrams[0].get("uid")]
    children = members(inner)
    if sorted(n.get("class") for n in children) != ["aIndx", "nMux", "prim", "sRN"]:
        return None
    by_kind = {n.get("class"): n for n in children}
    field, index, equal = (by_kind[k] for k in ("nMux", "aIndx", "prim"))
    read, access, compare = ends(field), ends(index), ends(equal)
    if (len(read) != 2 or len(access) != 5 or len(compare) != 3 or equal.findtext("primResID") != "1102"
            or [t.findtext("dco/parmIndex", "0") for t in equal.findall("termList/*")] != ["0", "1", "2"]):
        return None
    field_terms = field.findall("termList/*/dco")
    if len(field_terms) != 2 or field.find("dcoAgg") is None or field.find("dcoAgg").get("uid") != field_terms[0].get("uid"):
        return None
    position = int(field_terms[1].findtext("i", "0"))
    fields = array["element_type"]["fields"]
    if not 0 <= position < len(fields):
        return None
    selected = fields[position]["type"]
    if (selected.get("kind"), selected.get("rank"), (selected.get("element_type") or {}).get("kind")) != ("Array", 1, "String"):
        return None
    terms = index.findall("termList/*/dco")
    if (len(terms) != 5 or [int(t.findtext("objFlags", "0")) & 1 for t in terms] != [0, 1, 0, 1, 0]
            or index.find("srcDCO") is None or index.find("dcoAgg") is None
            or index.find("srcDCO").get("uid") != terms[0].get("uid")
            or index.find("dcoAgg").get("uid") != terms[1].get("uid")
            or [n.get("uid") for n in index.findall("dcoList/*")] != [t.get("uid") for t in terms[2:]]):
        return None
    left, right = wires(outer), wires(inner)
    tunnels = [nodes[t.get("uid")] for t in loop.findall("tunnelList/*")]
    if len(left) != 4 or len(tunnels) != 4 or not all(t.get("class") == "lpTun" and len(ends(t)) == 2 for t in tunnels):
        return None
    inner_ports = []
    for i, pin in enumerate(pins):
        uid = pin["uid"].rsplit("::", 1)[-1]
        matches = [t for t in tunnels if ([uid, ends(t)[1]] if i < 2 else [ends(t)[1], uid]) in left.values()]
        if len(matches) != 1 or matches[0].findtext("TunnelType", "00") != ("01" if i == 0 else "00"):
            return None
        inner_ports.append(ends(matches[0])[0])
    records, key, text_out, flag_out = inner_ports
    expected = [[records, read[0]], [read[1], access[0]], [access[1], text_out], [key, compare[1]],
                [access[3], compare[2]], [compare[0], ends(stop)[0], flag_out]]
    if sorted(right.values()) != sorted(expected):
        return None
    return dict(wires=list(left) + list(right), operations=[n.get("uid") for n in (loop, field, index, equal)],
                field=to_var_name(fields[position]["name"]), position=position, field_terminal=read[1],
                names=[p["name"] for p in pins])


def answer_string_pair_search(seen, proof):
    if not seen:
        return False
    records, key, text, flag = proof["names"]
    item = records + "_item"
    value = "value_" + proof["field_terminal"]
    steps = [[0, "set", records, records + " or []"], [0, "set", flag, "False"], [0, "set", text, "''"],
             [0, "for", "(i, " + item + ")", "enumerate(" + records + ")"],
             [1, "set", value, "_front.field({}, {}, {!r})".format(item, proof["position"], proof["field"])],
             [1, "set", "indexed_array", value], [1, "set", "array_index_0", "0"],
             [1, "set", text, "_lv.index_array(indexed_array, array_index_0, '')"],
             [1, "set", "array_index_1", "array_index_0 + 1"],
             [1, "set", "element_1", "_lv.index_array(indexed_array, array_index_1, '')"],
             [1, "set", flag, key + " == element_1"], [1, "if", "", flag], [2, "break", "", ""],
             [0, "write", text, text], [0, "write", flag, flag]]
    return seen["steps"] == steps


def native_filter_nonempty_field(root, pins, types):
    """Read a For/Case record filter, including its initialized, paired shift register."""
    from lv_trans._vendor.lvkit.codegen.ast_utils import to_var_name

    nodes = {n.get("uid"): n for n in root.iter() if n.get("uid") and n.get("class")}
    def named(area):
        return {nodes[n.get("uid")].get("class"): nodes[n.get("uid")] for n in area.findall("nodeList/*")}
    def ends(node):
        return [t.get("uid") for t in node.findall("termList/*")]
    def signals(diagram):
        return {w.get("uid"): ends(w) for w in diagram.findall("signalList/*")}

    outer = root.find("root")
    if outer is None or len(pins) != 2 or len(outer.findall("nodeList/*")) != 2:
        return None
    top = named(outer)
    if set(top) != {"sRN", "forLoop"} or len(top["forLoop"].findall("diagramList/*")) != 1:
        return None
    inputs = [p for p in pins if p["direction"] == "input"]
    outputs = [p for p in pins if p["direction"] == "output"]
    if len(inputs) != 1 or len(outputs) != 1 or inputs[0]["type"] != outputs[0]["type"]:
        return None
    inp, outp = inputs[0], outputs[0]
    typ = inp["type"]
    if typ["kind"] != "Array" or typ["rank"] != 1 or typ["element_type"]["kind"] != "Cluster":
        return None
    loop = top["forLoop"]
    inner = loop.find("diagramList/*")
    ops = named(inner)
    if len(inner.findall("nodeList/*")) != 4 or set(ops) != {"sRN", "prim", "nMux", "select"}:
        return None
    prim, read, case = ops["prim"], ops["nMux"], ops["select"]
    if prim.findtext("primResID") != "1112" or len(prim.findall("termList/*")) != 2:
        return None
    pterms = {t.findtext("dco/parmIndex", "0"): t.get("uid") for t in prim.findall("termList/*")}
    rterms = read.findall("termList/*")
    if (set(pterms) != {"0", "1"} or len(rterms) != 2 or read.find("dcoAgg") is None
            or read.find("dcoAgg").get("uid") != rterms[0].find("dco").get("uid")
            or not int(rterms[1].findtext("dco/objFlags", "0")) & 1):
        return None
    field = int(rterms[1].findtext("dco/i", "0"))
    fields = typ["element_type"]["fields"]
    if (not 0 <= field < len(fields) or fields[field]["type"]["kind"] != "String"
            or types.get(pterms["1"], {}).get("kind") != "String" or types.get(pterms["0"], {}).get("kind") != "Boolean"):
        return None
    params = {p.get("class"): p for p in loop.findall("termList/*/dco")}
    if (len(loop.findall("termList/*")) != 4 or set(params) != {"lMax", "lpTun", "lSR", "rSR"}
            or params["lpTun"].findtext("TunnelType") != "01" or params["lSR"].find("rsrDCO") is None
            or params["lSR"].find("rsrDCO").get("uid") != params["rSR"].get("uid")
            or [n.get("uid") for n in params["rSR"].findall("lsrDCOList/*")] != [params["lSR"].get("uid")]
            or any(len(ends(p)) != 2 for p in params.values())):
        return None
    tunnel, left, right = [ends(params[key]) for key in ("lpTun", "lSR", "rSR")]
    outside = signals(outer)
    initial = [v[0] for v in outside.values() if len(v) == 2 and v[1] == left[1]]
    labels = empty_array_field_names(types.get(initial[0]), typ) if len(initial) == 1 else None
    if (labels is None or
            nodes[initial[0]].findtext("dco[@class='bDConstDCO']/ConstValue") not in ("00000000", "0000000000")):
        return None
    if sorted(outside.values()) != sorted(([inp["uid"].rsplit("::", 1)[-1], tunnel[1]], [initial[0], left[1]],
                                          [right[1], outp["uid"].rsplit("::", 1)[-1]])):
        return None
    controls = case.findall("termList/*/dco")
    if Counter(p.get("class") for p in controls) != Counter(("caseSel", "selTun", "selTun", "selTun")) or any(len(ends(p)) != 3 for p in controls):
        return None
    sides = case.findall("diagramList/*")
    ranges = case.findall("SelectRangeArray32/*")
    if len(sides) != 2 or len(ranges) != 2:
        return None
    branch = {}
    for row in ranges:
        val, j = row.findtext("start"), row.findtext("diagramIdx", "0")
        if (val not in ("0", "1") or j not in ("0", "1") or row.findtext("end") != val
                or any(row.findtext(t, "0") != "0" for t in ("startRangeType", "endRangeType"))):
            return None
        branch[val] = int(j)
    if set(branch) != {"0", "1"} or set(branch.values()) != {0, 1}:
        return None
    inner_wires = signals(inner)
    selectors = ends(next(p for p in controls if p.get("class") == "caseSel"))
    def bridge(test):
        candidates = [ends(p) for p in controls if p.get("class") == "selTun" and test(ends(p)[2])]
        return candidates[0] if len(candidates) == 1 else []
    seed = bridge(lambda term: [left[0], term] in inner_wires.values())
    chosen = bridge(lambda term: [term, right[0]] in inner_wires.values())
    elem = bridge(lambda term: any(v[0] == tunnel[0] and set(v[1:]) == {rterms[0].get("uid"), term} and len(v) == 3 for v in inner_wires.values()))
    if (not seed or not chosen or not elem or len(inner_wires) != 5 or [pterms["0"], selectors[2]] not in inner_wires.values()
            or [rterms[1].get("uid"), pterms["1"]] not in inner_wires.values()):
        return None
    a, b = branch["0"], branch["1"]
    keep, skip = named(sides[a]), named(sides[b])
    if (len(sides[a].findall("nodeList/*")) != 2 or set(keep) != {"sRN", "aBuild"}
            or len(sides[b].findall("nodeList/*")) != 1 or set(skip) != {"sRN"}):
        return None
    build = keep["aBuild"]
    args = ends(build)
    if len(args) != 3 or [types.get(t) for t in args] != [typ, typ, typ["element_type"]]:
        return None
    yes, no = signals(sides[a]), signals(sides[b])
    if (sorted(yes.values()) != sorted(([seed[a], args[1]], [elem[a], args[2]], [args[0], chosen[a]]))
            or list(no.values()) != [[seed[b], chosen[b]]]):
        return None
    return dict(input=inp["name"], output=outp["name"], field=[field, to_var_name(fields[field]["name"])], loop=loop.get("uid"),
                case=case.get("uid"), branches=branch, primitive=prim.get("uid"), register=[params["lSR"].get("uid"), params["rSR"].get("uid")],
                operations=[read.get("uid"), build.get("uid")], initial=initial[0], initial_field_names=labels, wires=sorted(set(outside) | set(inner_wires) | set(yes) | set(no)))


def original_filter_seed(root, pins, header, edges):
    types = {uid.rsplit("::", 1)[-1]: header["type_pool"][v["type_id"]]
             for uid, v in header["terminal_types"].items()}
    result = native_filter_nonempty_field(root, pins, types)
    if not result or not result["initial_field_names"]:
        return None
    matches = [edge for edge in edges if edge["source"] == result["initial"] and edge["wire"] in result["wires"]
               and edge["fields"] and [v.get("kind") for v in edge["owners"]] == ["bDConstDCO", "lSR"]]
    return dict(edge=matches[0], accumulator=result["output"]) if len(matches) == 1 else None


def source_with_filter_seed(source, seed):
    if not seed:
        return source
    statements = body(ast.parse(source)).body
    matches = [row for row in statements if isinstance(row, ast.Assign) and len(row.targets) == 1
               and isinstance(row.targets[0], ast.Name) and row.targets[0].id == seed["accumulator"]
               and isinstance(row.value, ast.List) and not row.value.elts]
    if len(matches) != 1 or not any(isinstance(row, ast.For) and row.lineno > matches[0].lineno for row in statements):
        raise ValueError("empty filter accumulator is not uniquely bound")
    lines = source.splitlines(keepends=True)
    pos = matches[0].lineno - 1
    if not re.fullmatch(r"\s*" + re.escape(seed["accumulator"]) + r" = \[\]\s*", lines[pos]):
        raise ValueError("unexpected empty filter initializer")
    lines[pos] = lines[pos].replace(" = []", " = _front.coerce_shape([], {!r})".format(storage_schema(seed["edge"]["schema"])))
    return "".join(lines)


def answer_filter_nonempty_field(candidate, path):
    rows = candidate["steps"]
    pattern = [(0, "set"), (0, "set"), (0, "for"), (1, "set"), (1, "set"), (1, "set"), (1, "if"),
               (2, "set"), (1, "else"), (2, "set"), (2, "set"), (1, "set"), (1, "set"), (0, "write")]
    if [tuple(r[:2]) for r in rows] != pattern or rows[0][2] != path["input"] or rows[-1][2] != path["output"]:
        return False
    iter_target = expression(rows[2][2])
    if not isinstance(iter_target, ast.Tuple) or len(iter_target.elts) != 2 or not all(isinstance(v, ast.Name) for v in iter_target.elts):
        return False
    counter, item = [v.id for v in iter_target.elts]
    source, acc, field, empty, selected, built, updated = [rows[i][2] for i in (0, 1, 3, 4, 5, 9, 11)]
    names = {source, acc, field, empty, selected, built, updated, counter, item}
    if len(names) != 9 or not all(n.isidentifier() for n in names):
        return False
    if [rows[i][2] for i in (7, 10, 12)] != [selected, selected, acc]:
        return False
    initial = "_front.coerce_shape([], {!r})".format(storage_schema(path["seed"]["edge"]["schema"])) if path.get("seed") else "[]"
    expected = {0: source + " or []", 1: initial, 2: "enumerate(" + source + ")", 3: "_front.field({}, {}, {!r})".format(item, *path["field"]),
                4: "len(" + field + ") == 0", 5: "[]", 6: empty, 7: acc,
                9: "_front.concatenate([{}, [{}]])".format(acc, item), 10: built, 11: selected, 12: updated, 13: acc}
    return all(ast.dump(expression(rows[i][3])) == ast.dump(expression(rhs)) for i, rhs in expected.items())


def native_string_record_maps(root, pins, types):
    """Recover independent auto-indexing For loops that project string fields into two-field records."""
    from lv_trans._vendor.lvkit.codegen.ast_utils import to_var_name

    outer = root.find("root")
    if outer is None:
        return None
    nodes = {n.get("uid"): n for n in root.iter() if n.get("uid") and n.get("class")}
    def members(d):
        return [nodes[n.get("uid")] for n in d.findall("nodeList/*")]
    top = members(outer)
    loops = [n for n in top if n.get("class") == "forLoop"]
    if not loops or len(top) != len(loops) + 1 or sum(n.get("class") == "sRN" for n in top) != 1:
        return None
    if len(pins) != len(loops) * 2 or sum(n.get("class") == "diag" for n in root.iter()) != 1 + len(loops):
        return None
    def two_ended(d):
        wires = {w.get("uid"): [t.get("uid") for t in w.findall("termList/*")] for w in d.findall("signalList/*")}
        if any(len(v) != 2 for v in wires.values()) or len({v[-1] for v in wires.values()}) != len(wires):
            return {}
        return {v[1]: (v[0], k) for k, v in wires.items()}

    outside = two_ended(outer)
    if len(outside) != 3 * len(loops):
        return None
    port = {p["uid"].rsplit("::", 1)[-1]: p for p in pins}
    results = []
    for loop in loops:
        children = loop.findall("diagramList/*")
        if len(children) != 1:
            return None
        child = children[0]
        ops = members(child)
        if Counter(n.get("class") for n in ops) != Counter(("sRN", "nMux", "nMux")):
            return None
        mux = sorted((n for n in ops if n.get("class") == "nMux"), key=lambda n: len(n.findall("termList/*")))
        read, write = [n.findall("termList/*") for n in mux]
        if len(read) != 3 or len(write) != 4:
            return None
        if (read[0].find("dco").get("uid") != mux[0].find("dcoAgg").get("uid")
                or not (write[0].find("dco").get("uid") == write[1].find("dco").get("uid") == mux[1].find("dcoAgg").get("uid"))
                or [bool(int(t.findtext("dco/objFlags", "0")) & 1) for t in read + write]
                != [False, True, True, True, False, False, False]):
            return None
        params = loop.findall("termList/*/dco")
        if Counter(p.get("class") for p in params) != Counter(("lMax", "lpTun", "lpTun", "lpTun")):
            return None
        tunnels = {}
        for p in params:
            ids = [t.get("uid") for t in p.findall("termList/*")]
            if len(ids) != 2:
                return None
            role = (p.get("class"), p.findtext("TunnelType", "00"), bool(int(p.findtext("objFlags", "0")) & 1))
            if role in tunnels:
                return None
            tunnels[role] = ids
        try:
            maximum = tunnels[("lMax", "00", False)]
            indexed = tunnels[("lpTun", "01", False)]
            seed = tunnels[("lpTun", "00", False)]
            out = tunnels[("lpTun", "01", True)]
            in_uid, in_wire = outside[indexed[1]]
            seed_uid, seed_wire = outside[seed[1]]
            input_pin = port[in_uid]
        except KeyError:
            return None
        outputs = [(port[u], w) for u, (src, w) in outside.items() if src == out[1] and u in port]
        if len(outputs) != 1 or maximum[1] in outside or input_pin["direction"] != "input":
            return None
        output_pin, out_wire = outputs[0]
        if output_pin["direction"] != "output":
            return None
        if any(p["type"]["kind"] != "Array" or p["type"]["rank"] != 1
               or p["type"]["element_type"]["kind"] != "Cluster" for p in (input_pin, output_pin)):
            return None
        src_fields = input_pin["type"]["element_type"]["fields"]
        target = output_pin["type"]["element_type"]
        if len(target["fields"]) != 2 or any(f["type"]["kind"] != "String" for f in target["fields"]):
            return None
        const = nodes[seed_uid].find("dco[@class='bDConstDCO']")
        if (const is None or const.findtext("ConstValue") not in ("00" * 8, "00" * 9) or types.get(seed_uid) != target):
            return None
        inside = two_ended(child)
        wire = lambda a, b: b in inside and inside[b][0] == a
        if (len(inside) != 5 or not wire(indexed[0], read[0].get("uid")) or not wire(seed[0], write[1].get("uid"))
                or not wire(write[0].get("uid"), out[0])):
            return None
        assignments = []
        for sink in write[2:]:
            incoming = [r for r in read[1:] if wire(r.get("uid"), sink.get("uid"))]
            if len(incoming) != 1:
                return None
            src = int(incoming[0].findtext("dco/i", "0"))
            dest = int(sink.findtext("dco/i", "0"))
            if (not 0 <= src < len(src_fields) or not 0 <= dest < 2 or src_fields[src]["type"]["kind"] != "String"
                    or any(types.get(uid, {}).get("kind") != "String" for uid in (incoming[0].get("uid"), sink.get("uid")))):
                return None
            assignments.append([dest, to_var_name(target["fields"][dest]["name"]), src, to_var_name(src_fields[src]["name"])])
        if {r[0] for r in assignments} != {0, 1}:
            return None
        results.append(dict(input=input_pin["name"], output=output_pin["name"], fields=sorted(assignments),
                            loop=loop.get("uid"), operations=[op.get("uid") for op in mux], constant=seed_uid,
                            wires=sorted([in_wire, seed_wire, out_wire] + [w for _, w in inside.values()])))
    if len({p["input"] for p in results}) != len(loops) or len({p["output"] for p in results}) != len(loops):
        return None
    return results


def answer_string_record_maps(candidate, mappings, pins, defaults):
    inputs = {p["name"]: p for p in pins if p["direction"] == "input"}
    rows = candidate["steps"]
    outputs = {r[2]: r[3] for r in rows if r[:2] == [0, "write"]}
    total = len(mappings)
    if len(rows) != 9 * total or len(outputs) != total or set(outputs) != {p["output"] for p in mappings}:
        return False
    if {r[2] for r in rows[:total] if r[:2] == [0, "set"]} != set(inputs):
        return False
    for row in rows[:total]:
        p = inputs[row[2]]
        saved = defaults.get(str(p["slot"]), {})
        if not (saved.get("value") == [] and ast.dump(expression(row[3])) == ast.dump(expression(row[2] + " or []"))):
            if not verified_saved_default(ast.parse(row[2] + " = " + row[3]).body[0], p, saved):
                return False
    seen, occupied = set(), set(inputs)
    for i in range(total):
        block = rows[total + 7 * i:total + 7 * (i + 1)]
        if [r[:2] for r in block] != [[0, "set"], [0, "set"], [0, "for"], [1, "set"], [1, "set"], [1, "set"], [1, "append"]]:
            return False
        acc, seed, iterator, v0, v1, rec, append = [r[2] for r in block]
        target = expression(iterator)
        if not isinstance(target, ast.Tuple) or len(target.elts) != 2 or not all(isinstance(n, ast.Name) for n in target.elts):
            return False
        index, item = [n.id for n in target.elts]
        names = {acc, seed, v0, v1, rec, item}
        if len(names) != 6 or not all(n.isidentifier() for n in names) or names & occupied or index in names | occupied:
            return False
        occupied.update(names)
        match = [p for p in mappings if outputs[p["output"]] == acc]
        if len(match) != 1 or match[0]["output"] in seen or acc != append:
            return False
        path = match[0]
        seen.add(path["output"])
        fields = path["fields"]
        labels = [f[1] for f in fields]
        replacements = "[({!r}, {}), ({!r}, {})]".format([(0, labels[0])], v0, [(1, labels[1])], v1)
        expected = ["[]", "_front.make_cluster(['', ''], {!r})".format(labels), "enumerate({})".format(path["input"]),
                    "_front.field({}, {}, {!r})".format(item, fields[0][2], fields[0][3]),
                    "_front.field({}, {}, {!r})".format(item, fields[1][2], fields[1][3]),
                    "_front.replace_fields({}, {})".format(seed, replacements), rec]
        if any(ast.dump(expression(r[3])) != ast.dump(expression(rhs)) for r, rhs in zip(block, expected)):
            return False
    return len(seen) == total


def native_counted_string_copy(root, pins, types):
    """Follow a non-indexing input tunnel, Index Array at i, indexed output and a concatenated suffix."""
    outer = root.find("root")
    loops = [n for n in root.iter() if n.get("class") == "forLoop"]
    if outer is None or len(loops) != 1 or len(pins) != 4 or len(loops[0].findall("diagramList/*")) != 1:
        return None
    loop = loops[0]
    inner = loop.find("diagramList/*")
    nodes = {n.get("uid"): n for n in root.iter() if n.get("uid") and n.get("class")}
    refs = lambda d: [nodes[t.get("uid")] for t in d.findall("nodeList/*")]
    def term_ids(node):
        return [t.get("uid") for t in node.findall("termList/*")]
    if Counter(n.get("class") for n in refs(outer)) != Counter(("sRN", "forLoop", "aBuild")):
        return None
    if Counter(n.get("class") for n in refs(inner)) != Counter(("sRN", "aIndx")):
        return None
    build = next(n for n in refs(outer) if n.get("class") == "aBuild")
    index = next(n for n in refs(inner) if n.get("class") == "aIndx")
    params = loop.findall("termList/*/dco")
    if (len(params) != 3 or [p.get("class") for p in params] != ["lMax", "lpTun", "lpTun"]
            or [p.findtext("TunnelType", "00") for p in params[1:]] != ["00", "01"]
            or [bool(int(p.findtext("objFlags", "0")) & 1) for p in params[1:]] != [False, True]
            or any(len(term_ids(p)) != 2 for p in params)
            or len(term_ids(index)) != 3 or len(term_ids(build)) != 3):
        return None
    n_input, arr_tunnel, out_tunnel = [term_ids(p) for p in params]
    counter = loop.find("loopIndexDCO[@class='lCnt']")
    if counter is None or len(term_ids(counter)) != 1:
        return None
    array, item, pos = term_ids(index)
    built, left, right = term_ids(build)
    if ([bool(int(t.findtext("dco/objFlags", "0")) & 1) for t in index.findall("termList/*")] != [False, True, False]
            or [bool(int(t.findtext("dco/objFlags", "0")) & 1) for t in build.findall("termList/*")] != [True, False, False]):
        return None
    def wires(d):
        return {w.get("uid"): term_ids(w) for w in d.findall("signalList/*")}
    inside, outside = wires(inner), wires(outer)
    if (len(inside) != 3 or len(outside) != 5 or any(len(v) != 2 for v in outside.values())
            or sorted(inside.values()) != sorted(([arr_tunnel[0], array], [term_ids(counter)[0], pos], [item, out_tunnel[0]]))):
        return None
    sources = {v[1]: v[0] for v in outside.values()}
    by_uid = {p["uid"].rsplit("::", 1)[-1]: p for p in pins}
    inputs = [by_uid.get(sources.get(uid)) for uid in (arr_tunnel[1], n_input[1], right)]
    returns = [p for uid, p in by_uid.items() if sources.get(uid) == built and p["direction"] == "output"]
    if (any(p is None or p["direction"] != "input" for p in inputs) or len(returns) != 1
            or len({p["name"] for p in inputs}) != 3 or sources.get(left) != out_tunnel[1]):
        return None
    def shape(typ):
        if typ.get("kind") == "Array" and typ.get("rank") == 1 and typ.get("element_type", {}).get("kind") == "String":
            return "strings"
        return typ.get("numeric_format", {}).get("encoding") or typ.get("kind")
    if ([shape(p["type"]) for p in inputs + returns] != ["strings", "NumInt32", "strings", "strings"]
            or [shape(types.get(t, {})) for t in (array, item, pos, built, left, right)]
            != ["strings", "String", "NumInt32", "strings", "strings", "strings"]):
        return None
    return dict(array=inputs[0]["name"], count=inputs[1]["name"], suffix=inputs[2]["name"], output=returns[0]["name"],
                loop=loop.get("uid"), operations=[index.get("uid"), build.get("uid")], wires=sorted(set(inside) | set(outside)))


def answer_counted_string_copy(candidate, path):
    """Decode the entire straight-line/For program up to consistent local variable renaming."""
    rows = candidate["steps"]
    if [r[:2] for r in rows] != [[0, "set"], [0, "set"], [0, "set"], [0, "for"], [1, "set"], [1, "set"],
                                 [1, "set"], [1, "append"], [0, "set"], [0, "write"]]:
        return False
    prefix, count, suffix = (path[k] for k in ("array", "count", "suffix"))
    target = [r[2] for r in rows]
    if set(target[:2]) != {prefix, suffix} or target[7] != target[2] or target[9] != path["output"]:
        return False
    if (not all(n.isidentifier() for n in target[:9]) or len(set(target[:7] + [target[8]])) != 8
            or count in target[:9]):
        return False
    expected = [target[0] + " or []", target[1] + " or []", "[]", "range(" + count + ")", prefix, target[3],
                "_lv.index_array({}, {}, '')".format(target[4], target[5]), target[6],
                "_front.concatenate([{}, {}])".format(target[2], suffix), target[8]]
    return all(ast.dump(expression(row[3])) == ast.dump(expression(rhs)) for row, rhs in zip(rows, expected))


def native_boolean_array_case(root, pins, types):
    """Recover both Boolean paths through a Case and its Build Array nodes from the original terminal graph."""
    diagrams = {n.get("uid"): n for n in root.iter() if n.get("class") == "diag"}
    cases = [n for n in root.iter() if n.get("class") == "select"]
    outer = root.find("root")
    loops = [n for n in root.iter() if n.get("class") == "forLoop"]
    if len(cases) != 1 or len(loops) > 1 or len(diagrams) != 3 + len(loops) or outer is None:
        return None
    case = cases[0]
    order = [d.get("uid") for d in case.findall("diagramList/*")]
    case_area = outer.get("uid")
    if loops:
        children = loops[0].findall("diagramList/*")
        if len(children) != 1:
            return None
        case_area = children[0].get("uid")
    if len(order) != 2 or set(order) != set(diagrams) - {outer.get("uid"), case_area}:
        return None
    branches = {}
    for label in case.findall("SelectRangeArray32/*"):
        value = label.findtext("start")
        idx = label.findtext("diagramIdx", "0")
        if (value not in ("0", "1") or label.findtext("end") != value or value in branches or idx not in ("0", "1")
                or any(label.findtext(key, "0") != "0" for key in ("startRangeType", "endRangeType"))):
            return None
        branches[value] = int(idx)
    if set(branches.values()) != {0, 1}:
        return None
    nodes = {n.get("uid"): n for n in root.iter() if n.get("uid") and n.get("class")}
    kinds = {uid: i32_sequence_type(detail) for uid, detail in types.items()}
    values, constants, builds, incoming = {}, {}, {}, {}
    for pin in pins:
        uid = pin["uid"].rsplit("::", 1)[-1]
        kind = kinds.get(uid)
        if not kind or kind != i32_sequence_type(pin["type"]):
            return None
        if pin["direction"] == "input":
            atom = ("input", pin["name"])
            values[uid] = ("seq", atom) if kind == "array" else atom
    for scope, diagram in diagrams.items():
        for wire in diagram.findall("signalList/*"):
            terms = [t.get("uid") for t in wire.findall("termList/*")]
            if len(terms) < 2 or not kinds.get(terms[0]):
                return None
            for sink in terms[1:]:
                if sink in incoming or kinds.get(sink) != kinds[terms[0]]:
                    return None
                incoming[sink] = (terms[0], wire.get("uid"), scope)
        for ref in diagram.findall("nodeList/*"):
            node = nodes[ref.get("uid")]
            terms = node.findall("termList/*")
            if (node is case and scope == case_area) or (loops and node is loops[0] and scope == outer.get("uid")):
                continue
            if node.get("class") == "sRN":
                for term in terms:
                    const = term.find("dco[@class='bDConstDCO']")
                    if const is None:
                        continue
                    uid, raw = term.get("uid"), const.findtext("ConstValue", "")
                    if kinds.get(uid) != "i32" or not re.fullmatch(r"[0-9A-Fa-f]{8}(?:00)?", raw):
                        return None
                    constants[uid] = ("int", int.from_bytes(bytes.fromhex(raw[:8]), "big", signed=True))
                continue
            if node.get("class") != "aBuild" or len(terms) < 2 or any(t.find("dco") is None for t in terms):
                return None
            dest = terms[0].get("uid")
            if ([t.find("dco").get("uid") for t in terms[1:]] != [q.get("uid") for q in node.findall("dcoList/*")]
                    or [int(t.findtext("dco/objFlags", "0")) & 1 for t in terms] != [1] + [0] * (len(terms) - 1)
                    or kinds.get(dest) != "array" or any(kinds.get(t.get("uid")) not in ("array", "i32") for t in terms[1:])):
                return None
            builds[dest] = (node.get("uid"), [t.get("uid") for t in terms[1:]], scope)
    loop = array_writer_loop(loops[0], outer.get("uid"), case_area, nodes, kinds, incoming, values) if loops else None
    if loops and loop is None:
        return None
    tunnels, selectors = [], []
    for t in case.findall("termList/*"):
        dco_ref = t.find("dco")
        dco = nodes.get(dco_ref.get("uid")) if dco_ref is not None else None
        if dco is None:
            return None
        members = [n.get("uid") for n in dco.findall("termList/*")]
        if len(members) != 3 or members[-1] != t.get("uid") or any(kinds.get(n) != kinds.get(members[-1]) for n in members):
            return None
        if dco.get("class") == "caseSel":
            selectors.append((dco.get("uid"), members[-1]))
        elif dco.get("class") == "selTun":
            tunnels.append((members, bool(int(dco.findtext("objFlags", "0")) & 1)))
        else:
            return None
    if len(selectors) != 1 or selectors[0][1] not in incoming:
        return None
    selector = selectors[0][1]
    source, _, scope = incoming[selector]
    if scope != case_area or kinds.get(source) != "bool":
        return None
    used_sinks, used_nodes, used_constants = {selector}, set(), set()
    if loop and source in loop["inputs"]:
        outside, _ = loop["inputs"][source]
        used_sinks.add(outside)
        source = incoming[outside][0]
    if source not in values:
        return None
    results = {}
    for branch, index in branches.items():
        inner = order[index]
        passes = {}
        for ports, outgoing in tunnels:
            inside, outside = ports[index], ports[-1]
            passes[outside if outgoing else inside] = (inside, inner) if outgoing else (outside, case_area)
        visiting = set()

        def follow(sink, area):
            if sink in visiting or sink not in incoming or incoming[sink][2] != area:
                raise ValueError("unresolved Boolean Case input")
            visiting.add(sink)
            used_sinks.add(sink)
            driver = incoming[sink][0]
            if driver in values:
                expr = values[driver]
            elif loop and driver == loop["index"] and area == case_area:
                expr = ("position", loop["array"])
            elif loop and driver in loop["inputs"] and area == case_area:
                outside, expr = loop["inputs"][driver]
                used_sinks.add(outside)
            elif loop and driver in loop["outputs"] and area == outer.get("uid"):
                chunk = follow(loop["outputs"][driver], case_area)
                if chunk[0] != "seq":
                    raise ValueError("non-array concatenating loop tunnel")
                expr = ("seq", ("flat_map", loop["array"], chunk))
            elif driver in constants:
                used_constants.add(driver)
                expr = constants[driver]
            elif driver in passes:
                expr = follow(*passes[driver])
            elif driver in builds and builds[driver][2] == area:
                owner, operands, _ = builds[driver]
                used_nodes.add(owner)
                parts = []
                for operand in operands:
                    e = follow(operand, area)
                    parts.extend(e[1:] if e[0] == "seq" else [e])
                expr = ("seq", *parts)
            else:
                raise ValueError("unexpected Boolean Case driver")
            visiting.remove(sink)
            return expr

        try:
            results[branch] = {p["name"]: follow(p["uid"].rsplit("::", 1)[-1], outer.get("uid"))
                               for p in pins if p["direction"] == "output"}
        except ValueError:
            return None
    if (not results["0"] or used_sinks != set(incoming) or used_nodes != {v[0] for v in builds.values()}
            or used_constants != set(constants)):
        return None
    return dict(selector=values[source][1], paths=results, control=selectors[0][0], owner=case.get("uid"),
                wires=sorted({incoming[s][1] for s in used_sinks}), nodes=sorted(used_nodes),
                constants=sorted(used_constants), frames={k: order[i] for k, i in branches.items()},
                loop={k: loop[k] for k in ("node", "array", "index", "element_owner", "indexed_edges")} if loop else None)


def answer_boolean_array_case(answer, selector, bindings=None):
    """Evaluate the two visible branches with symbolic I32 values and an arbitrary input prefix."""
    if any(op == "set" and name == selector for _, op, name, _ in answer["steps"]):
        return None
    branches = {}
    for flag in ("0", "1"):
        steps, arm, seen = [], None, []
        for depth, op, name, rhs in answer["steps"]:
            if op == "if" and depth == 0 and rhs == selector and not seen:
                arm = "1"
                seen.append(op)
            elif op == "else" and depth == 0 and seen == ["if"] and arm == "1":
                arm = "0"
                seen.append(op)
            elif depth == 0 and op in ("set", "write"):
                arm = None
                steps.append([0, op, name, rhs])
            elif depth == 1 and arm is not None and op in ("set", "write"):
                if arm == flag:
                    steps.append([0, op, name, rhs])
            else:
                return None
        if seen != ["if", "else"]:
            return None
        try:
            outputs = answer_array_outputs(dict(ports=answer["ports"], steps=steps), bindings)
        except (KeyError, ValueError, TypeError):
            return None
        if not outputs:
            return None
        branches[flag] = {name: value for (name, _), value in outputs.items()}
    return branches


def answer_indexed_array_writer(answer, selector, array):
    """Check the visible loop bound, element, index, accumulation mode, and final prefix symbolically."""
    rows = answer["steps"]
    loops = [i for i, row in enumerate(rows) if row[1] == "for"]
    outputs = [p[2] for p in answer["ports"] if p[0] == "输出"]
    inputs = {p[2]: p[3] for p in answer["ports"] if p[0] == "输入"}
    if len(loops) != 1 or len(outputs) != 1:
        return None
    start = loops[0]
    depth, _, names, iterable = rows[start]
    bound, target = expression(iterable), expression(names)
    if (depth or not isinstance(bound, ast.Call) or not isinstance(bound.func, ast.Name)
            or bound.func.id != "enumerate" or bound.keywords or len(bound.args) != 1
            or not isinstance(bound.args[0], ast.Name) or bound.args[0].id != array
            or not isinstance(target, ast.Tuple) or len(target.elts) != 2 or any(not isinstance(n, ast.Name) for n in target.elts)):
        return None
    index, item = (n.id for n in target.elts)
    end = next((i for i in range(start + 1, len(rows)) if rows[i][0] == 0), len(rows))
    accumulator = rows[end - 1]
    if end == start + 1 or accumulator[:2] != [1, "extend"] or not rows[end:]:
        return None
    collected = accumulator[2]
    if len({index, item, collected}) != 3 or any(n in inputs for n in (index, item, collected)):
        return None
    initialized = []
    for level, op, name, rhs in rows[:start]:
        if level or op != "set":
            return None
        if name == collected and rhs == "[]":
            initialized.append(name)
        elif inputs.get(name) != "Array[1D]<NumInt32>" or rhs != name + " or []":
            return None
    if initialized != [collected]:
        return None
    body_rows = []
    for level, op, name, rhs in rows[start + 1:end - 1]:
        if name in {index, item, collected} or name in inputs or op not in ("if", "else", "set"):
            return None
        body_rows.append([level - 1, op, name, rhs])
    body_rows.append([0, "write", outputs[0], accumulator[3]])
    parts = answer_boolean_array_case(dict(ports=answer["ports"], steps=body_rows), selector,
                                      {index: ("position", array), item: ("element", array)})
    if not parts:
        return None
    result = {}
    for flag, values in parts.items():
        chunk = values.get(outputs[0])
        if not chunk or chunk[0] != "seq":
            return None
        try:
            final = answer_array_outputs(dict(ports=answer["ports"], steps=rows[end:]),
                                         {collected: ("seq", ("flat_map", array, chunk))})
        except (ValueError, KeyError, TypeError):
            return None
        if not final:
            return None
        result[flag] = {name: value for (name, _), value in final.items()}
    return result


def float_operation(op, args):
    # For the structural comparison commute a finite literal only for addition/multiplication.
    if op in ("add", "mul") and args[1][0] == "literal":
        args = [args[1], args[0]]
    return (op, *args)


def native_float_outputs(root, pins, types, trace=None):
    diagram = root.find("root")
    if diagram is None or sum(n.get("class") == "diag" for n in root.iter()) != 1:
        return None
    opcodes = {"1053": "div", "1050": "add", "1052": "mul", "1146": "sgl"}
    nodes = {n.get("uid"): n for n in diagram.iter() if n.get("uid") and n.get("class")}
    wires, wire_sinks = {}, {}
    for signal in diagram.findall("signalList/*"):
        terms = [t.get("uid") for t in signal.findall("termList/*")]
        if len(terms) < 2 or any(t in wires for t in terms[1:]):
            return None
        wire_sinks[signal.get("uid")] = terms[1:]
        for sink in terms[1:]:
            wires[sink] = terms[0]
    def encoding(uid):
        return types.get(uid, {}).get("numeric_format", {}).get("encoding")

    def on_wire(sink):
        source = wires[sink]
        src_type, dst_type = encoding(source), encoding(sink)
        if src_type not in ("NumFloat32", "NumFloat64") or dst_type not in ("NumFloat32", "NumFloat64"):
            raise ValueError("unresolved native floating-point wire type")
        value = known[source]
        return ("sgl", value) if src_type == "NumFloat64" and dst_type == "NumFloat32" else value

    known = {}
    for pin in pins:
        if pin["type"].get("numeric_format", {}).get("encoding") not in ("NumFloat32", "NumFloat64"):
            return None
        if pin["direction"] == "input":
            known[pin["uid"].split("::")[-1]] = ("input", pin["name"])
    pending, constants, operations = [], set(), {}
    for ref in diagram.findall("nodeList/*"):
        node = nodes.get(ref.get("uid"))
        if node is None:
            return None
        terms = node.findall("termList/*")
        if node.get("class") == "sRN":
            for term in terms:
                raw = term.findtext("dco/ConstValue")
                if raw is None:
                    continue
                uid = term.get("uid")
                fmt = types.get(uid, {}).get("numeric_format", {}).get("encoding")
                if fmt not in ("NumFloat32", "NumFloat64") or len(raw) != (8 if fmt == "NumFloat32" else 16):
                    return None
                value = struct.unpack(">f" if fmt == "NumFloat32" else ">d", bytes.fromhex(raw))[0]
                if not math.isfinite(value):
                    return None
                known[uid] = ("literal", value.hex())
                constants.add(uid)
            continue
        op = opcodes.get(node.findtext("primResID"))
        if node.get("class") != "prim" or op is None or len(terms) != (2 if op == "sgl" else 3):
            return None
        if [t.findtext("dco/parmIndex") for t in terms] != ([None, "1"] if op == "sgl" else [None, "1", "2"]):
            return None
        if [bool(int(t.findtext("dco/objFlags", "0")) & 1) for t in terms] != [True] + [False] * (len(terms) - 1):
            return None
        dest = terms[0].get("uid")
        dest_encoding = encoding(dest)
        if dest_encoding not in ("NumFloat32", "NumFloat64") or op == "sgl" and dest_encoding != "NumFloat32":
            return None
        inputs = [t.get("uid") for t in reversed(terms[1:])]
        operations[dest] = dict(node=node.get("uid"), primitive=node.findtext("primResID"), operator=op,
                                input_sinks=inputs, sources=[wires.get(t) for t in inputs], output=dest, encoding=dest_encoding,
                                input_encodings=[[encoding(wires.get(t)), encoding(t)] for t in inputs])
        pending.append((dest, op, inputs, dest_encoding))
    if not pending:
        return None
    while pending:
        unresolved = []
        for dest, op, inputs, dest_encoding in pending:
            if any(wires.get(sink) not in known for sink in inputs):
                unresolved.append((dest, op, inputs, dest_encoding))
                continue
            try:
                value = float_operation(op, [on_wire(sink) for sink in inputs])
            except ValueError:
                return None
            known[dest] = ("sgl", value) if op != "sgl" and dest_encoding == "NumFloat32" else value
        if len(unresolved) == len(pending):
            return None
        pending = unresolved
    result, sinks = {}, []
    for pin in pins:
        if pin["direction"] == "output":
            sink = pin["uid"].split("::")[-1]
            if wires.get(sink) not in known:
                return None
            try:
                result[(pin["name"], pin["slot"])] = on_wire(sink)
            except ValueError:
                return None
            sinks.append(sink)
    if trace is not None:
        used_sinks, used_nodes, used_constants = set(), {}, set()
        while sinks:
            sink = sinks.pop()
            if sink in used_sinks:
                continue
            used_sinks.add(sink)
            source = wires[sink]
            if source in constants:
                used_constants.add(source)
            step = operations.get(source)
            if step is not None:
                used_nodes[step["node"]] = step
                sinks.extend(step["input_sinks"])
        trace.update(完整接线=sorted(key for key, ends in wire_sinks.items() if set(ends) <= used_sinks),
                     操作=used_nodes, 常量端=sorted(used_constants), 汇端=sorted(used_sinks))
    return result or None


def answer_float_outputs(answer):
    values = {p[2]: ("input", p[2]) for p in answer["ports"] if p[0] == "输入"}
    slots = {p[2]: p[1] for p in answer["ports"] if p[0] == "输出"}

    def read(node):
        if isinstance(node, ast.Name):
            return values[node.id]
        if isinstance(node, ast.Constant) and type(node.value) is float:
            return ("literal", node.value.hex())
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mult)):
            op = "add" if isinstance(node.op, ast.Add) else "mul"
            return float_operation(op, [read(node.left), read(node.right)])
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and not node.keywords):
            pair = (node.func.value.id, node.func.attr, len(node.args))
            op = {("_num", "sgl", 1): "sgl", ("_lv", "float_divide", 2): "div"}.get(pair)
            if op:
                return float_operation(op, [read(arg) for arg in node.args])
        raise ValueError("unsupported floating point operation")

    result = {}
    for depth, op, name, rhs in answer["steps"]:
        if depth or op not in ("set", "write"):
            return None
        value = read(expression(rhs))
        if op == "write":
            result[name, slots[name]] = value
        else:
            values[name] = value
    return result


def delivered_candidate(checker, turns):
    if not checker or not turns:
        return None
    normal = {"stop", "end_turn", "stop_sequence"}
    if turns[-1]["finish"] not in normal:
        return None
    last = checker.checked_rows(turns[-1]["text"])
    if last is not None or not hasattr(checker, "pages"):
        return last
    for width in (2500, 3200, 4000, 5000):
        pages = checker.pages(target_chars=width)
        index, combined = 0, None
        for turn in turns:
            if index >= len(pages):
                combined = None
                break
            if turn["finish"] not in normal:
                continue
            checked = pages[index].checked_rows(turn["text"])
            if checked is not None:
                if combined is None:
                    combined = checked
                else:
                    combined["steps"].extend(checked["steps"])
                index += 1
        if combined is not None and index == len(pages):
            return combined
    return None


def model_receipt(directories, number):
    candidates = []
    for priority, directory in enumerate(directories):
        path = directory / "{:03d}.json".format(number)
        if path.is_file():
            candidates.append((path.stat().st_mtime_ns, priority, path))
    if not candidates:
        return None, None
    path = max(candidates)[2]
    return path.parent, json.loads(path.read_bytes())


def checked_runtime_frame_body(archive, files, record, require_frames=True):
    """Compare the delivered model answer with this run's corrected programs, independent of the older export."""
    if (not observed_completion(record) or (require_frames and not any(f.get("saved_frames") for f in files))
            or any(f.get("status") == "启用帧或实际调用缺证" for f in files)):
        return []
    if sorted(f["source"] for f in files) != sorted(record["closure"]):
        return []
    catalog, depths = {}, {}
    for item in files:
        raw = archive.read("本轮IR/" + item["ir_sha256"] + ".json").decode("utf8")
        doc = json.loads(raw)["ir"]
        path = doc["vi_path"]
        label, text = analysis_logic(path, raw)
        direct = re.search(r"^# 直接调用的 VI：(.+)$", text, re.M)
        # Finite scalar tables have a separate native-output validator.
        contract = statement_contract(text, json.loads(direct[1]) if direct else [])
        if not contract:
            return []
        catalog[path] = dict(contract=contract, label=label, digest=item["source"], decisions=None,
                             ast=[ast.dump(stmt) for stmt in body(ast.parse(text)).body])
        depths[path] = 0 if item["source"] == record["source"] else 1
    if len(catalog) != 1:
        validated = checked_closure(record, depths, catalog)
        return validated[2] if validated is not None else []
    path, ref = next(iter(catalog.items()))
    answer = delivered_candidate(ref["contract"], record["turns"])
    if answer is None:
        return []
    rendered = ref["contract"].render(answer)
    delivered = record["answer"].strip()
    if not delivered.startswith(rendered) or not source_footer(delivered[len(rendered):].strip()):
        return []
    rows = visible_statements(rendered)
    if rows != answer:
        return []
    outputs = [p[2] for p in rows["ports"] if p[0] == "输出"]
    restored = reconstructed_body(rows["steps"], outputs)
    if restored is None or [ast.dump(stmt) for stmt in restored] != ref["ast"]:
        return []
    return [dict(vi=Path(path).name, source=ref["digest"], rows=len(rows["steps"]))]


def visible_runtime_rows(archive, files, record):
    matches = [f for f in files if f["source"] == record["source"]]
    if not observed_completion(record) or len(files) != 1 or len(matches) != 1:
        return None
    raw = archive.read("本轮IR/" + matches[0]["ir_sha256"] + ".json").decode("utf8")
    doc = json.loads(raw)["ir"]
    _, program = analysis_logic(doc["vi_path"], raw)
    contract = statement_contract(program)
    if not contract:
        return None
    candidate = delivered_candidate(contract, record["turns"])
    if candidate is None:
        return None
    rendered = contract.render(candidate)
    actual = record["answer"].strip()
    if not actual.startswith(rendered) or not source_footer(actual[len(rendered):].strip()):
        return None
    visible = visible_statements(rendered)
    if visible != candidate:
        return None
    return visible


def checked_member_interfaces(record, members, originals):
    """Compare each model-backed Markdown interface with its own original port declarations."""
    if not members:
        return []
    text, sep, footer = record["answer"].strip().rpartition("\n\n")
    if not sep or not source_footer(footer):
        return []
    sections = re.split(r"\n\n(?=### )", text)
    if len(sections) != len(members):
        return []
    evidence = []
    for member in members:
        source = member["source"]
        native = originals.get(source, {})
        if "pins" not in native:
            continue
        if len(sections) == 1:
            if record["source"] != source:
                return []
            section = sections[0]
        else:
            header = "### " + member["vi"] + "\n\n"
            matches = [part[len(header):].partition("\n\n") for part in sections if part.startswith(header)]
            matches = [body for label, sep, body in matches if sep and "源 VI SHA-256 " + source in label]
            if len(matches) != 1:
                return []
            section = matches[0]
        seen = visible_statements(section)
        if seen is None:
            continue
        pins = native["pins"]
        declared, fields = native_port_declarations(pins)
        declared = [row[:3] + [ordered_fixed_declarations(row[3])] for row in declared]
        fields = [ordered_fixed_declarations(field) for field in fields]
        ports = seen["ports"]
        # The order, all nested fields and every physical slot must agree before crediting a member.
        if (json.dumps([row[:4] for row in ports], ensure_ascii=False) != json.dumps(declared, ensure_ascii=False)
                or seen.get("fields", []) != fields):
            continue
        rules = {(v["direction"], v["slot"], v["name"]): v["rule"]
                 for v in native.get("own_connector", {}).get("positions", []) if v.get("rule")}
        confirmed = []
        for pin, row in zip(pins, ports):
            identity = (pin["direction"], pin["slot"], pin["name"])
            rule = rules.get(identity)
            recorded_rule = row[-1].get("接线") if len(row) > 4 and isinstance(row[-1], dict) else None
            confirmed.append(dict(direction=identity[0], slot=identity[1], name=identity[2],
                                  wiring=rule if rule and rule == recorded_rule else None))
        evidence.append(dict(source=source, vi=member["vi"], fields=len(fields), ports=confirmed))
    return evidence


def mark_member_interfaces(item, members):
    item["成员原接口与最终正文"] = members
    pins = {(pin["direction"], pin["slot"], pin["name"]): pin for member in members
            if member["source"] == item["source"] for pin in member["ports"]}
    for fact in item["facts"]:
        if fact["status"] != "待证":
            continue
        native = fact["native"]
        if fact["kind"] == "端子" and tuple(native[:3]) in pins:
            fact["status"] = "模型原答和交付正文的完整端口次序、槽位、类型及有序字段与原件一致"
        elif fact["kind"] == "端子接线要求":
            pin = pins.get((native["direction"], native["slot"], native["name"]))
            if pin and pin["wiring"] == native["rule"]:
                fact["status"] = "模型原答和交付正文的接线要求与原端口绑定一致"


def checked_array_defaults(archive, files, record, catalog):
    root = catalog[record["source"]]
    defaults = {name: fact for name, fact in root.get("defaults", {}).items()
                if fact.get("default_type") == "Array" and fact.get("value")}
    if not defaults:
        return []
    visible = visible_runtime_rows(archive, files, record)
    if visible is None:
        return []
    outputs = [p[2] for p in visible["ports"] if p[0] == "输出"]
    statements = reconstructed_body(visible["steps"], outputs)
    result = []
    for pin in root.get("pins", []):
        saved = defaults.get(str(pin["slot"]))
        if not saved or pin["direction"] != "input":
            continue
        assignments = [s for s in (statements or []) if isinstance(s, ast.Assign) and len(s.targets) == 1
                       and isinstance(s.targets[0], ast.Name) and s.targets[0].id == pin["name"]]
        if len(assignments) == 1 and verified_saved_default(assignments[0], pin, saved):
            if any(p[:3] == ["输入", pin["slot"], pin["name"]] and len(p) >= 5 and p[4] is None for p in visible["ports"]):
                result.append(dict(slot=pin["slot"], name=pin["name"], data_sha256=saved["data_sha256"], count=len(saved["value"])))
    return result


def mark_default_facts(item, verified):
    item["原数组缺省正文核验"] = verified
    keys = {(r["slot"], r["name"], r["data_sha256"]) for r in verified}
    for fact in item["facts"]:
        if fact["kind"] in ("输入缺省", "非空数组缺省"):
            saved = fact["native"]
            if (saved["slot"], saved["name"], saved.get("data_sha256")) in keys:
                fact["status"] = "正文分清省略和显式输入，原数组每项值及簇字段顺序一致"


def matches_wire_shape(node, schema):
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "coerce_shape"
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "_front" and len(node.args) == 2
            and not node.keywords):
        return False
    try:
        observed = ast.literal_eval(node.args[1])
        return json.loads(json.dumps(observed)) == schema
    except (ValueError, TypeError):
        return False


def checked_indicator_casts(archive, files, record, catalog):
    """Confirm the final visible write expression against both the live model reply and the original wire types."""
    root = catalog[record["source"]]
    inventory = root.get("numeric_inventory", {}).get("output_casts", [])
    outputs = {p["uid"].rsplit("::", 1)[-1]: p for p in root.get("pins", []) if p["direction"] == "output"}
    edges = [edge for edge in inventory if edge["sink"] in outputs]
    visible = visible_runtime_rows(archive, files, record) if edges else None
    if visible is None:
        return []
    writes = {row[2]: row[3] for row in visible["steps"] if row[1] == "write"}
    verified = []
    for edge in edges:
        pin = outputs[edge["sink"]]
        text = writes.get(pin["name"])
        if not text:
            continue
        node = ast.parse(text, mode="eval").body
        if matches_wire_shape(node, edge["schema"]):
            verified.append(dict(output=pin["name"], slot=pin["slot"], diagram=edge["diagram"], wire=edge["wire"],
                                 endpoints=[edge["source"], edge["sink"]], types=edge["types"], leaves=edge["leaves"], expression=text))
            if edge.get("fields"):
                verified[-1]["fields"] = edge["fields"]
    return verified


def archive_runtime_materials(runtime_root, directory, record, catalog, target, cached, folder=None):
    phase = directory.name
    if not re.fullmatch(r"responses(?:-[a-z0-9-]+)?", phase):
        raise ValueError("unrecognized validation run directory")
    workspace = record.get("workspace", phase.replace("responses", "work", 1))
    if not re.fullmatch(r"work(?:-[a-z0-9-]+)?", workspace):
        raise ValueError("invalid live workspace label")
    base = runtime_root / workspace / "{:03d}".format(record["index"])
    objects = (base / "storage" / "objects").resolve()
    objects.relative_to(runtime_root.resolve())
    receipt = re.findall(r"原始框图对照（保存图 IR）：([^\r\n]+?-ir\.json)", record["answer"])
    trees = sorted(objects.glob("*/reports/*-tree.json"))
    if record.get("material_unit"):
        unit = record["material_unit"]
        if not re.fullmatch("[a-f0-9]{32}", unit):
            raise ValueError("invalid live storage identity")
        trees = [tree for tree in trees if tree.parent.parent.name == unit]
    if receipt:
        linked = Path(receipt[-1]).resolve()
        linked.relative_to(objects)
        trees = [f for f in trees if f.parent.resolve() == linked.parent]
    if len(trees) != 1:
        return {"status": "无法唯一绑定实际请求的材料"}
    tree = trees[0]
    tree.resolve().relative_to(objects)
    files = []
    for path in sorted(tree.parent.glob("*-ir.json")):
        path.resolve().relative_to(objects)
        data = path.read_bytes()
        key = digest(data)
        if key not in cached:
            doc = json.loads(data)["ir"]
            label, source = analysis_logic(doc["vi_path"], data.decode("utf8"))
            sha = doc["body"][0]["attrs"]["source_sha256"]
            if sha not in catalog or sha not in label:
                raise ValueError("unbound runtime IR")
            statements = [ast.dump(n) for n in body(ast.parse(source)).body]
            status = runtime_program_status(doc, statements, catalog[sha])
            target.writestr("本轮IR/" + key + ".json", data)
            cached[key] = dict(source=sha, ir_sha256=key, vi=Path(doc["vi_path"]).name, status=status,
                               saved_frames=doc["body"][0]["attrs"]["saved_graph"].get("disable_frames", []))
        files.append(cached[key])
    folder = folder or "{:03d}/".format(record["index"])
    target.write(tree, folder + "实际请求调用树.json")
    matches = sorted(f["source"] for f in files) == sorted(record["closure"])
    visible_members = checked_runtime_frame_body(target, files, record, require_frames=False)
    return dict(status="闭包与执行表示一致" if matches and all(
        f["status"] == "与冻结原件的执行表示一致" for f in files) else "实际材料差异",
        tree_sha256=digest(tree.read_bytes()), files=files,
                实际材料正文可还原成员=visible_members,
                成员原接口与最终正文=checked_member_interfaces(record, visible_members, catalog),
                修复后实际模型正文语句=visible_members if any(f.get("saved_frames") for f in files) else [],
                输出数值转换正文核验=checked_indicator_casts(target, files, record, catalog),
                原数组缺省正文核验=checked_array_defaults(target, files, record, catalog))




def front_panel_bindings(front, diagram, pins):
    slots = {}
    index = -1
    for entry in front.findall(".//conPane/cons/*"):
        index = int(entry.get("index", index + 1))
        dco = entry.find("ConnectionDCO")
        if dco is not None:
            uid = dco.get("uid")
            if uid in slots:
                raise ValueError("repeated connector DCO")
            slots[uid] = index
    dc_objects = {n.get("uid"): n for n in front.iter() if n.get("class") == "fPDCO"}
    terminals = {n.get("uid"): n for n in diagram.iter() if n.get("class") == "fPTerm"}
    declared = [pin["uid"].rsplit("::", 1)[-1] for pin in pins]
    if len(set(declared)) != len(declared) or set(declared) != set(terminals):
        raise ValueError("missing or duplicated diagram panel terminal in declarations")
    result = []
    for pin in pins:
        terminal = pin["uid"].rsplit("::", 1)[-1]
        dc_uid = terminals[terminal].find("dco").attrib["uid"]
        dc = dc_objects[dc_uid]
        raw_labels = [part.findtext("textRec/text", "") for part in dc.findall("ddo/partsList/*")
                      if part.get("class") == "label" and part.findtext("partID") == "16"]
        native_label = (raw_labels[0][1:-1] if len(raw_labels) == 1 and raw_labels[0].startswith('"')
                        and raw_labels[0].endswith('"') else None)
        direction = "output" if int(dc.findtext("objFlags", "0")) & 1 else "input"
        if slots.get(dc_uid) != pin["slot"] or direction != pin["direction"]:
            raise ValueError("native panel direction or connector slot differs for " + pin["name"])
        result.append(dict(name=pin["name"], label=pin.get("label"), native_label=native_label, public_name=pin.get("public_name"),
                           direction=direction, slot=slots.get(dc_uid),
                           panel_uid=dc_uid, diagram_terminal=terminal, type_ref=dc.findtext("typeDesc")))
    if {item["panel_uid"] for item in result} != set(dc_objects) or len(dc_objects) != len(result):
        raise ValueError("mapped front panel objects differ from original panel inventory")
    if set(slots) != {item["panel_uid"] for item in result if item["slot"] is not None}:
        raise ValueError("native connector missing from the declaration inventory")
    return result


def source_with_typed_default_zeros(source, pins, defaults):
    """Reconcile saved real zero leaves in initializers using their native types and independently decoded values."""
    from lv_trans._vendor.lvkit.codegen.ast_utils import to_var_name

    def places(node, typ, value):
        if (isinstance(node, ast.Constant) and type(node.value) is int and node.value == 0
                and type(value) is float and value == 0.0 and math.copysign(1.0, value) > 0
                and (typ.get("numeric_format") or {}).get("encoding") in ("NumFloat32", "NumFloat64")):
            yield node
        elif typ["kind"] == "Cluster" and isinstance(node, ast.Call) and isinstance(value, list):
            fields = typ["fields"]
            names = [to_var_name(f["name"]) for f in fields]
            func = ast.dump(node.func)
            if (func == ast.dump(expression("_front.SimpleNamespace")) and not node.args
                    and [k.arg for k in node.keywords] == names):
                args = [k.value for k in node.keywords]
            elif (func == ast.dump(expression("_front.make_cluster")) and not node.keywords and len(node.args) == 2
                  and isinstance(node.args[0], ast.List) and ast.literal_eval(node.args[1]) == names):
                args = node.args[0].elts
            else:
                return
            if len(args) == len(fields) == len(value):
                for child, field, saved in zip(args, fields, value):
                    yield from places(child, field["type"], saved)
        elif typ["kind"] == "Array" and isinstance(node, ast.List) and isinstance(value, list) and len(node.elts) == len(value):
            leaf = _array_element(typ)
            child_type = leaf if typ["rank"] == 1 else dict(typ, rank=typ["rank"] - 1, element_type=leaf)
            for child, saved in zip(node.elts, value):
                yield from places(child, child_type, saved)

    by_name = {p["name"]: p["type"] for p in pins if p["direction"] == "input"}
    data = {p["name"]: p["value"] for p in defaults.values() if "value" in p}
    lines = [s.encode("utf8") for s in source.splitlines(True)]
    for stmt in body(ast.parse(source)).body:
        if (not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name)
                or not isinstance(stmt.value, ast.IfExp)):
            continue
        name = stmt.targets[0].id
        if (name not in by_name or name not in data or ast.dump(stmt.value.test) != ast.dump(expression(name + " is None"))
                or ast.dump(stmt.value.orelse) != ast.dump(expression(name))):
            continue
        for n in sorted(places(stmt.value.body, by_name[name], data[name]), key=lambda x: (x.lineno, x.col_offset), reverse=True):
            at = n.end_col_offset
            line = lines[n.lineno - 1]
            if line[n.col_offset:at] != b"0":
                raise ValueError("unrecognized original zero literal")
            lines[n.lineno - 1] = line[:at] + b".0" + line[at:]
    return b"".join(lines).decode("utf8")


def ordered_fixed_declarations(text):
    """Use the live descriptor order when reading archived JSON with alphabetically sorted keys."""
    def layout(m):
        def unique(pairs):
            if len(dict(pairs)) != len(pairs):
                raise ValueError("duplicate fixed-point property")
            return dict(pairs)
        raw = json.loads(m[0], object_pairs_hook=unique)
        keys = ("encoding", "width", "integer_bits", "signed")
        if set(raw) != set(keys) or raw.get("encoding") != "FixedPoint":
            return m[0]
        if type(raw["width"]) is not int or type(raw["integer_bits"]) is not int or type(raw["signed"]) is not bool:
            raise ValueError("invalid native fixed-point descriptor")
        return json.dumps({k: raw[k] for k in keys}, separators=(",", ":"))
    return re.sub(r'\{(?="(?:encoding|width|integer_bits|signed)")(?=[^{}]*"FixedPoint")[^{}]+\}', layout, text)


def source_with_connector_rules(source, connector, defaults):
    """Rebuild the declaration additions from the owner's independent Function and DCO data."""
    positions = {r["slot"]: r for r in connector["positions"] if r["kind"] != "Void"}
    lines = source.splitlines(True)
    for i, line in enumerate(lines):
        if line.startswith(("# 接口声明 ", "# 接口字段 ")):
            declaration, mark, default = line.partition("，入口缺省 ")
            line = ordered_fixed_declarations(declaration) + mark + default
            lines[i] = line
        m = re.match(r'^# 接口声明 (输入|输出) 连接板槽 (\d+) "(\w+)"', line)
        if not m:
            continue
        pos = positions[int(m[2])]
        if pos["name"] != m[3] or not pos["same_flat_type"] or m[1] != {"input": "输入", "output": "输出"}[pos["direction"]]:
            raise ValueError("connector identity differs from the panel")
        head, sep, tail = line.partition(" = ")
        if not sep or "（接线 " in head:
            raise ValueError("ambiguous saved port declaration")
        native = defaults.get(m[2], {})
        before, mark, old = tail.partition("，入口缺省 ")
        if (mark and "value" in native and ((native.get("base_type") == "String" and json.loads(old) == ""
                and isinstance(native["value"], str)) or (native.get("base_type") == "FixedPoint" and json.loads(old) is None))):
            tail = before + mark + json.dumps(native["value"], ensure_ascii=False) + ("\n" if line.endswith("\n") else "")
        lines[i] = head + "（接线 " + pos["rule"] + "）" + sep + tail
    return "".join(lines)


def source_with_panel_labels(source, panel):
    for pin in panel:
        if (pin["slot"] is None or pin["name"] != "connector_slot_" + str(pin["slot"])
                or not pin["native_label"] or pin["native_label"] == pin["name"]):
            continue
        side = "输入" if pin["direction"] == "input" else "输出"
        start = '# 接口声明 {} 连接板槽 {} "{}"'.format(side, pin["slot"], pin["name"])
        label = "（标签 " + json.dumps(pin["native_label"], ensure_ascii=False) + "）"
        if start + label not in source:
            source = source.replace(start + " = ", start + label + " = ")
    return source


def native_port_declarations(pins):
    rows = []
    fields = []
    for pin in pins:
        direction = {"input": "输入", "output": "输出"}[pin["direction"]]
        detail = pin["type"]
        rows.append([direction, pin["slot"], pin["name"], _declared_type(detail, expand=False)])
        path = direction + " " + json.dumps(pin["name"], ensure_ascii=False)
        while detail["kind"] == "Array" and detail.get("element_type"):
            path += ".元素"
            detail = _array_element(detail)
        for i, field in enumerate(detail.get("fields", ())):
            fields.append('{}.字段[{}] {} = {}'.format(path, i, json.dumps(field["name"], ensure_ascii=False),
                                                    _declared_type(field["type"])))
    return rows, fields


def native_decisions(evidence, number, source, diagrams, outputs):
    for table in json.loads(evidence.read("分支全域核验.json")):
        if table["vi"] != number or table["source"] != source or table["connector_order"] != outputs:
            continue
        rows = {}
        for decision in table["decision_classes"]:
            if decision["diagram"] not in diagrams:
                return None
            key = str(decision["board"])
            option = decision["exp"]
            by_flag = rows.setdefault(key, {})
            if option in by_flag:
                return None
            by_flag[option] = decision["outputs"]
        if any(set(v) not in ({None}, {False, True}) for v in rows.values()):
            return None
        return {k: [v[None]] if None in v else [v[False], v[True]] for k, v in rows.items()}
    return None


def trace_case_table(root, pins, header):
    """Evaluate each native integer Case and Boolean Select, retaining each cell's original wires."""
    cases = [n for n in root.iter() if n.get("class") == "select"]
    if len(cases) != 1:
        return None
    case = cases[0]
    diagrams = {d.get("uid"): d for d in root.iter() if d.get("class") == "diag"}
    order = [d.get("uid") for d in case.findall("diagramList/*")]
    pane = {p["uid"].rsplit("::", 1)[-1]: p for p in pins}
    lookup = {k.rsplit("::", 1)[-1]: header["type_pool"][v["type_id"]]
              for k, v in header["terminal_types"].items() if v.get("resolved")}
    wires = {}
    for uid, diagram in diagrams.items():
        for w in diagram.findall("signalList/*"):
            ends = [t.get("uid") for t in w.findall("termList/*")]
            for sink in ends[1:]:
                if sink in wires:
                    return None
                wires[sink] = (w.get("uid"), ends[0], uid)
    outer = root.find("root").get("uid")
    controls = [n for n in case.iter("dco") if n.get("class") == "caseSel"]
    if len(controls) != 1:
        return None
    ctrl = controls[0]
    select_wire, integer_input, area = wires[ctrl.findall("termList/*")[-1].get("uid")]
    if area != outer or integer_input not in pane or pane[integer_input]["direction"] != "input":
        return None
    default = int(case.findtext("SelectDefaultCase", "0"), 16)
    classes = {}
    for label in case.findall("SelectRangeArray32/*"):
        lo, hi = (int(label.findtext(k, "0")) for k in ("start", "end"))
        if lo != hi or any(int(label.findtext(k, "0")) for k in ("startRangeType", "endRangeType")):
            return None
        if str(lo) in classes:
            return None
        classes[str(lo)] = int(label.findtext("diagramIdx", "0"))
    classes["default"] = default
    tunnels = {}
    for t in case.iter("dco"):
        if t.get("class") == "selTun":
            terms = [n.get("uid") for n in t.findall("termList/*")]
            if len(terms) != len(order) + 1:
                return None
            tunnels[terms[-1]] = terms[:-1]
    constants = {t.get("uid"): t.findtext("dco/ConstValue") for t in root.iter() if t.find("dco/ConstValue") is not None}
    selects = {}
    for n in root.iter():
        if n.get("class") == "prim":
            terms = [t.get("uid") for t in n.findall("termList/*")]
            if n.findtext("primResID") != "1516" or len(terms) != 4:
                return None
            selects[terms[0]] = (n.get("uid"), terms[1:])
    choices = (False, True) if any(p["direction"] == "input" and p["type"]["kind"] in ("Bool", "Boolean")
                                   for p in pins) else (None,)
    rows, proven_wires, proven_constants, proven_prims = {}, set(), set(), set()
    for key, frame in classes.items():
        values = []
        if not 0 <= frame < len(order):
            return None
        for option in choices:
            cells = []
            for target, pin in pane.items():
                if pin["direction"] != "output":
                    continue
                w, outer_term, scope = wires[target]
                if scope != outer or outer_term not in tunnels:
                    return None
                next_term = tunnels[outer_term][frame]
                leaf_wire, source, scope = wires[next_term]
                if scope != order[frame]:
                    return None
                path = [select_wire, w, leaf_wire]
                if source in selects:
                    prim, (if_false, flag, if_true) = selects[source]
                    flag_wire, inner, scope = wires[flag]
                    if scope != order[frame]:
                        return None
                    links = [outer_term for outer_term, inner_terms in tunnels.items() if inner_terms[frame] == inner]
                    if len(links) != 1 or option is None:
                        return None
                    input_wire, flag_terminal, scope = wires[links[0]]
                    if scope != outer or pane[flag_terminal]["type"]["kind"] not in ("Boolean", "Bool"):
                        return None
                    val_wire, source, scope = wires[if_true if option else if_false]
                    if scope != order[frame]:
                        return None
                    proven_prims.add(prim)
                    path.extend([flag_wire, input_wire, val_wire])
                numeric = lookup.get(source, {}).get("numeric_format", {})
                if (numeric.get("encoding") != "NumInt16" or source not in constants
                        or not re.fullmatch("[0-9a-fA-F]{4}", constants[source])):
                    return None
                value = int.from_bytes(bytes.fromhex(constants[source]), "big", signed=True)
                cells.append(dict(slot=pin["slot"], value=value, wires=path, constant_terminal=source))
                proven_constants.add(source)
                proven_wires.update(path)
            values.append(cells)
        rows[key] = values
    return rows, proven_wires, proven_constants, proven_prims, ctrl.get("uid")


def source_with_case_labels(source, native_xml, pins):
    if "# 原图整数 Case 标签 " in source:
        return source
    pane = [dict(arg_name=p["name"], uid=p["uid"], direction=p["direction"], type=p["type"]) for p in pins]
    labels = scalar_case_labels(native_xml, pane)
    if labels is None:
        return source
    marker = "# 原图整数 Case 标签 " + json.dumps(labels, ensure_ascii=False, separators=(",", ":")) + "\n"
    return source.replace("# 直接调用的 VI：", marker + "# 直接调用的 VI：", 1)


def answer_locations(recorded, facts, statements):
    """Retain navigable quotations for unstructured prose without certifying a keyword match."""
    lines = recorded["answer"].splitlines()
    indices = {}
    tokens = re.compile(r"(?<!\w)[a-z_]\w*(?!\w)", re.I)
    for number, line in enumerate(lines, 1):
        for key in set(tokens.findall(line)):
            indices.setdefault(key.casefold(), []).append(number)
    for fact in facts:
        if fact["kind"] == "端子":
            key = fact["native"][2]
        elif fact["kind"] == "输出接线" and isinstance(fact["native"][3], str):
            key = fact["native"][3]
        else:
            continue
        hits = indices.get(key.casefold(), [])
        if hits:
            fact["同名正文行_仅定位"] = hits[:12]
    for stmt in statements:
        source = stmt["source"].strip()
        if len(source) < 16 or not source:
            continue
        hits = [number for number, line in enumerate(lines, 1) if source in line]
        if hits:
            stmt["原句正文行_仅定位"] = hits


def visible_halfword_order(text, localized=True):
    """Locate explicit half-word assignments, preserving contradictory or uncertain claims."""
    source = r"(?<![a-z])(?:ip[ _]+)?(?P<source>selector|index)(?:[ _]+array)?(?:\[(?:i|\d*:?)\])*"
    side = r"(?P<side>[高低])半字"
    first = re.compile(source + r"(?:\s*\))?\s*(?:值置|放在|放入|→|作为|占)?\s*" + side)
    second = re.compile(side + r"(?:\s*(?:=|←|取自|为|是)\s*|\s+)(?:u16\(\s*)?" + source)
    narrowed = re.compile(source + r"[^；;，,、。]{0,48}?取低\s*16\s*位(?:作|作为)" + side)
    position = re.compile(source + r"\s*(?P<negative>不)?(?:位于|在)\s*" + side + r"(?=[\s，,、。；;）：:]|$)")
    # Parentheses inside a conversion call may contain commas, so recognize the source and final role
    # across that call only when this clause names exactly one Selector/Index.
    shift = re.compile(r"(selector|index)\s*低\s*16\s*位\s*<<\s*16\s*\)?\s*\|\s*(selector|index)\s*低\s*16\s*位")
    join = re.compile(r"\bjoin numbers\(\s*(selector|index)\s*低\s*16\s*位\s*[,，]\s*"
                      r"(selector|index)\s*低\s*16\s*位\s*[,，]\s*16\s*\)")
    doubtful = re.compile(r"并非|不是|不应|不对|错误|假设|未核实|未确认|是否|[?？]")
    found = []
    for i, line in enumerate(text.splitlines(), 1):
        normalized = line.casefold().replace("*", "").replace("`", "").replace("_", " ")
        pairs = {(m["side"], m["source"]) for rx in (first, second, narrowed) for m in rx.finditer(normalized)}
        assignments = list(position.finditer(normalized)) if localized else []
        pairs.update((m["side"], m["source"]) for m in assignments)
        for clause in re.split(r"[；;。]", normalized):
            role = re.search(r"取低\s*16\s*位(?:作|作为)\s*" + side, clause)
            names = set(re.findall(r"(?<![a-z])(selector|index)(?![a-z])", clause))
            if role and len(names) == 1:
                pairs.add((role["side"], next(iter(names))))
        for m in shift.finditer(normalized):
            pairs.update((("高", m[1]), ("低", m[2])))
        if localized:
            for m in join.finditer(normalized):
                pairs.update((("高", m[1]), ("低", m[2])))
        if pairs:
            found.append(dict(line=i, text=line, roles=sorted([list(p) for p in pairs]),
                              uncertain=bool(doubtful.search(normalized) or any(m["negative"] for m in assignments))))
    return found


def selector_halfword_receipt(record, localized=True):
    visible = visible_halfword_order(record.get("answer", ""), localized)
    expected = {("高", "selector"), ("低", "index")}
    def exact(rows):
        if any(row["uncertain"] or not {tuple(v) for v in row["roles"]} <= expected for row in rows):
            return False
        for i, row in enumerate(rows):
            roles = {tuple(v) for v in row["roles"]}
            if i + 1 < len(rows) and rows[i + 1]["line"] == row["line"] + 1:
                roles.update(tuple(v) for v in rows[i + 1]["roles"])
            if roles == expected:
                return True
        return False
    turns = [i + 1 for i, t in enumerate(record.get("turns", [])) if t.get("text") and exact(visible_halfword_order(t["text"], localized))]
    return dict(正文明确指派=visible, 原答轮次=turns, 高位Selector低位Index=bool(exact(visible) and turns))


def explicit_sgl_products(text, localized=True):
    """Decode only complete, parenthesized formulas whose outer product uses the AO coefficient."""
    def read(n, output_input):
        if localized and isinstance(n, ast.Name) and n.id in ("limit_max", "limit_min"):
            return ("input", "limit" if n.id == output_input else n.id)
        if localized and isinstance(n, ast.Name) and n.id == "限值":
            return ("input", "limit")
        if isinstance(n, ast.Name) and n.id in ("limit", "x", "scale"):
            return ("literal", (1.0).hex()) if n.id == "scale" else ("input", "limit")
        if isinstance(n, ast.Constant) and type(n.value) in (int, float):
            return ("literal", float(n.value).hex())
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "sgl" and len(n.args) == 1 and not n.keywords:
            return ("sgl", read(n.args[0], output_input))
        if isinstance(n, ast.BinOp) and type(n.op) in (ast.Div, ast.Mult, ast.Add):
            op = {ast.Div: "div", ast.Mult: "mul", ast.Add: "add"}[type(n.op)]
            left, right = read(n.left, output_input), read(n.right, output_input)
            return left if op == "div" and right == ("literal", (1.0).hex()) else float_operation(op, [left, right])
        raise ValueError("outside explicit AO formula")

    result = []
    for line in text.splitlines():
        if "3276.75" not in line:
            continue
        for hit in re.finditer(r"(?<![\w.])sgl\s*\(", line):
            depth = 1
            for end in range(hit.end(), len(line)):
                depth += (line[end] == "(") - (line[end] == ")")
                if depth == 0:
                    break
            else:
                continue
            raw = line[hit.start():end + 1]
            if "3276.75" not in raw:
                continue
            try:
                assignment = re.search(r"\b(limit_max|limit_min)_out\s*=\s*$", line[:hit.start()])
                formula = read(expression(raw.replace("×", "*").replace("÷", "/")),
                               assignment[1] if assignment else None)
            except (ValueError, SyntaxError):
                continue
            if formula[:1] == ("sgl",) and formula[1][:2] == ("mul", ("literal", (3276.75).hex())):
                result.append((raw, formula))
    return result


def ao_limit_formula_in_answer(root, slots, types, children, recorded, localized=True):
    scale = [p for p in slots if p["child"] == "Mapping_Trans_Common_Change_AO_Limit_For_16vAO.vi" and p["side"] == "input"
             and p["name"] == "scale" and p["connector_type_matches"]]
    if len(scale) != 1:
        return None
    pin = scale[0]
    source = pin["ends"][0]
    nodes = {n.get("uid"): n for n in root.iter() if n.get("class") and n.get("uid")}
    native = children.get(pin["source"], {}).get("float_expressions")
    if (not native or len(native) != 2 or nodes[source].findtext("dco[@class='bDConstDCO']/ConstValue") != "3F800000"
            or types.get(source, {}).get("numeric_format", {}).get("encoding") != "NumFloat32"):
        return None
    def unit_scale(e):
        if e[0] == "input":
            return ("literal", (1.0).hex()) if e[1] == "scale" else ("input", "limit")
        if e[0] == "literal":
            return e
        args = [unit_scale(x) for x in e[1:]]
        return args[0] if e[0] == "div" and args[1] == ("literal", (1.0).hex()) else float_operation(e[0], args)

    def inputs(expr):
        if expr[0] == "input":
            return {expr[1]}
        return set().union(*(inputs(x) for x in expr[1:] if isinstance(x, tuple)))
    names = {(name, slot): inputs(v) for (name, slot), v in native.items()}
    if names != {("limit_max_out", 2): {"limit_max", "scale"}, ("limit_min_out", 1): {"limit_min", "scale"}}:
        return None
    expected = [unit_scale(v) for v in native.values()]
    if expected[0] != expected[1]:
        return None
    complete = recorded and observed_completion(recorded)
    formulas = explicit_sgl_products(recorded["answer"], localized) if complete else []
    turns = [i + 1 for i, t in enumerate(recorded["turns"] if complete else ()) if t.get("text") and any(
        v == expected[0] for _, v in explicit_sgl_products(t["text"], localized))]
    return dict(父调用=pin["node"], 比例接线=pin["wire"], 常量端=source, 比例常量原字节="3F800000",
                两输出逐级精度=expected[0], 用户正文公式=[dict(原文=raw, 与原件一致=v == expected[0]) for raw, v in formulas],
                模型原答可定位轮次=turns, 正文明确包含正确逐级舍入=bool(formulas and all(v == expected[0] for _, v in formulas) and turns))


def check_packed_index(evidence, native_xml, recorded, pins=None):
    name = "AO高低半字原接线.json"
    if name not in evidence.namelist():
        return None
    truth = json.loads(evidence.read(name))
    if truth["source"] != recorded["source"]:
        return None
    nodes = {n.get("uid"): n for n in native_xml.iter() if n.get("class") and n.get("uid")}
    join = nodes[truth["join"]]
    if join.findtext("primResID") != truth["join_resID"]:
        raise ValueError("native Join type differs")
    wires = {uid: [t.get("uid") for t in node.findall("termList/*")]
             for uid, node in nodes.items() if node.get("class") == "signal"}
    owners = {t.get("uid"): node for node in nodes.values() if node.get("class") in ("prim", "mux", "nMux")
              for t in node.findall("termList/*")}
    signals = {t: ends for ends in wires.values() for t in ends}
    def params(node):
        return {t.findtext("dco/parmIndex", "0"): t.get("uid") for t in node.findall("termList/*")}
    def require(ok, message):
        if not ok:
            raise ValueError("native AO " + message)
    operands = truth["operands"]
    cluster_source, field_input = wires[truth["cluster_source_wire"]]
    require(nodes[cluster_source].get("class") == "fPTerm", "cluster source is not a front panel terminal")
    if pins is not None:
        matches = [p for p in pins if p["uid"].rsplit("::", 1)[-1] == cluster_source and p["direction"] == "input"
                   and p["slot"] == truth["input_slot"] and p["name"] == truth["input"]]
        require(len(matches) == 1, "source connector name, slot or direction differs")
        declared = matches[0]["type"]["fields"]
        for operand in operands.values():
            entry = declared[operand["field_index"]]
            shape = entry["type"]
            require(entry["name"] == operand["field"] and shape["kind"] == "Array" and shape["rank"] == 1
                    and shape["element_type"]["numeric_format"]["encoding"] == operand["source_encoding"] == "NumInt32",
                    "source cluster field or element type differs")
    for side, slot in (("high", "2"), ("low", "1")):
        operand = operands[side]
        outer, inner, into_join = (wires[w] for w in operand["wires"])
        field = nodes[operand["unbundle"]]
        unbundle = owners[field.get("uid")]
        tunnel = nodes[operand["loop_tunnel"]]
        cast = nodes[operand["cast"]]
        cast_params = params(cast)
        require(unbundle.get("class") == "nMux" and owners[field_input] is unbundle
                and nodes[field_input].find("dco").get("uid") == unbundle.find("dcoAgg").get("uid")
                and int(field.findtext("dco/i", "0")) == operand["field_index"], "cluster field binding differs")
        require(outer[0] == field.get("uid") and [inner[0], outer[1]] == [t.get("uid") for t in tunnel.findall("termList/*")]
                and tunnel.get("class") == "lpTun" and tunnel.findtext("TunnelType") == "01", "indexing tunnel differs")
        require(cast.findtext("primResID") == operand["cast_resID"] == "1144" and cast_params["1"] in inner[1:]
                and into_join[0] == cast_params["0"] and params(join)[slot] == operand["join_pin"]
                and operand["join_pin"] in into_join[1:], "U16 to Join operand differs")
    bundle = nodes[truth["record_bundle"]]
    fields = [t.get("uid") for t in bundle.findall("termList/*") if t.find("dco") is not None
              and t.find("dco").get("class") == "mxDCO" and not int(t.findtext("dco/objFlags", "0")) & 1]
    packed = wires[truth["packed_value_wire"]]
    require(bundle.get("class") == "mux" and packed[0] == params(join)["0"] and fields[0] in packed[1:],
            "packed value does not reach record field 0")
    sentinel_source = truth["index_sentinel"]
    equal = nodes[sentinel_source["equal_node"]]
    comparison = params(equal)
    const_uid = signals[comparison["1"]][0]
    require(equal.findtext("primResID") == "1102" and comparison["2"] in wires[operands["low"]["wires"][-1]][1:]
            and nodes[const_uid].find("dco").get("uid") == sentinel_source["constant_dco"]
            and nodes[const_uid].findtext("dco/ConstValue") == "FFFF", "low-half sentinel comparison differs")
    flag = wires[sentinel_source["result_wire"]]
    require(flag == [comparison["0"]] + sentinel_source["select_inputs"], "sentinel consumers differ")
    selected_fields = []
    for terminal in flag[1:]:
        select = owners[terminal]
        roles = params(select)
        require(select.findtext("primResID") == "1516" and roles["2"] == terminal
                and nodes[signals[roles["3"]][0]].findtext("dco/ConstValue") == "7FFF", "true limit differs")
        result_ends = signals[roles["0"]]
        require(result_ends[0] == roles["0"] and len(result_ends) == 2 and result_ends[1] in fields, "limit write differs")
        selected_fields.append(fields.index(result_ends[1]))
    require(sorted(selected_fields) == [3, 4], "upper and lower limit destinations differ")
    text = recorded["turns"][-1]["text"]
    if not text or text not in recorded["answer"]:
        return None
    sentinel = {}
    sample = []
    locations = []
    for i, line in enumerate(text.splitlines(), 1):
        row = [v.strip().strip("`").lower() for v in line.strip().strip("|").split("|")]
        if len(row) == 3 and row[0] in ("-1", "131070", "131071"):
            sentinel.setdefault(row[0], []).append(row[1:])
        if len(row) == 4 and row[:2] == ["0x8000", "0x0001"]:
            bits = row[2].replace("（", "(").replace("）", ")").replace(" ", "")
            sample.append([bits, row[3]])
        if re.search(r"join_numbers|高半字|高\s*16\s*位", line, re.I):
            locations.append([i, line])
    return dict(原图操作数=operands, 原输入端子=cluster_source, 拼接写入原线=packed, 哨兵真值=32767,
                哨兵写入字段=sorted(selected_fields), 正文原句位置=locations,
                低半字哨兵样例一致=sentinel == {"-1": [["65535", "true"]], "131070": [["65534", "false"]],
                                           "131071": [["65535", "true"]]},
                最高位置位样例一致=len(sample) == 1 and sample[0][0] in ("0x80000001", "0x80000001(2147483649)")
                and sample[0][1] == str(int.from_bytes(bytes.fromhex("80000001"), "big", signed=True)))


def packed_interfaces(root, header, record):
    """Trace the caller's connected slots independently of the configured return order."""
    results = []
    types = header["terminal_types"]
    for call in header.get("external_calls", []):
        prefix, uid = call["call_uid"].rsplit("::", 1)
        node = next(n for n in root.iter() if n.get("uid") == uid and n.get("class") in ("iUse", "polyIUse"))
        member = node.findtext("label/textRec/text", "").strip('"')
        if member != call["saved_path"].rsplit("/", 1)[-1]:
            raise ValueError("Packed member label differs from saved target")
        diagram = next(d for d in root.iter() if d.get("class") == "diag" and
                       any(n.get("uid") == uid for n in d.findall("nodeList/*")))
        wires = [(w.get("uid"), [t.get("uid") for t in w.findall("termList/*")])
                 for w in diagram.findall("signalList/*")]
        rows = []
        for term in node.findall("termList/*"):
            terminal = term.get("uid")
            bound = [(wire, ends) for wire, ends in wires if terminal in ends]
            if not bound:
                continue
            if len(bound) != 1:
                raise ValueError("Ambiguous external terminal wire")
            wire, ends = bound[0]
            dco = term.find("dco")
            slot = int(dco.findtext("paramIdx", "0"))
            side = "output" if ends[0] == terminal else "input"
            if (side == "output") != bool(int(dco.findtext("objFlags", "0")) & 1):
                raise ValueError("Packed terminal direction differs from wiring")
            details = {}
            for end in ends:
                t = types.get(prefix + "::" + end, {})
                details[end] = header["type_pool"].get(t.get("type_id")) if t.get("resolved") else None
            row = dict(direction=side, slot=slot, terminal=terminal, native_type=dco.findtext("typeDesc"),
                       wire=wire, ends=ends, types=details)
            row["端点同型"] = all(detail is not None and detail == details[terminal] for detail in details.values())
            peer_terms = ends[1:] if side == "output" else ends[:1]
            peers = []
            for peer in peer_terms:
                for owner in root.iter():
                    if owner.get("class") not in ("iUse", "mux"):
                        continue
                    other = next((t for t in owner.findall("termList/*") if t.get("uid") == peer), None)
                    if other is None:
                        continue
                    if owner.get("class") == "iUse":
                        peers.append("{} 槽 {}".format(owner.findtext("label/textRec/text", "").strip('"'),
                                                      int(other.findtext("dco/paramIdx", "0"))))
                    else:
                        order = [ref.get("uid") for ref in owner.findall("dcoList/*")]
                        agg = owner.find("dcoAgg")
                        if agg is None or other.find("dco").get("uid") not in order:
                            continue
                        position = order.index(other.find("dco").get("uid"))
                        agg_term = next(t for t in owner.findall("termList/*") if
                                        t.find("dco").get("uid") == agg.get("uid") and t.find("dco").get("class"))
                        desc = types[prefix + "::" + agg_term.get("uid")]
                        fields = header["type_pool"][desc["type_id"]]["fields"]
                        peers.append("簇字段[{}] {}".format(position, fields[position]["name"]))
            row["相连端"] = peers
            def matches_line(line):
                direction = "输出" if side == "output" else "输入"
                declaration = _declared_type(details[terminal]) if details[terminal] else "未解析"
                if len(declaration) > 400:
                    declaration = _declared_type(details[terminal], expand=False) + "，原端子 " + row["native_type"]
                return all(token in line for token in
                           [member, call["contract"]["function"], direction + "槽 " + str(slot) + "，", declaration,
                            "图 {} 接线 {}，".format(diagram.get("uid"), wire), ends[0] + " → " + "、".join(ends[1:])] + peers)
            final = record["answer"] if record and record["status"] == "completed" else ""
            model = (record["turns"][-1]["text"] if final and record["turns"] and
                     record["turns"][-1]["finish"] in ("stop", "end_turn", "stop_sequence") else "")
            row["最终正文明示"] = any(matches_line(line) for line in final.splitlines())
            row["模型原答明示"] = any(matches_line(line) for line in model.splitlines())
            if details[terminal]:
                full_type = _declared_type(details[terminal])
                complete = member + " " + row["native_type"] + " = " + full_type
                row["最终正文完整类型"] = row["最终正文明示"] and (len(full_type) <= 400 or complete in final)
                row["模型原答完整类型"] = row["模型原答明示"] and (len(full_type) <= 400 or complete in model)
            else:
                row["最终正文完整类型"] = row["模型原答完整类型"] = False
            rows.append(row)
        for side in ("input", "output"):
            if sorted(r["slot"] for r in rows if r["direction"] == side) != sorted(call["contract"][side + "s"]):
                raise ValueError("Packed call's connected slots differ from contract")
        results.append(dict(member=member, function=call["contract"]["function"], diagram=diagram.get("uid"),
                            call_uid=uid, return_slots=call["contract"]["outputs"], pins=rows))
    return results


def original_rsrc(vi_bytes):
    from lv_trans._vendor.lvkit.extractor import _make_read_po, labview_text_encoding
    from lv_trans._vendor.pylabview.LVrsrcontainer import VI
    stream = io.BytesIO(vi_bytes)
    stream.name = "frozen.vi"
    return VI(_make_read_po(raw_connectors=False), rsrc_fh=stream, text_encoding=labview_text_encoding())


def implicit_default_value(desc, flat, detail, trail=()):
    """Interpret an unfilled, type-matched data-space entry for variable arrays and simple values."""
    while desc is not None and (desc.get("TypeID") is not None or desc.get("Type") == "TypeDef"):
        if id(desc) in trail:
            raise ValueError("recursive default type")
        trail += (id(desc),)
        desc = flat[int(desc.get("TypeID"))] if desc.get("TypeID") is not None else desc.find("TypeDesc")
    if desc is None or id(desc) in trail or desc.find("DefaultData") is not None:
        raise ValueError("unknown default type")
    kind = desc.get("Type")
    if kind == detail.get("kind"):
        if kind == "Array" and desc.findall("Dimension") and len(desc.findall("Dimension")) == detail.get("rank"):
            if all(int(dim.get("FixedSize", "0"), 0) == 0xffffff for dim in desc.findall("Dimension")):
                return []
        if kind == "String":
            return ""
        if kind == "Boolean":
            return False
        if kind == "Cluster":
            def field_label(ref):
                child = flat[int(ref.get("TypeID"))] if ref.get("TypeID") is not None else ref
                while child is not None and not child.get("Label") and child.get("Type") == "TypeDef":
                    child = child.find("TypeDesc")
                return child.get("Label") if child is not None else None
            refs, fields = desc.findall("TypeDesc"), detail.get("fields", [])
            if len(refs) == len(fields) and all(field_label(ref) == field["name"] for ref, field in zip(refs, fields)):
                return [implicit_default_value(ref, flat, field["type"], trail + (id(desc),)) for ref, field in zip(refs, fields)]
    fmt = detail.get("numeric_format") or {}
    if (kind == fmt.get("encoding") == "FixedPoint" and desc.get("DataVersion") == "1"
            and int(desc.get("Field1E", "0")) == fmt.get("width") and int(desc.get("Field20", "0")) == fmt.get("integer_bits")
            and desc.get("DataEncoding") in ("0", "1") and (desc.get("DataEncoding") == "1") is fmt.get("signed")):
        return 0.0
    if kind and kind == detail.get("numeric_format", {}).get("encoding") and re.fullmatch(r"Num(?:U?Int|Float)(?:8|16|32|64)", kind):
        return 0.0 if "Float" in kind else 0
    raise ValueError("unsupported implicit saved default")


def saved_panel_defaults(vi, front, pins, bindings, type_table=None):
    """Bind each connector input to its original fPDCO and, when present, its DFDS default data entry."""
    from lv_trans._vendor.lvkit.parser.utils import decode_xml_entities_to_bytes, strip_surrounding_quotes
    from lv_trans._vendor.pylabview.LVparts import DCO, DSINIT

    controls = {d.get("uid"): d for d in front.iter() if d.get("class") == "fPDCO"}
    order = [node.get("uid") for node in front.findall("root/ddoList/*")]
    ports = {p["name"]: p for p in pins if p["direction"] == "input"}
    owners = {b["panel_uid"]: b for b in bindings if b["direction"] == "input"}
    result = {}
    for pos, uid in enumerate(order):
        control = controls[uid]
        binding = owners.get(uid)
        if binding is None:
            continue
        slot = binding["slot"]
        raw = control.findtext("DefaultData")
        payload = decode_xml_entities_to_bytes(strip_surrounding_quotes(raw)) if raw else None
        key = str(slot) if slot is not None else "panel:" + uid
        result[key] = dict(slot=slot, index=pos, panel_uid=uid, name=binding["name"], status="默认数据待核",
                                 panel_sha256=digest(payload) if payload is not None else None)
    fills = vi.get_one_of("DFDS")
    tm = vi.get_one_of("TM80")
    if fills is None or tm is None or not result:
        return result
    fills.parseData()
    section = fills.sections[fills.active_section_num]
    initializers = [d for d in section.content if d.td.purpose == "DSInit settings array"]
    if section.parse_failed or len(initializers) != 1 or initializers[0].value[DSINIT.nDCOs].value != len(order):
        return result
    base = tm.getMinTypeId()
    table_reference = initializers[0].value[DSINIT.fpdcoTableTMI].value
    table_id = base + (table_reference & 0xffffff)
    table = fills.getDFForTypeId(table_id)
    if table is None or table.td.purpose != "Table of Front Panel DCOs":
        candidates = [d for d in section.content if d.td.purpose == "Table of Front Panel DCOs" and len(d.value) == len(order)]
        if len(candidates) != 1:
            return result
        table = candidates[0]
    if len(table.value) != len(order):
        return result
    flat, top, shift = type_table if type_table is not None else heap_type_table(vi)
    by_index = {v["index"]: v for v in result.values()}
    declared = {entry.index for entry, _ in fills.getTypeMapWithDefltData()}
    entries = {entry.index: entry for entry in tm.getTypeMap()}
    for row in table.value:
        meta = {key: field.value for (key, _), field in zip(DCO._fields_, row.value)}
        slot = meta["conNum"]
        entry = by_index.get(meta["dcoIndex"])
        if (entry is None or meta["isIndicator"] or meta["defaultDataTMI"] < 0
                or (slot if slot >= 0 else None) != entry["slot"]):
            continue
        # Both TMI references address the same segment; the absolute table index anchors its offset.
        default_reference = meta["defaultDataTMI"]
        if default_reference >> 24 != table_reference >> 24:
            continue
        type_id = table.index - (table_reference & 0xffffff) + (default_reference & 0xffffff)
        desc = entries.get(type_id)
        if desc is None or desc.td is None:
            continue
        kind = desc.td.fullType().name
        entry.update(default_type=kind, type_map_index=type_id, type_map_flags=desc.flags, dco_table=table.index,
                     table_reference=table_reference, default_reference=default_reference)
        ref = re.fullmatch(r"TypeID\((\d+)\)", owners[entry["panel_uid"]]["type_ref"] or "")
        typed = top.get(type_id)
        if not ref or typed is None or typed != top.get(shift + int(ref[1]) - 1):
            entry["status"] = "默认数据类型与前面板声明尚未绑定"
            continue
        desc_xml = flat[typed]
        while desc_xml is not None and desc_xml.get("Type") == "TypeDef":
            desc_xml = desc_xml.find("TypeDesc")
        base_kind = desc_xml.get("Type") if desc_xml is not None else None
        entry.update(panel_flat_type=typed, base_type=base_kind)
        fill = fills.getDFForTypeId(type_id)
        if fill is not None:
            payload = fill.prepareRSRCData()
            entry.update(size=len(payload), data_sha256=digest(payload))
            if entry["panel_sha256"] is not None and entry["panel_sha256"] != entry["data_sha256"]:
                entry["status"] = "面板原字节与数据空间默认填充存在差异"
                continue
            entry["status"] = "有原始默认填充值"
            try:
                entry["value"] = original_fill_value(fill)
            except (TypeError, ValueError):
                pass
        elif type_id not in declared and entry["panel_sha256"] is None:
            entry["status"] = "数据空间和面板均无显式默认填充"
            try:
                entry["value"] = implicit_default_value(desc_xml, flat, ports[entry["name"]]["type"])
            except ValueError:
                pass
    return result


def bind_native_panel_readback(number, sha, front, pins, panel, table, defaults, rows):
    """Accept a fresh LabVIEW front-panel read only when its saved UID, type and value also agree."""
    flat, top, shift = table
    by_slot = {(p["slot"], p["name"]): p for p in pins if p["direction"] == "input"}
    controls = {c.get("uid"): c for c in front.iter() if c.get("class") == "fPDCO"}
    by_uid = {p["panel_uid"]: p for p in panel}
    used = set()
    for row in rows:
        slot = row["slot"]
        key = slot, row["name"]
        matches = [p for p in defaults.values() if (p["slot"], p["name"]) == key]
        native = matches[0] if len(matches) == 1 else None
        pin = by_slot.get(key)
        if (row["index"] != number or row["sha256"] != sha or key in used or not native or not pin
                or native["status"] != "默认数据待核" or native["name"] != row["name"] or pin.get("label") != row["label"]):
            raise ValueError("native initial-value readback refers to a different input")
        ctl = controls[native["panel_uid"]]
        ref = re.fullmatch(r"TypeID\((\d+)\)", ctl.findtext("typeDesc", ""))
        if not ref or by_uid[native["panel_uid"]]["slot"] != slot:
            raise ValueError("input UID or type missing from native readback")
        tid = top[shift + int(ref[1]) - 1]
        desc = flat[tid]
        if ctl.find("DefaultData") is None:
            value = implicit_default_value(desc, flat, pin["type"])
        else:
            from lv_trans._vendor.lvkit.parser.utils import decode_xml_entities_to_bytes, strip_surrounding_quotes
            raw = decode_xml_entities_to_bytes(strip_surrounding_quotes(ctl.findtext("DefaultData")))
            if (desc.get("Type") != pin["type"]["kind"] or desc.get("Type") != "String"
                    or len(raw) < 4 or int.from_bytes(raw[:4], "big") != len(raw) - 4):
                raise ValueError("native panel readback lacks a supported byte-level witness")
            value = raw[4:].decode("latin-1")
        if json.dumps(value, ensure_ascii=False) != json.dumps(row["value"], ensure_ascii=False):
            raise ValueError("LabVIEW initial value differs from independently decoded control")
        native.update(value=value, panel_flat_type=tid, status="前面板原声明及 LabVIEW 同源副本初值回读一致")
        used.add(key)


def original_fill_value(fill):
    kind = fill.td.fullType().name
    value = fill.value
    if kind == "TypeDef" and len(value) == 1:
        return original_fill_value(value[0])
    if kind == "Array":
        dims = fill.dimensions
        if not 1 <= len(dims) <= 32 or any(type(d) is not int or d < 0 for d in dims) or math.prod(dims) != len(value):
            raise ValueError("invalid native default array dimensions")
        if len(dims) == 1:
            return [original_fill_value(v) for v in value]
        if sum(math.prod(dims[:i]) for i in range(1, len(dims))) > max(100000, len(value)):
            raise ValueError("native array exceeds the verification allocation limit")
        items = iter(value)
        def dimension(depth):
            if depth == len(dims):
                return original_fill_value(next(items))
            return [dimension(depth + 1) for _ in range(dims[depth])]
        return dimension(0)
    if kind == "Cluster":
        return [original_fill_value(v) for v in value]
    if kind == "String" and isinstance(value, bytes):
        return value.decode("ascii") if value.isascii() else {"LabVIEW字符串原字节": value.hex()}
    if kind == "Path" and getattr(value, "ident", None) == b"PTH0" and value.tpval == 0:
        parts = value.content
        if parts and re.fullmatch(b"[A-Za-z]", parts[0]) and all(part.isascii() for part in parts):
            return parts[0].decode("ascii") + ":/" + "/".join(part.decode("ascii") for part in parts[1:])
    if kind == "Boolean":
        return bool(value)
    if isinstance(value, int) or isinstance(value, float) and math.isfinite(value):
        return value
    raise ValueError("unsupported saved default value")


def original_unused_records(root):
    """Resolve both loop tunnel members against all original wires, including other diagram scopes."""
    defined = {node.get("uid"): node for node in root.iter() if node.get("class") and node.get("uid")}
    wires = {}
    for signal in root.findall(".//signalList/*"):
        terminals = [t.get("uid") for t in signal.findall("termList/*")]
        for uid in terminals:
            wires[uid] = (signal.get("uid"), terminals)
    records = []
    for diagram in (node for node in root.iter() if node.get("class") == "diag"):
        scope = diagram.get("uid")
        for ref in diagram.findall("nodeList/*"):
            node = defined.get(ref.get("uid"))
            if node is None:
                continue
            for terminal in node.findall("termList/*"):
                uid = terminal.get("uid")
                ref = terminal.find("dco")
                dco = defined.get(ref.get("uid")) if ref is not None else None
                if dco is None:
                    continue
                if node.get("class") == "sRN" and dco.get("class") == "bDConstDCO" and uid not in wires:
                    raw = dco.findtext("ConstValue")
                    if raw is not None:
                        record = dict(scope=scope, terminal=uid, type_ref=dco.findtext("typeDesc"),
                                      raw=bytes.fromhex(raw).hex())
                        record["text"] = "图 {scope} 中的常量端子 {terminal} 未接线，类型 {type_ref}，保存字节 {raw}。".format(**record)
                        records.append(record)
                if node.get("class") not in ("forLoop", "whileLoop") or dco.get("class") != "lpTun":
                    continue
                members = [t.get("uid") for t in dco.findall("termList/*")]
                incoming = wires.get(uid)
                if (incoming and uid in incoming[1][1:] and len(members) == 2
                        and members[-1] == uid and members[0] not in wires):
                    record = dict(scope=scope, loop=node.get("uid"), loop_kind=node.get("class"), wire=incoming[0],
                                  driver=incoming[1][0], outer=uid, inner=members[0], endpoints=incoming[1])
                    record["text"] = ("图 {scope} 的接线 {wire} 从端子 {driver} 接入 {loop_kind} {loop} 的外端子 {outer}，"
                                      "内端子 {inner} 未接线。").format(**record)
                    records.append(record)
    return records


def storage_schema(schema):
    if schema[0] == "scalar":
        return tuple(schema)
    if schema[0] == "array":
        return ("array", storage_schema(schema[1]))
    if schema[0] == "fields":
        return ("fields", [(i, key, storage_schema(child)) for i, key, child in schema[1]])
    if schema[0] == "cluster":
        return ("cluster", [(target, storage_schema(child), src) for target, child, src in schema[1]])
    raise ValueError("unknown original indicator storage schema")


def source_with_storage_types(source, pins, output_casts):
    """Reconstruct missing indicator conversions and typed Index Array zeros in an older reference."""
    from lv_trans._vendor.lvkit.codegen.ast_utils import to_var_name

    if not output_casts:
        return source
    fn = body(ast.parse(source))
    if not fn or not fn.body or not isinstance(fn.body[-1], ast.Return):
        return source
    inputs = {p["name"]: p["type"] for p in pins if p["direction"] == "input"}
    definitions = {}
    for stmt in ast.walk(fn):
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            definitions.setdefault(stmt.targets[0].id, []).append(stmt.value)

    def declared(node, seen):
        if isinstance(node, ast.Name):
            if node.id in inputs:
                return inputs[node.id]
            candidates = definitions.get(node.id, ())
            if len(candidates) == 1 and node.id not in seen:
                return declared(candidates[0], seen | {node.id})
        elif (isinstance(node, ast.Call) and ast.dump(node.func) == ast.dump(expression("_front.field"))
                and len(node.args) == 3 and not node.keywords):
            parent = declared(node.args[0], seen)
            index, label = node.args[1:]
            fields = (parent or {}).get("fields", [])
            if (isinstance(index, ast.Constant) and type(index.value) is int and 0 <= index.value < len(fields)
                    and isinstance(label, ast.Constant) and label.value == to_var_name(fields[index.value]["name"])):
                return fields[index.value]["type"]
        return None

    changes = []
    def typed_zeros(node, typ):
        if (isinstance(node, ast.Constant) and type(node.value) is int and node.value == 0
                and (typ.get("numeric_format") or {}).get("encoding") in ("NumFloat32", "NumFloat64")):
            changes.append((node, lambda raw: b"0.0" if raw == b"0" else raw))
        elif (typ.get("kind") == "Cluster" and isinstance(node, ast.Call) and not node.keywords
                and ast.dump(node.func) == ast.dump(expression("_front.make_cluster")) and len(node.args) == 2
                and isinstance(node.args[0], ast.List) and isinstance(node.args[1], ast.List)):
            fields = typ["fields"]
            if (len(node.args[0].elts) == len(fields) and all(isinstance(e, ast.Constant) for e in node.args[1].elts)
                    and [e.value for e in node.args[1].elts] == [to_var_name(f["name"]) for f in fields]):
                for child, field in zip(node.args[0].elts, fields):
                    typed_zeros(child, field["type"])
    for node in ast.walk(fn):
        if (isinstance(node, ast.Call) and ast.dump(node.func) == ast.dump(expression("_lv.index_array"))
                and len(node.args) == 3 and not node.keywords):
            arr = declared(node.args[0], set())
            if arr and arr["kind"] == "Array" and arr["rank"] == 1:
                typed_zeros(node.args[2], _array_element(arr))


    outputs = [pin for pin in pins if pin["direction"] == "output"]
    result = fn.body[-1].value
    values = result.elts if isinstance(result, ast.Tuple) else [result]
    if len(values) != len(outputs):
        return source
    edges = {e["sink"]: e for e in output_casts if e["endpoints_match"]}
    for pin, node in zip(outputs, values):
        edge = edges.get(pin["uid"].rsplit("::", 1)[-1])
        if edge and isinstance(node, ast.Name):
            suffix = repr(storage_schema(edge["schema"])).encode("utf8")
            changes.append((node, lambda raw, suffix=suffix: b"_front.coerce_shape(" + raw + b", " + suffix + b")"))
    lines = [line.encode("utf8") for line in source.splitlines(True)]
    for node, apply in sorted(changes, key=lambda item: (item[0].lineno, item[0].col_offset), reverse=True):
        if node.lineno != node.end_lineno:
            raise ValueError("unexpected multiline storage operand")
        line = lines[node.lineno - 1]
        start, stop = node.col_offset, node.end_col_offset
        lines[node.lineno - 1] = line[:start] + apply(line[start:stop]) + line[stop:]
    return b"".join(lines).decode("utf8")


def source_with_unused_records(source, records):
    marker = "# 直接调用的 VI："
    prefix = "# 原图未用接线 "
    notes = [r["text"] for r in records]
    existing = [line[len(prefix):] for line in source.splitlines() if line.startswith(prefix)]
    if existing and existing != notes:
        raise ValueError("saved unused wiring differs from native terminals")
    if existing or not notes:
        return source
    return source.replace(marker, "".join(prefix + note + "\n" for note in notes) + marker, 1)


def native_constant_output(vi, diagram, pins, table):
    """Read a cluster constant wired straight to the only indicator, independently of generated code."""
    from lv_trans._vendor.pylabview.LVdatafill import newDataFillObjectWithTD

    if len(pins) != 1 or pins[0]["direction"] != "output" or pins[0]["type"]["kind"] != "Cluster":
        return None
    diagrams = [node for node in diagram.iter() if node.get("class") == "diag"]
    if len(diagrams) != 1 or any(n.get("class") not in ("sRN", "commentNode") for n in diagrams[0].findall("nodeList/*")):
        return None
    wires = diagrams[0].findall("signalList/*")
    terminals = {t.get("uid"): t for t in diagram.iter() if t.get("class") in ("term", "fPTerm")}
    sink = pins[0]["uid"].rsplit("::", 1)[-1]
    if len(wires) != 1 or len(terminals) != 2 or sink not in terminals or terminals[sink].get("class") != "fPTerm":
        return None
    source, = set(terminals) - {sink}
    if [t.get("uid") for t in wires[0].findall("termList/*")] != [source, sink]:
        return None
    dco = terminals[source].find("dco")
    if dco is None or dco.get("class") != "bDConstDCO" or not dco.findtext("ConstValue"):
        return None
    ref = re.fullmatch(r"TypeID\((\d+)\)", dco.findtext("typeDesc") or "")
    if not ref:
        return None
    _, indices, shift = table
    slot = int(ref[1]) + shift - 1
    if slot not in indices:
        return None
    desc = vi.get_or_raise("VCTP").getFlatType(indices[slot])
    if desc.fullType().name not in ("Cluster", "TypeDef"):
        return None
    raw = bytes.fromhex(dco.findtext("ConstValue"))
    stream = io.BytesIO(raw)
    fill = newDataFillObjectWithTD(vi, (b"BDHb", 0), slot, 0, desc, vi.po)
    fill.initWithRSRC(stream)
    if stream.tell() != len(raw) or fill.prepareRSRCData() != raw:
        return None
    try:
        value = original_fill_value(fill)
    except ValueError:
        return None
    return dict(wire=wires[0].get("uid"), terminal=source, sink=sink, size=len(raw),
                raw_sha256=digest(raw), value=value)


def verified_constant_return(statements, pin, native):
    if not native or len(statements) != 1 or not isinstance(statements[0], ast.Return):
        return False
    try:
        value = saved_default_literal(statements[0].value, pin["type"])
    except (ValueError, TypeError):
        return False
    return json.dumps(value, allow_nan=False) == json.dumps(native["value"], allow_nan=False)


def source_with_native_paths(source, pin, native):
    """Restore lost drive colons in a historical reference only if the entire typed constant then matches."""
    if not native:
        return source
    fn = body(ast.parse(source))
    if not fn or len(fn.body) != 1 or not isinstance(fn.body[0], ast.Return):
        return source
    line = fn.body[0]
    lines = source.splitlines(True)
    original = "".join(lines[line.lineno - 1:line.end_lineno])
    corrected = re.sub(r"""(["'])([A-Za-z])/""", r"\1\2:/", original)
    if corrected == original:
        return source
    lines[line.lineno - 1:line.end_lineno] = [corrected]
    candidate = "".join(lines)
    return candidate if verified_constant_return(body(ast.parse(candidate)).body, pin, native) else source


def saved_default_literal(node, typ):
    """Decode just verified array, named cluster and scalar literals from a visible initializer."""
    from lv_trans._vendor.lvkit.codegen.ast_utils import to_var_name

    if typ["kind"] == "Array" and typ["rank"] and isinstance(node, ast.List):
        leaf = _array_element(typ)
        child_type = leaf if typ["rank"] == 1 else dict(typ, rank=typ["rank"] - 1, element_type=leaf)
        return [saved_default_literal(child, child_type) for child in node.elts]
    if typ["kind"] == "Cluster" and isinstance(node, ast.Call) and not node.args:
        fields = typ["fields"]
        if (ast.dump(node.func) == ast.dump(expression("_front.SimpleNamespace"))
                and [k.arg for k in node.keywords] == [to_var_name(f["name"]) for f in fields]):
            return [saved_default_literal(k.value, f["type"]) for k, f in zip(node.keywords, fields)]
    if typ["kind"] == "Cluster" and isinstance(node, ast.Call) and not node.keywords and len(node.args) == 2:
        if (ast.dump(node.func) == ast.dump(expression("_front.make_cluster")) and isinstance(node.args[0], ast.List)
                and ast.literal_eval(node.args[1]) == [to_var_name(f["name"]) for f in typ["fields"]]
                and len(node.args[0].elts) == len(typ["fields"])):
            return [saved_default_literal(child, field["type"]) for child, field in zip(node.args[0].elts, typ["fields"])]
    if typ["kind"] not in ("Array", "Cluster"):
        value = ast.literal_eval(node)
        if typ["kind"] == "String" and isinstance(value, str) and not value.isascii():
            return {"LabVIEW字符串原字节": value.encode("latin-1").hex()}
        if type(value) in (int, float, str, bool):
            return value
    raise ValueError("unsupported default expression or incorrect cluster field order")


def verified_saved_default(statement, pin, native):
    if (not isinstance(statement, ast.Assign) or len(statement.targets) != 1 or not isinstance(statement.targets[0], ast.Name)
            or statement.targets[0].id != pin["name"] or not isinstance(statement.value, ast.IfExp)
            or "value" not in native):
        return False
    expr = statement.value
    if (ast.dump(expr.test) != ast.dump(expression(pin["name"] + " is None"))
            or ast.dump(expr.orelse) != ast.dump(expression(pin["name"]))):
        return False
    try:
        decoded = saved_default_literal(expr.body, pin["type"])
    except (TypeError, ValueError):
        return False
    return json.dumps(decoded, ensure_ascii=True, allow_nan=False) == json.dumps(native["value"], ensure_ascii=True, allow_nan=False)


def source_with_array_defaults(source, pins, defaults):
    """Correct only an empty-array fallback contradicted by a nonempty native DFDS row."""
    from lv_trans._vendor.lvkit.codegen.ast_utils import to_var_name

    def literal(value, typ):
        if typ["kind"] == "Array" and typ["rank"] == 1 and isinstance(value, list):
            return "[" + ", ".join(literal(v, typ["element_type"]) for v in value) + "]"
        if typ["kind"] == "Cluster" and isinstance(value, list) and len(value) == len(typ["fields"]):
            parts = [literal(v, field["type"]) for v, field in zip(value, typ["fields"])]
            labels = [to_var_name(field["name"]) for field in typ["fields"]]
            return "_front.make_cluster([{}], {!r})".format(", ".join(parts), labels)
        if typ["kind"] not in ("Array", "Cluster") and type(value) in (bool, str, int, float):
            return repr(value)
        raise ValueError("saved data outside native default reconstruction")

    result = source.splitlines(True)
    expected = {p["name"]: (p, defaults[str(p["slot"])]) for p in pins if p["direction"] == "input"
                and defaults.get(str(p["slot"]), {}).get("default_type") == "Array" and defaults[str(p["slot"])].get("value")}
    if not expected:
        return source
    for stmt in body(ast.parse(source)).body:
        if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)):
            continue
        name = stmt.targets[0].id
        if name not in expected or ast.dump(stmt.value) != ast.dump(expression(name + " or []")):
            continue
        pin, saved = expected[name]
        rhs = literal(saved["value"], pin["type"]) + " if " + name + " is None else " + name
        line = result[stmt.lineno - 1]
        if stmt.end_lineno != stmt.lineno:
            raise ValueError("multiline fallback outside default proof")
        new = name + " = " + rhs
        if not verified_saved_default(ast.parse(new).body[0], pin, saved):
            raise ValueError("could not reconstruct native omitted-input value")
        result[stmt.lineno - 1] = line[:len(line) - len(line.lstrip())] + new + ("\n" if line.endswith("\n") else "")
    return "".join(result)


def mark_input_defaults(facts, pins, ports, statements):
    """Compare the visible omitted-argument behavior with the callee's independently read default."""
    ports = [p[:-1] if isinstance(p[-1], dict) and set(p[-1]) == {"接线"} else p for p in ports]
    by_port = {(p["slot"], p["name"]): p for p in pins if p["direction"] == "input"}
    for fact in facts:
        if fact["kind"] != "输入缺省":
            continue
        saved = fact["native"]
        pin = by_port.get((saved["slot"], saved["name"]))
        match = [p for p in ports if pin and p[:3] == ["输入", saved["slot"], pin["name"]] and len(p) == 5]
        if len(match) != 1 or "value" not in saved:
            continue
        value = saved["value"]
        provided = match[0][4]
        if pin["type"]["kind"] not in ("Array", "Cluster") and type(provided) is type(value) and provided == value:
            fact["status"] = "入口缺省与原始数据空间的标量值一致"
            continue
        if provided is not None:
            continue
        name = pin["name"]
        stmt = next((s for s in statements if isinstance(s, ast.Assign) and len(s.targets) == 1
                     and isinstance(s.targets[0], ast.Name) and s.targets[0].id == name), None)
        if stmt is None:
            continue
        if (value == [] and pin["type"]["kind"] == "Array"
                and ast.dump(stmt.value) == ast.dump(expression(name + " or []"))):
            fact["status"] = "入口省略时构造的空数组与原件一致"
        elif verified_saved_default(stmt, pin, saved):
            fact["status"] = "原件默认值与省略时构造的所有元素及簇字段一致"


def mark_wiring_rules(facts, ports):
    for fact in facts:
        if fact["kind"] != "端子接线要求":
            continue
        pin = fact["native"]
        side = {"input": "输入", "output": "输出"}[pin["direction"]]
        matches = [p for p in ports if p[:3] == [side, pin["slot"], pin["name"]]]
        if len(matches) == 1 and matches[0][-1] == {"接线": pin["rule"]}:
            fact["status"] = "可见端子名、方向、槽位及接线要求与自身连接板一致"


def selector_default_rows(rendered, checker):
    rows = []
    for line in rendered.splitlines():
        match = re.fullmatch(r'- 输入 连接板槽 (\d+) ("(?:[^"\\]|\\.)*")(?:（(?:标签|公开名) "(?:[^"\\]|\\.)*"）)*(?:（接线 (必接|推荐|可选)）)? = (.+?)，入口缺省 (.+)', line)
        if not match:
            continue
        try:
            row = [json.loads(match[2]), int(match[1]), match[4], json.loads(match[5])]
            if match[3]:
                row.append({"接线": match[3]})
        except (TypeError, ValueError):
            continue
        if any(json.dumps(row) == json.dumps(expected) for expected in checker.input_ports):
            rows.append(["输入", row[1], row[0], row[2], row[3]])
    return rows


def heap_type_table(vi_bytes):
    vi = original_rsrc(vi_bytes) if isinstance(vi_bytes, bytes) else vi_bytes
    sections = {}
    for name in ("VCTP", "DTHP"):
        block = vi.get_or_raise(name)
        block.parseData()
        section = ET.Element("Section")
        block.exportXMLSectionData(section, block.active_section_num, block.sections[block.active_section_num], "frozen")
        sections[name] = section
    pool = sections["VCTP"]
    return (pool.findall("TypeDesc"), {int(t.get("Index")): int(t.get("FlatTypeID")) for t in pool.findall("TopLevel/TypeDesc")},
            int(sections["DTHP"].find("TypeDescSlice").get("IndexShift")))


def original_numeric_wire_types(root, table, edges=None, front=None):
    """Read the concrete types at both ends of each recorded mixed-type wire from its owner VI."""
    flat, top, shift = table
    declarations = {d.get("uid"): d.findtext("typeDesc") for d in root.iter()
                    if d.get("uid") and d.find("typeDesc") is not None}
    dc_objects = {d.get("uid"): d for d in root.iter() if d.get("class") and d.find("typeDesc") is not None}
    panel = {d.get("uid"): d for d in front.iter() if d.get("class") == "fPDCO"} if front is not None else {}
    terminals, direct, owners = {}, set(), {}
    for term in root.iter():
        dco = term.find("dco")
        if term.get("uid") and dco is not None:
            owner_id = dco.get("uid")
            if term.get("class") == "fPTerm":
                owner = panel.get(owner_id)
                ref = owner.findtext("typeDesc") if owner is not None else None
            else:
                owner = dc_objects.get(owner_id)
                ref = dco.findtext("typeDesc") or declarations.get(owner_id)
            if ref:
                if owner is not None:
                    owners[term.get("uid")] = dict(dco=dco.get("uid"), kind=owner.get("class"), tunnel_type=owner.findtext("TunnelType"))
                terminals[term.get("uid")] = ref
                if dco.findtext("typeDesc"):
                    direct.add(term.get("uid"))

    def type_name(ref):
        match = re.fullmatch(r"TypeID\((\d+)\)", ref or "")
        index = top.get(shift + int(match[1]) - 1) if match else None
        if index is None:
            return None
        desc, seen, dims = flat[index], set(), []
        while desc is not None:
            if id(desc) in seen:
                raise ValueError("cyclic native numeric wire type")
            seen.add(id(desc))
            kind = desc.get("Type")
            if desc.get("TypeID") is not None:
                desc = flat[int(desc.get("TypeID"))]
            elif kind in ("TypeDef", "Array"):
                if kind == "Array":
                    dims.append("Array[{}] ".format(len(desc.findall("Dimension"))))
                desc = desc.find("TypeDesc")
            else:
                return "".join(dims) + kind if kind else None
        return None

    wires = {(d.get("uid"), w.get("uid")): [t.get("uid") for t in w.findall("termList/*")]
             for d in root.iter() if d.get("class") == "diag" for w in d.findall("signalList/*")}
    if edges is None:
        edges = ((scope, (wire, ends[0], None, sink, None)) for (scope, wire), ends in wires.items()
                 for sink in ends[1:])
    rows = []
    for scope, (wire, source, src_name, sink, dst_name) in edges:
        ends = wires.get((scope, wire), [])
        src_ref, dst_ref = terminals.get(source), terminals.get(sink)
        observed = [type_name(src_ref), type_name(dst_ref)]
        rows.append(dict(diagram=scope, wire=wire, source=source, sink=sink, type_refs=[src_ref, dst_ref],
                         types=observed, endpoints_match=bool(ends and ends[0] == source and sink in ends[1:]),
                         direct_declarations=[source in direct, sink in direct], owners=[owners.get(source), owners.get(sink)]))
        if src_name is not None:
            rows[-1]["types_match"] = observed == [src_name, dst_name]
    return rows


def native_indicator_schema(table, refs, field_names=None, apply_names=False):
    """Derive numeric output coercions directly from both native descriptor trees."""
    flat, top, shift = table

    def descriptor(raw):
        ref = re.fullmatch(r"TypeID\((\d+)\)", raw or "")
        index = top.get(shift + int(ref[1]) - 1) if ref else None
        return flat[index] if index is not None else None

    def unpack(desc):
        seen, label = set(), ""
        while desc is not None:
            if id(desc) in seen:
                raise ValueError("cycle in original indicator descriptor")
            seen.add(id(desc))
            label = label or desc.get("Label", "")
            if desc.get("TypeID") is not None:
                desc = flat[int(desc.get("TypeID"))]
            elif desc.get("Type") == "TypeDef":
                desc = desc.find("TypeDesc")
            else:
                break
        return desc, label

    def compare(src, dst, path, ancestors):
        src, _ = unpack(src)
        dst, _ = unpack(dst)
        if src is None or dst is None or src is dst:
            return None, []
        pair = (id(src), id(dst))
        if pair in ancestors:
            return None, []
        sk, dk = src.get("Type"), dst.get("Type")
        if sk == dk == "Array":
            rank = len(dst.findall("Dimension"))
            if rank == 0 or rank != len(src.findall("Dimension")):
                return None, []
            child, leaves = compare(src.find("TypeDesc"), dst.find("TypeDesc"), path + ["元素"] * rank, ancestors | {pair})
            if child is not None:
                for _ in range(rank):
                    child = ["array", child]
            return child, leaves
        if sk == dk == "Cluster":
            from lv_trans._vendor.lvkit.codegen.ast_utils import to_var_name
            sf, df = src.findall("TypeDesc"), dst.findall("TypeDesc")
            if len(sf) != len(df):
                return None, []
            fields, leaves, layout = [], [], []
            renamed = False
            for i, (a, b) in enumerate(zip(sf, df)):
                source_field, source_name = unpack(a)
                destination_field, name = unpack(b)
                source_key = to_var_name(source_name or "field_{}".format(i))
                target_key = to_var_name(name or "field_{}".format(i))
                renamed = renamed or (source_key != target_key if apply_names else source_name != name)
                if source_name != name:
                    if field_names is not None and source_field is not None and destination_field is not None:
                        field_names.append(dict(path=path + [[i, name]], source=source_name, destination=name,
                                                kinds=[source_field.get("Type"), destination_field.get("Type")]))
                child, records = compare(a, b, path + [[i, name]], ancestors | {pair})
                layout.append([target_key, child or ["scalar", ""], source_key])
                if child:
                    fields.append([i, target_key, child])
                    leaves.extend(records)
            if renamed and apply_names:
                return ["cluster", layout], leaves
            return (["fields", fields], leaves) if fields and not renamed else (None, [])
        if sk != dk and all(re.fullmatch(r"Num(?:U?Int(?:8|16|32|64)|Float(?:32|64))", name or "") for name in (sk, dk)):
            return ["scalar", dk], [dict(path=path, source=sk, destination=dk)]
        return None, []

    return compare(descriptor(refs[0]), descriptor(refs[1]), [], set())


def original_public_connector(vi, table, bindings):
    """Resolve the owner's CPC2/CONP pointer separately from the caller's Function descriptors."""
    flat, top, shift = table
    block = vi.get_one_of("CPC2") or vi.get_one_of("CONP")
    if block is None:
        return dict(status="缺少本 VI 的连接板类型引用", positions=[])
    block.parseData()
    section = ET.Element("Section")
    block.exportXMLSectionData(section, block.active_section_num, block.sections[block.active_section_num], "frozen")
    pointer = section.find("TypeDesc")
    target = top.get(int(pointer.get("TypeID"))) if pointer is not None else None
    if target is None or flat[target].get("Type") != "Function":
        return dict(status="本 VI 的连接板函数类型待核", positions=[])
    func = flat[target]
    by_slot = {p["slot"]: p for p in bindings if p["slot"] is not None}
    rows = []
    for slot, td in enumerate(func.findall("TypeDesc")):
        tid, flags = int(td.get("TypeID")), int(td.get("Flags", "0"), 0)
        kind = flat[tid].get("Type")
        row = dict(slot=slot, flags=flags, flat_type=tid, kind=kind)
        pin = by_slot.get(slot)
        if kind != "Void":
            rule = "必接" if flags & 0x1000 else "推荐" if flags & 0x0800 else "可选"
            ref = re.fullmatch(r"TypeID\((\d+)\)", pin["type_ref"]) if pin else None
            row.update(rule=rule, dynamic_dispatch=bool(flags & 0x8000), direction="output" if flags & 0x0100 else "input",
                       name=pin["name"] if pin else None, same_flat_type=bool(ref and top.get(shift + int(ref[1]) - 1) == tid))
        rows.append(row)
    matched = {r["slot"] for r in rows if r["kind"] != "Void"} == set(by_slot) and all(
        r["same_flat_type"] and by_slot[r["slot"]]["direction"] == r["direction"] for r in rows if r["kind"] != "Void")
    return dict(status="本 VI 的连接板槽及类型一致" if matched else "本 VI 的端子与函数签名存在差异",
                source=block.ident.decode("ascii"), function_flat=target, pattern=func.get("Pattern"), positions=rows)


def native_fixed_boolean_outputs(root, pins, table):
    """Trace a signed Q1.15 input through widening negation, scalar comparisons and Boolean logic."""
    incoming = [p for p in pins if p["direction"] == "input"]
    outgoing = [p for p in pins if p["direction"] == "output"]
    fmt = dict(encoding="FixedPoint", signed=True, width=16, integer_bits=1)
    if (len(incoming) != 1 or incoming[0]["type"].get("numeric_format") != fmt or not outgoing
            or any(p["type"]["kind"] != "Boolean" for p in outgoing)):
        return None
    diagram = root.find("root")
    if sum(el.get("class") == "diag" for el in root.iter()) != 1:
        return None
    nodes = {n.get("uid"): n for n in diagram.iter() if n.get("uid") and n.get("class")}
    edges = {s.get("uid"): [t.get("uid") for t in s.findall("termList/*")] for s in diagram.findall("signalList/*")}
    sources = {t: ends[0] for ends in edges.values() for t in ends[1:]}
    flat, top, shift = table
    def shape(t):
        ref = re.fullmatch(r"TypeID\((\d+)\)", t.findtext("dco/typeDesc", ""))
        if ref:
            d = flat[top[shift + int(ref[1]) - 1]]
            if d.get("Type") == "Boolean":
                return "bool"
            if d.get("Type") == "FixedPoint" and d.get("DataVersion") == "1" and d.get("DataEncoding") == "1":
                layout = int(d.get("Field1E")), int(d.get("Field20"))
                if layout in ((16, 1), (17, 2)):
                    return layout[0]
        return None
    values = {incoming[0]["uid"].rsplit("::", 1)[-1]: ("x",)}
    ops, constants, pending = {}, {}, []
    for entry in diagram.findall("nodeList/*"):
        node = nodes[entry.get("uid")]
        if node.get("class") == "sRN":
            for term in node.findall("termList/*"):
                raw = term.findtext("dco/ConstValue")
                if raw is None:
                    continue
                if shape(term) != 16 or not re.fullmatch("[0-9A-Fa-f]{16}", raw):
                    return None
                bits = int(raw, 16)
                if bits > 32767:  # Other saved sign encodings need a separate byte proof.
                    return None
                values[term.get("uid")] = ("k", bits)
                constants[term.get("uid")] = raw
            continue
        op = {"1118": "negative", "1069": "negate", "1103": "ge", "1111": "lt",
              "1061": "and", "1062": "or"}.get(node.findtext("primResID"))
        if node.get("class") != "prim" or op is None:
            return None
        terms = {int(t.findtext("dco/parmIndex", "0")): t for t in node.findall("termList/*")}
        if set(terms) != (set(range(2)) if op in ("negative", "negate") else set(range(3))):
            return None
        args = [terms[i] for i in sorted(terms, reverse=True) if i]
        layouts = [shape(t) for t in args]
        valid = (layouts == [16] and shape(terms[0]) == 17 if op == "negate" else
                 shape(terms[0]) == "bool" and (layouts == ["bool", "bool"] if op in ("and", "or")
                                                 else all(n in (16, 17) for n in layouts)))
        if not valid or any(t.get("uid") not in sources for t in args):
            return None
        ops[node.get("uid")] = op
        pending.append((terms[0].get("uid"), op, [sources[t.get("uid")] for t in args]))
    while pending:
        later = []
        for dest, op, src in pending:
            if not all(t in values for t in src):
                later.append((dest, op, src))
            else:
                values[dest] = (op,) + tuple(values[t] for t in src)
        if len(later) == len(pending):
            return None
        pending = later
    outputs = {p["name"]: values.get(sources.get(p["uid"].rsplit("::", 1)[-1])) for p in outgoing}
    if not all(outputs.values()) or not all(e[0] in values for e in edges.values()):
        return None
    return dict(input=incoming[0]["name"], outputs=outputs, wires=edges, operations=ops, constants=constants)


def fixed_boolean_answer(outputs, name, steps):
    """Decode the model's expression grammar in signed raw integer units; never execute answer text."""
    values = {name: ("x",)}
    def decode(node):
        if isinstance(node, ast.Name):
            return values[node.id]
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            op = {ast.Lt: "lt", ast.GtE: "ge"}[type(node.ops[0])]
            return op, decode(node.left), decode(node.comparators[0])
        if isinstance(node, ast.BoolOp) and len(node.values) == 2:
            return ({ast.And: "and", ast.Or: "or"}[type(node.op)],) + tuple(decode(n) for n in node.values)
        if isinstance(node, ast.Call):
            if (ast.dump(node.func) != ast.dump(expression("_num.fixed_value")) or node.keywords or len(node.args) != 6
                    or [ast.literal_eval(v) for v in node.args[1:]] != [17, 2, True, "nearest_even", "saturate"]):
                raise ValueError("unverified fixed-point operation")
            node = node.args[0]
        n = ast.literal_eval(node)
        if type(n) not in (int, float) or not -2 <= n < 2 or int(n * 32768) != n * 32768:
            raise ValueError("constant outside precision domain")
        return "k", int(n * 32768)
    written = {}
    try:
        for depth, op, dest, rhs in steps:
            if depth or op not in ("write", "set"):
                return None
            (written if op == "write" else values)[dest] = decode(expression(rhs))
    except (TypeError, ValueError, SyntaxError, KeyError):
        return None
    return written if list(written) == list(outputs) else None


def fixed_boolean_domain(tree):
    """Evaluate the finite 16-bit input space by Boolean operations on one bit per possible input."""
    def evaluate(t):
        op = t[0]
        if op == "x":
            return None
        if op == "k":
            return t[1]
        if op == "negate" and t[1][0] == "k":
            return -t[1][1]
        if op == "negative":
            return evaluate(("lt", t[1], ("k", 0)))
        if op in ("lt", "ge") and t[1][0] == "x":
            limit = evaluate(t[2])
            if type(limit) is not int or not -65536 <= limit <= 65535:
                raise ValueError("invalid fixed threshold")
            low = (1 << min(65536, max(0, limit + 32768))) - 1
            return low if op == "lt" else ((1 << 65536) - 1) ^ low
        if op in ("and", "or"):
            left, right = evaluate(t[1]), evaluate(t[2])
            if left is not None and right is not None:
                return left & right if op == "and" else left | right
        raise ValueError("outside signed comparison circuit")
    return evaluate(tree)


def native_hall_join(root, pins, table, joins):
    """Recognize the complete fixed-point/Boolean packing circuit using every original wire and terminal role."""
    if len(joins) != 1:
        return None
    join = joins[0]
    high, low = (join["operands"][k]["source"] for k in ("high", "low"))
    if high.get("primitive") != "5566" or low.get("primitive") != "1144":
        return None
    flat, top, shift = table
    diagram = root.find("root")
    all_nodes = {n.get("uid"): n for n in diagram.iter() if n.get("class") and n.get("uid")}
    groups = {}
    for ref in diagram.findall("nodeList/*"):
        node = all_nodes[ref.get("uid")]
        kind = node.findtext("primResID") if node.get("class") == "prim" else node.get("class")
        if kind in groups:
            return None
        groups[kind] = node
    if set(groups) != {"sRN", "1815", "1144", "1171", "5566", "aBuild", "1166", "aReplace", "iUse", "1142"}:
        return None
    def ids(kind):
        return [t.get("uid") for t in groups[kind].findall("termList/*")]
    def roles(kind, tag="parmIndex"):
        return {int(t.findtext("dco/" + tag, "0")): t.get("uid") for t in groups[kind].findall("termList/*")}
    def dtype(uid):
        term = all_nodes[uid]
        ref = re.fullmatch(r"TypeID\((\d+)\)", term.findtext("dco/typeDesc", ""))
        if ref:
            d = flat[top[shift + int(ref[1]) - 1]]
            if d.get("Type") == "Array":
                child = d.find("TypeDesc")
                return "Array:" + flat[int(child.get("TypeID"))].get("Type") if len(d.findall("Dimension")) == 1 else None
            return d.get("Type")
        return None
    inputs = [p for p in pins if p["direction"] == "input"]
    outputs = [p for p in pins if p["direction"] == "output"]
    if (len(inputs) != 1 or len(outputs) != 2 or inputs[0]["type"].get("numeric_format") !=
            dict(encoding="FixedPoint", signed=True, width=16, integer_bits=1)):
        return None
    arr = next((p for p in outputs if p["type"].get("kind") == "Array"), None)
    word = next((p for p in outputs if p["type"].get("kind") == "I32"), None)
    if not arr or not word or arr["type"]["rank"] != 1 or arr["type"]["element_type"]["kind"] != "I32":
        return None
    slots = roles("iUse", "paramIdx")
    repl, build = ids("aReplace"), ids("aBuild")
    if (set(slots) != set(range(12)) or len(repl) != 8 or len(build) != 2 or groups["aReplace"].findtext("nDims") != "01"
            or groups["aReplace"].findtext("nChunks") != "03"):
        return None
    scalar_ops = {k: roles(k) for k in ("1815", "1144", "1171", "5566", "1166", "1142")}
    signatures = {"1815": ["NumUInt32", "Array:Boolean"], "1144": ["NumUInt16", "NumUInt32"],
                  "1171": ["NumUInt32", "NumUInt16", "NumInt16"], "5566": ["NumInt16", "FixedPoint"],
                  "1166": ["NumUInt32", "NumInt32", "NumInt32"], "1142": ["NumInt32", "NumUInt16"]}
    if any([dtype(uid) for _, uid in sorted(scalar_ops[k].items())] != sig for k, sig in signatures.items()):
        return None
    if ([dtype(t) for t in repl] != ["Array:Boolean", "Array:Boolean", "Boolean", "NumInt32", "Boolean",
                                      "NumInt32", "Boolean", "NumInt32"] or [dtype(t) for t in build] != ["Array:NumInt32", "NumInt32"]):
        return None
    const = {t.get("uid"): t.findtext("dco/ConstValue") for t in groups["sRN"].findall("termList/*") if t.find("dco/ConstValue") is not None}
    seed = next((t for t, raw in const.items() if raw == "00000003000000" and dtype(t) == "Array:Boolean"), None)
    exemplar = next((t for t, raw in const.items() if raw == "FFFFFFFF" and dtype(t) == "NumInt32"), None)
    if not seed or not exemplar or len(const) != 2:
        return None
    def port(p):
        return p["uid"].rsplit("::", 1)[-1]
    op = scalar_ops
    expected = {port(inputs[0]): {slots[11], op["5566"][1]}, op["5566"][0]: {op["1171"][2]},
                slots[3]: {repl[2]}, slots[2]: {repl[4]}, slots[1]: {repl[6]}, seed: {repl[0]},
                repl[1]: {op["1815"][1]}, op["1815"][0]: {op["1144"][1]}, op["1144"][0]: {op["1171"][1], op["1142"][1]},
                op["1142"][0]: {port(word)}, op["1171"][0]: {op["1166"][0]}, exemplar: {op["1166"][1]},
                op["1166"][2]: {build[1]}, build[0]: {port(arr)}}
    wire_table = {w.get("uid"): [t.get("uid") for t in w.findall("termList/*")] for w in diagram.findall("signalList/*")}
    if len(wire_table) != len(expected) or any(not e or set(e[1:]) != expected.get(e[0]) for e in wire_table.values()):
        return None
    return dict(input=inputs[0]["name"], array=arr["name"], word=word["name"], call=groups["iUse"].get("uid"),
                join=groups["1171"].get("uid"), wires=wire_table, constants=const, nodes=[n.get("uid") for n in groups.values()])


def hall_join_answer(answer, native, child):
    """Check the code spans from the final answer using the original port and call-slot assignments."""
    inp = native["input"]
    child_ports = {p["slot"]: p for p in child["pins"]}
    if any(n not in child_ports for n in (1, 2, 3, 11)) or any(child_ports[s]["name"] != n for s, n in ((3, "u"), (2, "v"), (1, "w"))):
        return False
    steps = answer["steps"]
    if len(steps) != 11 or any(s[:2] != [0, "set"] for s in steps[:9]):
        return False
    raw, result, bits, integer, low, joined, out_word, signed, array = [r[2] for r in steps[:9]]
    if len(set([inp, raw, result, bits, integer, low, joined, out_word, signed, array])) != 10:
        return False
    call = expression(steps[1][3])
    if (not isinstance(call, ast.Call) or ast.dump(call.func) != ast.dump(expression("_front.call_saved_vi"))
            or len(call.args) != 2 or not isinstance(call.args[0], ast.Name) or call.args[0].id != "call_" + child["entry"]
            or not isinstance(call.args[1], ast.Constant) or not isinstance(call.args[1].value, str)
            or call.args[1].value.rsplit(":", 1)[-1] != native["call"] or len(call.keywords) != 1
            or call.keywords[0].arg != child_ports[11]["name"] or ast.dump(call.keywords[0].value) != ast.dump(expression(inp))):
        return False
    expected = ["_num.fixed_bits({}, 16, 1, True)".format(inp), steps[1][3],
                "_front.replace_typed([False, False, False], [(None, {0}.u, False), (None, {0}.v, False), (None, {0}.w, False)], ('scalar', 'Boolean'))".format(result),
                "_num.bools_to_number({}, 32, False)".format(bits), "_front.integer_convert({}, 16, False)".format(integer),
                "_num.join_numbers({}, {}, 16)".format(raw, low), "_front.integer_convert({}, 32, True)".format(low),
                "_front.numeric_cast({}, ('NumUInt32', False), ('NumInt32', False))".format(joined),
                "_front.concatenate([[{}]])".format(signed), array, out_word]
    return (steps[9][:3] == [0, "write", native["array"]] and steps[10][:3] == [0, "write", native["word"]]
            and all(ast.dump(expression(row[3])) == ast.dump(expression(value)) for row, value in zip(steps, expected)))


def original_join_paths(root, pins, table):
    """Trace each Join Numbers port by primitive parameter index to its typed producer and immediate consumer."""
    joins = [n for n in root.iter() if n.get("class") == "prim" and n.findtext("primResID") == "1171"]
    if not joins:
        return []
    flat, top, shift = table
    nodes = {n.get("uid"): n for n in root.iter() if n.get("uid") and n.get("class")}
    ports = {p["uid"].rsplit("::", 1)[-1]: p for p in pins}
    def ids(el):
        return [t.get("uid") for t in el.findall("termList/*")]
    owners, areas, signals = {}, {}, {}
    for d in (n for n in nodes.values() if n.get("class") == "diag"):
        for ref in d.findall("nodeList/*"):
            node = nodes[ref.get("uid")]
            areas[node.get("uid")] = d.get("uid")
            owners.update({t.get("uid"): node for t in node.findall("termList/*")})
        for w in d.findall("signalList/*"):
            ends = ids(w)
            signals.update({t: (w.get("uid"), ends) for t in ends})
    tunnels = {t: (n, ids(n)) for n in nodes.values() if n.get("class") == "lpTun" for t in ids(n)}
    def terminal(uid):
        el = nodes.get(uid)
        if el is None:
            return {}
        dco = el.find("dco")
        if dco is None:
            return {}
        actual = nodes.get(dco.get("uid"), dco)
        ref = re.fullmatch(r"TypeID\((\d+)\)", actual.findtext("typeDesc", ""))
        kind = flat[top[shift + int(ref[1]) - 1]] if ref else None
        return dict(type=kind.get("Type") if kind is not None else None, label=kind.get("Label") if kind is not None else None,
                    dco=dco.get("uid"), role=actual.findtext("parmIndex", "0"), field=actual.findtext("i", "0"))
    def origin(uid, seen):
        if uid in seen:
            return dict(terminal=uid, boundary="cycle")
        seen = seen | {uid}
        if uid in ports:
            p = ports[uid]
            return dict(terminal=uid, port=p["name"], slot=p["slot"], direction=p["direction"])
        if uid in tunnels:
            tunnel, ends = tunnels[uid]
            if len(ends) == 2 and uid == ends[0] and ends[1] in signals and signals[ends[1]][1][0] != ends[1]:
                wire, terms = signals[ends[1]]
                return dict(terminal=uid, kind="lpTun", node=tunnel.get("uid"), mode=tunnel.findtext("TunnelType", "00"),
                            outer=ends[1], wire=wire, source=origin(terms[0], seen))
        n = owners.get(uid)
        if n is None:
            return dict(terminal=uid, boundary="unresolved")
        kind = n.get("class")
        details = terminal(uid)
        result = dict(terminal=uid, node=n.get("uid"), kind=kind, declaration=details)
        terms = n.findall("termList/*")
        if kind == "sRN":
            const = nodes[uid].find("dco[@class='bDConstDCO']")
            if const is not None:
                result["constant_hex"] = const.findtext("ConstValue")
            return result
        if kind in ("iUse", "polyIUse"):
            t = next(t for t in terms if t.get("uid") == uid)
            result.update(target=n.findtext("label/textRec/text", "").strip('"'), slot=int(t.findtext("dco/paramIdx", "0")))
            return result
        if kind == "prim":
            result["primitive"] = n.findtext("primResID")
            if result["primitive"] not in ("1144", "1908", "5566", "1815"):
                return result
        elif kind not in ("nMux", "aReplace"):
            return result
        result["inputs"] = []
        for t in terms:
            tid = t.get("uid")
            if tid in signals and signals[tid][1][0] != tid:
                wire, ends = signals[tid]
                result["inputs"].append(dict(terminal=tid, wire=wire, declaration=terminal(tid), source=origin(ends[0], seen)))
        return result

    result = []
    for join in joins:
        args = {t.findtext("dco/parmIndex", "0"): t.get("uid") for t in join.findall("termList/*")}
        if set(args) != {"0", "1", "2"} or any(t not in signals for t in args.values()):
            result.append(dict(node=join.get("uid"), diagram=areas[join.get("uid")], status="拼接端未完整接线"))
            continue
        slots = {}
        for side, idx in (("high", "2"), ("low", "1")):
            sink = args[idx]
            wire, ends = signals[sink]
            comparisons = []
            for other in ends[1:]:
                node = owners.get(other)
                if node is None or node.findtext("primResID") != "1102":
                    continue
                for test in node.findall("termList/*"):
                    tid = test.get("uid")
                    if tid in signals and tid != other and signals[tid][1][0] != tid:
                        ref = origin(signals[tid][1][0], set())
                        if ref.get("constant_hex"):
                            comparisons.append(dict(node=node.get("uid"), operand=other, other_wire=signals[tid][0], constant=ref))
            slots[side] = dict(terminal=sink, wire=wire, declaration=terminal(sink), source=origin(ends[0], set()), comparisons=comparisons)
        wire, ends = signals[args["0"]]
        sinks = []
        for uid in ends[1:]:
            owner = owners.get(uid)
            sinks.append(dict(terminal=uid, declaration=terminal(uid), node=owner.get("uid") if owner is not None else None,
                              kind=owner.get("class") if owner is not None else None, primitive=owner.findtext("primResID") if owner is not None else None))
        result.append(dict(node=join.get("uid"), diagram=areas[join.get("uid")], operands=slots,
                           output=dict(terminal=args["0"], type=terminal(args["0"]), wire=wire, sinks=sinks)))
    return result


def original_call_connectors(root, table):
    """Compare every caller DCO with the same slot in its saved Function type, including Void positions."""
    flat, top, shift = table

    def flat_index(ref):
        match = re.fullmatch(r"TypeID\((\d+)\)", ref or "")
        return top.get(shift + int(match[1]) - 1) if match else None

    diagram_of = {n.get("uid"): d.get("uid") for d in root.iter() if d.get("class") == "diag" for n in d.findall("nodeList/*")}
    wires = {t.get("uid"): (w.get("uid"), pos) for d in root.iter() if d.get("class") == "diag"
             for w in d.findall("signalList/*") for pos, t in enumerate(w.findall("termList/*"))}
    results = []
    for node in root.iter():
        if node.get("class") not in ("iUse", "polyIUse"):
            continue
        connector = node.findtext("connectorTM")
        fun = flat_index(connector)
        signature = flat[fun] if fun is not None else None
        function_index = fun
        if signature is not None and node.get("class") == "polyIUse" and signature.get("Type") == "Cluster":
            members = [int(ref.get("TypeID")) for ref in signature.findall("TypeDesc")]
            if len(members) == 2 and flat[members[0]].get("Type") == "PolyVI" and flat[members[1]].get("Type") == "Function":
                function_index = members[1]
                signature = flat[function_index]
        args = signature.findall("TypeDesc") if signature is not None and signature.get("Type") == "Function" else []
        positions = []
        for term in node.findall("termList/*"):
            dco = term.find("dco")
            if dco is None:
                continue
            uid = term.get("uid")
            slot = int(dco.findtext("paramIdx", "0"))
            ref = dco.findtext("typeDesc")
            actual = flat_index(ref)
            dtype = flat[actual] if actual is not None else None
            declared = args[slot] if 0 <= slot < len(args) else None
            kind = dtype.get("Type") if dtype is not None else None
            flags = int(declared.get("Flags", "0"), 0) if declared is not None else None
            edge = wires.get(uid)
            side = "output" if int(dco.findtext("objFlags", "0")) & 1 else "input"
            assigned = kind is not None and kind != "Void"
            state = ("有线" if edge else "未接线") + ("输出" if side == "output" else "输入") if assigned else ("Void 空槽" if kind == "Void" else "类型待核")
            positions.append(dict(slot=slot, terminal=uid, type_ref=ref, flat_type=actual, kind=kind,
                                  name=dtype.get("Label") if dtype is not None else None, side=side if assigned else None,
                                  state=state, wire=edge[0] if edge else None, function_flags=flags,
                                  same_type=bool(declared is not None and actual == int(declared.get("TypeID"))),
                                  function_direction_matches=(flags is not None and (not assigned or bool(flags & 0x100) == (side == "output"))),
                                  wire_direction_matches=edge is None or assigned and (edge[1] == 0) == (side == "output")))
        results.append(dict(node=node.get("uid"), diagram=diagram_of[node.get("uid")], connector=connector,
                            function_flat=function_index, signature_found=signature is not None and signature.get("Type") == "Function",
                            target=node.findtext("label/textRec/text", "").strip('"'), pattern=signature.get("Pattern") if signature is not None else None, parameters=len(args),
                            positions=positions))
    return results


def connector_type_definitions(calls, table):
    flat = table[0]
    pending = {p["flat_type"] for call in calls for p in call["positions"] if p["flat_type"] is not None}
    pending.update(call["function_flat"] for call in calls if call["function_flat"] is not None)
    definitions = {}
    while pending:
        index = pending.pop()
        key = str(index)
        if key in definitions:
            continue
        desc = flat[index]
        definitions[key] = ET.tostring(desc, encoding="unicode").strip()
        pending.update(int(ref.get("TypeID")) for ref in desc.iter("TypeDesc") if ref.get("TypeID") is not None)
    return definitions


def numeric_endpoint_inventory(root, front, table, field_layout=False):
    observations = original_numeric_wire_types(root, table, front=front)
    numeric = re.compile(r"(?:Array\[\d+\] )*(?:(?:Num|Unit)(?:U?Int|Float|Complex)\w+|SubArray|FixedPoint)")
    differences, unresolved, output_casts, aggregate_casts, renamed_fields = [], [], [], [], []
    for row in observations:
        owner = row["owners"][1]
        indicator = owner and owner["kind"] == "fPDCO"
        aggregate = all(t and t.endswith("Cluster") for t in row["types"])
        if (indicator or aggregate) and row["type_refs"][0] != row["type_refs"][1]:
            names = []
            schema, leaves = native_indicator_schema(table, row["type_refs"], names, field_layout)
            if names:
                renamed_fields.append(dict(row, fields=names, indicator=bool(indicator)))
            if schema:
                evidence = dict(row, schema=schema, leaves=leaves)
                if names:
                    evidence["fields"] = names
                if indicator:
                    output_casts.append(evidence)
                if aggregate:
                    aggregate_casts.append(evidence)
        src, dst = row["types"]
        if not src or not dst:
            unresolved.append(row)
        elif src != dst and numeric.fullmatch(src) and numeric.fullmatch(dst):
            differences.append(row)
    return dict(endpoint_pairs=len(observations), numeric_differences=differences, unresolved=unresolved, output_casts=output_casts,
                aggregate_casts=aggregate_casts, renamed_fields=renamed_fields)


def call_fixed_formats(shape, raw_ref, table):
    """Independently walk each aggregate field in the caller's binary heap type table."""
    flat, top, shift = table
    ref = re.fullmatch(r"TypeID\((\d+)\)", raw_ref or "")
    if not ref:
        return shape, []
    restored, proofs = deepcopy(shape), []
    queue = [(restored, flat[top[shift + int(ref[1]) - 1]], [])]
    for detail, desc, path in queue:
        seen = set()
        while desc is not None and (desc.get("TypeID") is not None or desc.get("Type") == "TypeDef"):
            if id(desc) in seen:
                raise ValueError("cyclic native call type")
            seen.add(id(desc))
            desc = flat[int(desc.get("TypeID"))] if desc.get("TypeID") is not None else desc.find("TypeDesc")
        if desc is None:
            continue
        if detail.get("kind") == "Array" and desc.get("Type") == "Array" and detail.get("element_type"):
            queue.append((detail["element_type"], desc.find("TypeDesc"), path + ["元素"]))
        if detail.get("kind") == "Cluster" and desc.get("Type") == "Cluster":
            members, fields = desc.findall("TypeDesc"), detail.get("fields", [])
            if len(members) == len(fields):
                queue.extend((f["type"], m, path + [[i, f["name"]]]) for i, (f,m) in enumerate(zip(fields, members)))
        fmt = detail.get("numeric_format", {})
        if (fmt.get("encoding") == desc.get("Type") == "FixedPoint" and desc.get("DataVersion") == "1"
                and desc.get("DataEncoding") in ("0", "1")):
            values = dict(width=int(desc.get("Field1E")), integer_bits=int(desc.get("Field20")),
                          signed=desc.get("DataEncoding") == "1")
            if 1 <= values["width"] <= 64 and all(k not in fmt or fmt[k] == v for k, v in values.items()):
                if any(k not in fmt for k in values):
                    fmt.update(values)
                    proofs.append(dict(path=path, type_ref=raw_ref, **values))
    return restored, proofs


def original_frame_inventory(root):
    """Read definitions and active subdiagrams from the native heap, independent of emitted calls."""
    frames, disabled = [], set()
    for node in root.iter():
        if node.get("class") != "commentNode":
            continue
        diagrams = node.findall("diagramList/*")
        index = int(node.findtext("activeDiag", "0"), 16)
        if not 0 <= index < len(diagrams):
            raise ValueError("original disable selector is outside its diagrams")
        ids = [d.get("uid") for d in diagrams]
        frames.append(dict(node=node.get("uid"), index=index, diagram=ids[index], diagrams=ids))
        for position, diagram in enumerate(diagrams):
            if position != index:
                disabled.update(n.get("uid") for n in diagram.iter() if n.get("class") in ("iUse", "polyIUse"))
    wires = {t.get("uid"): (w.get("uid"), pos) for w in root.iter() if w.get("class") == "signal"
             for pos, t in enumerate(w.findall("termList/*"))}
    calls = []
    for node in root.iter():
        if node.get("class") not in ("iUse", "polyIUse"):
            continue
        pins = []
        for t in node.findall("termList/*"):
            if t.get("uid") in wires:
                wire, pos = wires[t.get("uid")]
                pins.append(dict(terminal=t.get("uid"), wire=wire, side="output" if pos == 0 else "input",
                                 slot=int(t.findtext("dco/paramIdx", "0"))))
        uid = node.get("uid")
        calls.append(dict(node=uid, enabled=uid not in disabled, label=node.findtext("label/textRec/text", "").strip('"'),
                          pins=pins))
    return dict(frames=frames, calls=calls)


def compare_frame_inventory(graph, native):
    expected = {c["node"] for c in native["calls"] if c["enabled"]}
    actual = {c["call_uid"].rsplit("::", 1)[-1] for c in graph.get("calls", []) + graph.get("external_calls", [])}
    return dict(遗漏启用调用=sorted(expected - actual), 多计禁用调用=sorted(actual - expected),
                启用帧记录一致=graph.get("disable_frames", []) == native["frames"])


def runtime_program_status(doc, statements, original):
    if original.get("additional_caller"):
        return "附加授权原件有框图，独立执行基准待证"
    if original.get("instance_of"):
        return "原件内嵌实例，旧执行基准未覆盖"
    verdict = compare_frame_inventory(doc["body"][0]["attrs"]["saved_graph"], original["native_frames"])
    if verdict["遗漏启用调用"] or verdict["多计禁用调用"] or not verdict["启用帧记录一致"]:
        return "启用帧或实际调用缺证"
    return "与冻结原件的执行表示一致" if statements == original["ast"] else "执行表示差异"


def native_call_slots(root, header, catalog, children, vi_bytes=None):
    """Read each connected subVI pin from its caller diagram and look up the callee's original connector."""
    if not header.get("calls"):
        return []
    from lv_trans._vendor.lvkit.cache_paths import _slug
    libraries = {_slug(Path(path)): sha for path, sha in header.get("archive_sources", {}).items()
                 if re.fullmatch("[0-9a-f]{64}", sha)}
    nodes = {n.get("uid"): n for n in root.iter() if n.get("class") in ("iUse", "polyIUse")}
    owners, wires = {}, {}
    for d in root.iter():
        if d.get("class") != "diag":
            continue
        for ref in d.findall("nodeList/*"):
            owners[ref.get("uid")] = d.get("uid")
        for w in d.findall("signalList/*"):
            ends = [t.get("uid") for t in w.findall("termList/*")]
            for end in ends:
                wires[(d.get("uid"), end)] = (w.get("uid"), ends)
    slots = []
    type_table = None
    for call in header["calls"]:
        prefix, uid = call["call_uid"].rsplit("::", 1)
        node = nodes[uid]
        saved = Path(call["callee"])
        member = saved.parts[-4:] if len(saved.parts) >= 4 and saved.parts[-4:-2] == ("cache", "llb") else ()
        library = libraries.get(saved.parent.name) if member else None
        candidates = [catalog[path] for path in children if path == call["callee"]
                      or catalog[path]["runtime_path"] == call["callee"]
                      or (catalog[path]["pinned_copy"] == saved.name and saved.parent.name == "originals"
                          and (saved.parent.parent.name == "pinned" or saved.parent.parent.name.startswith("pinned-")))
                      or (library and Path(path).parts[-4:] == member)]
        child = candidates[0] if len(candidates) == 1 else {}
        pins = {(p["direction"], p["slot"]): p for p in child.get("pins", []) if p["slot"] is not None}
        label = node.findtext("label/textRec/text", "").strip('"')
        for term in node.findall("termList/*"):
            terminal = term.get("uid")
            bound = wires.get((owners[uid], terminal))
            if not bound:
                continue
            wire, ends = bound
            dco = term.find("dco")
            side = "output" if terminal == ends[0] else "input"
            slot = int(dco.findtext("paramIdx", "0"))
            pin = pins.get((side, slot))
            ref = header["terminal_types"].get(prefix + "::" + terminal, {})
            shape = header["type_pool"].get(ref.get("type_id")) if ref.get("resolved") else None
            fixed = []
            if vi_bytes and shape is not None and pin and shape != pin["type"]:
                if type_table is None:
                    type_table = heap_type_table(vi_bytes)
                shape, fixed = call_fixed_formats(shape, dco.findtext("typeDesc"), type_table)
            slots.append(dict(node=uid, diagram=owners[uid], child=saved.name, source=child.get("digest"), library=library,
                raw_label=label, entry=child.get("entry", ""), terminal=terminal, wire=wire, ends=ends, side=side, slot=slot,
                name=pin["name"] if pin else None, public_name=pin["public_name"] if pin else None,
                type_ref=dco.findtext("typeDesc"), fixed_formats=fixed,
                saved_direction_matches=bool(int(dco.findtext("objFlags", "0")) & 1) == (side == "output"),
                connector_type_matches=bool(shape is not None and pin and shape == pin["type"])))
    return slots


def grade_visible_call_slots(statements, facts, members=(), aggregate_casts=()):
    """Validate only the named input/output slot, leaving data dependencies on separate wire facts."""
    calls = {}
    uses = set()
    assignments = Counter()
    escaped = set()
    for statement in statements:
        parents = {child: owner for owner in ast.walk(statement) for child in ast.iter_child_nodes(owner)}
        for n in ast.walk(statement):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                parent = parents.get(n)
                if not (isinstance(parent, ast.Attribute) and parent.value is n):
                    escaped.add(n.id)
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
                uses.add((n.value.id, n.attr))
            if not isinstance(n, ast.Assign) or len(n.targets) != 1 or not isinstance(n.targets[0], ast.Name):
                continue
            result = n.targets[0].id
            assignments[result] += 1
            op = n.value
            if (isinstance(op, ast.Call) and isinstance(op.func, ast.Attribute) and op.func.attr == "call_saved_vi"
                    and isinstance(op.func.value, ast.Name) and op.func.value.id == "_front" and len(op.args) == 2
                    and isinstance(op.args[0], ast.Name) and isinstance(op.args[1], ast.Constant)
                    and isinstance(op.args[1].value, str)):
                key = (op.args[0].id, op.args[1].value.rsplit(":", 1)[-1])
                if len({k.arg for k in op.keywords}) == len(op.keywords) and all(k.arg for k in op.keywords):
                    calls.setdefault(key, []).append((result, {k.arg: k.value for k in op.keywords}))
    edges = {(e["diagram"], e["wire"], e["sink"]): e for e in aggregate_casts
             if e.get("endpoints_match") and e.get("fields")}
    proven_fields = {}
    member_defaults = {(m["source"], p["slot"], p["name"]) for m in members for p in m.get("已核对的输入缺省", [])}
    connected = {(f["native"]["node"], f["native"]["public_name"]) for f in facts if f["kind"] == "子VI接线槽位"
                 and f["native"]["side"] == "output" and f["native"].get("connector_type_matches")}
    for fact in facts:
        if fact["kind"] not in ("子VI接线槽位", "未接线输入", "未接线输出"):
            continue
        pin = fact["native"]
        if not pin.get("entry"):
            continue
        observed = calls.get(("call_" + pin["entry"], pin["node"]), [])
        if fact["kind"] in ("未接线输入", "未接线输出"):
            if (len(observed) != 1 or not pin.get("source") or not pin.get("public_name")
                    or not all(pin.get(k) for k in ("same_type", "function_direction_matches", "wire_direction_matches"))):
                continue
            result, keywords = observed[0]
            if assignments[result] != 1 or None in keywords:
                continue
            if fact["kind"] == "未接线输入" and pin["public_name"] not in keywords:
                fact["正文省略实参"] = True
                if (pin["source"], pin["slot"], pin["name"]) in member_defaults:
                    fact["status"] = "正文省略该调用实参，同一答复内的被调入口缺省与原件一致"
            elif (fact["kind"] == "未接线输出" and result not in escaped
                  and (result, pin["public_name"]) not in uses
                  and all((pin["node"], name) in connected for var, name in uses if var == result)):
                fact["status"] = "正文仅按名读取该次返回的其他字段或完全不读返回值"
            continue
        if (len(observed) != 1 or not pin["saved_direction_matches"] or not pin["connector_type_matches"]
                or pin["raw_label"].casefold() != pin["child"].casefold()):
            continue
        result, keywords = observed[0]
        if assignments[result] != 1:
            continue
        if pin["side"] == "input" and pin["public_name"] in keywords:
            fact["status"] = "正文命名实参与原调用端和被调输入槽一致"
            edge = edges.get((pin.get("diagram"), pin.get("wire"), pin.get("terminal")))
            if edge and matches_wire_shape(keywords[pin["public_name"]], edge["schema"]):
                proven_fields[(edge["diagram"], edge["wire"], edge["source"], edge["sink"])] = edge["fields"]
        elif pin["side"] == "output" and (result, pin["public_name"]) in uses:
            fact["status"] = "正文读取的返回字段与原调用端和被调输出槽一致"
    for fact in facts:
        if fact["kind"] == "簇接线字段名变化":
            row = fact["native"]
            fields = proven_fields.get((fact["scope"], row["wire"], row["source_uid"], row["sink_uid"]), [])
            if any(all(row[k] == field[k] for k in ("path", "source", "destination", "kinds")) for field in fields):
                fact["status"] = "原调用接线两端的字段次序、读入名和写入名与正文实参转换一致"


def direct_output_wires(root, pins, program):
    """Locate direct port and Unbundle By Name returns in the decoded visible expression."""
    by_uid = {pin["uid"].rsplit("::", 1)[-1]: pin for pin in pins}
    inputs = {pin["name"]: (pin["name"], ()) for pin in pins if pin["direction"] == "input"}
    values = dict(inputs)
    def projection(expr):
        if isinstance(expr, ast.Name):
            return values.get(expr.id)
        if (isinstance(expr, ast.Call) and ast.dump(expr.func) == ast.dump(ast.parse("_front.field", mode="eval").body)
                and len(expr.args) == 3 and not expr.keywords and isinstance(expr.args[1], ast.Constant)
                and type(expr.args[1].value) is int and isinstance(expr.args[2], ast.Constant)
                and isinstance(expr.args[2].value, str)):
            base = projection(expr.args[0])
            if base:
                return base[0], base[1] + ((expr.args[1].value, expr.args[2].value),)
        return None
    for stmt in program[:-1]:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name, rhs = stmt.targets[0].id, stmt.value
            arg = ast.Name(id=name, ctx=ast.Load())
            if name in inputs and values.get(name) == inputs[name]:
                if (isinstance(rhs, ast.IfExp) and ast.dump(rhs.test) == ast.dump(ast.parse(name + " is None", mode="eval").body)
                        and ast.dump(rhs.orelse) == ast.dump(arg)):
                    continue
                if (isinstance(rhs, ast.BoolOp) and isinstance(rhs.op, ast.Or) and len(rhs.values) == 2
                        and ast.dump(rhs.values[0]) == ast.dump(arg) and isinstance(rhs.values[1], ast.List)
                        and not rhs.values[1].elts and any(p["name"] == name and p["type"]["kind"] == "Array" for p in pins)):
                    continue
            values[name] = projection(rhs)
        else:
            for node in ast.walk(stmt):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    values.pop(node.id, None)
    if not program or not isinstance(program[-1], ast.Return):
        return []
    returned = program[-1].value
    exprs = returned.elts if isinstance(returned, ast.Tuple) else [returned]
    outs = [p for p in pins if p["direction"] == "output"]
    if len(outs) != len(exprs):
        return []
    wires = {t.get("uid"): (w.get("uid"), w.find("termList/*").get("uid"))
             for w in root.iter() if w.get("class") == "signal" for t in w.findall("termList/*")[1:]}
    unbundle = {t.get("uid"): (t, n) for n in root.iter() if n.get("class") == "nMux" for t in n.findall("termList/*")}
    results = []
    for out, expr in zip(outs, exprs):
        read = projection(expr)
        dest = out["uid"].rsplit("::", 1)[-1]
        visited, path = [], []
        while read and dest in wires and dest not in visited:
            visited.append(dest)
            wire, source = wires[dest]
            if source in by_uid:
                pin = by_uid[source]
                if pin["direction"] != "input" or pin["name"] != read[0]:
                    break
                typ = pin["type"]
                fields = []
                for pos in reversed(path):
                    declared = typ.get("fields", [])
                    if pos < 0 or pos >= len(declared):
                        break
                    field = declared[pos]
                    fields.append((pos, re.sub(r"[^0-9a-z]+", "_", field["name"].lower()).strip("_")))
                    typ = field["type"]
                else:
                    if tuple(fields) == read[1] and typ == out["type"]:
                        results.append(dict(output=out["name"], input=pin["name"], fields=list(fields),
                                            wires=[wires[v][0] for v in reversed(visited)]))
                break
            if source not in unbundle:
                break
            field, node = unbundle[source]
            agg = node.find("dcoAgg")
            if agg is None or field.find("dco") is None or not int(field.findtext("dco/objFlags", "0")) & 1:
                break
            path.append(int(field.findtext("dco/i", "0")))
            dest = next((t.get("uid") for t in node.findall("termList/*")
                         if t.find("dco") is not None and t.find("dco").get("uid") == agg.get("uid")), None)
    return results


def native_diagram_rows(root, nodes):
    """Walk owned diagram lists so frame identity includes its parent, position, and any disabled ancestor."""
    rows, seen = [], set()

    def visit(uid, parent, owner, ordinal, disabled):
        if uid in seen:
            raise ValueError("original diagram has more than one owner")
        seen.add(uid)
        row = dict(uid=uid, parent=parent, owner=owner.get("uid") if owner is not None else None,
                   kind=owner.get("class") if owner is not None else "root", ordinal=ordinal, disabled=disabled)
        rows.append(row)
        for ref in nodes[uid].findall("nodeList/*"):
            node = nodes[ref.get("uid")]
            children = node.findall("diagramList/*")
            selected = int(node.findtext("activeDiag", "0"), 16) if node.get("class") == "commentNode" else None
            for index, child in enumerate(children):
                visit(child.get("uid"), uid, node, index, disabled or selected is not None and selected != index)

    visit(root.find("root").get("uid"), None, None, None, False)
    if seen != {uid for uid, node in nodes.items() if node.get("class") == "diag"}:
        raise ValueError("original diagram has no owning structure")
    return rows


def grade_diagram_rows(rows, facts, run):
    grouped = {row["uid"]: [] for row in rows}
    for fact in facts:
        if fact["scope"] in grouped:
            grouped[fact["scope"]].append(fact)
    for row in rows:
        local = grouped[row["uid"]]
        pending = Counter(f["kind"] for f in local if f["status"] == "待证")
        row.update(项目=len(local), 已证=len(local) - sum(pending.values()), 待证=dict(pending))
        if run != "completed":
            state = "当轮未正常交付"
        elif not local:
            state = "本图无独立计分项"
        elif pending:
            state = "帧内有待证项"
        else:
            state = "帧内所列项目已核对"
        row["正文状态"] = state


def diagram_report(items):
    lines = ["# 原框图逐帧核对", "", "每行对应原 BDHb 的一张子图。父图、结构节点和帧序号按原件记录。"
             "帧内计数只含归属于该图的项目，公共接口、调用闭包及父结构的选择条件在所属位置另外核验。"
             "保存为禁用的帧也保留其原位置与待证项。", "",
             "| VI | 子图 UID | 父图 | 所属结构及节点 | 帧序号（从零起） | 启用状态 | 帧内已证/项目 | 正文状态 | 待证类别及数量 |",
             "|---|---|---|---|---:|---|---:|---|---|"]
    for item in items:
        for row in item["子图逐帧核验"]:
            loc = "{:03d}/逐项核验.json".format(item["index"])
            name = item["vi"].replace("|", "&#124;")
            counts = "、".join("{} {}".format(key, value) for key, value in sorted(row["待证"].items()))
            lines.append("| [{:03d} {}]({}) | {} | {} | {} {} | {} | {} | {}/{} | {} | {} |".format(
                item["index"], name, loc, row["uid"], row["parent"] or "—", row["kind"], row["owner"] or "",
                row["ordinal"] if row["ordinal"] is not None else "—", "保存为禁用" if row["disabled"] else "允许执行",
                row["已证"], row["项目"], row["正文状态"], counts or "—"))
    return "\n".join(lines) + "\n"


def extra_diagram_facts(diagram, nodes, saved):
    """Enumerate executable nodes and constant terminals absent from the archived per-diagram inventory."""
    indexed = {row[0] for key in ("structures", "primitive_ids") for row in saved[key]}
    numeric = {row[1] for row in saved["decoded_numeric_constants"]}
    for ref in diagram.findall("nodeList/*"):
        uid = ref.get("uid")
        node = nodes[uid]
        kind = node.get("class")
        if uid not in indexed and kind not in ("sRN", "commentNode"):
            description = dict(uid=uid, kind=kind, terminals=[t.get("uid") for t in node.findall("termList/*")])
            if node.find("primResID") is not None:
                description["primitive"] = node.findtext("primResID")
            if kind == "select":
                description["selectors"] = [t.get("uid") for t in node.iter("dco") if t.get("class") == "caseSel"]
            yield "补充运算节点", description
        for term in node.findall("termList/*"):
            constant = term.find("dco[@class='bDConstDCO']")
            if constant is None or term.get("uid") in numeric:
                continue
            data = constant.findtext("ConstValue")
            raw = bytes.fromhex(data) if data is not None else None
            ddo = constant.find("ddo")
            yield "补充常量", dict(terminal=term.get("uid"), dco=constant.get("uid"),
                               representation=ddo.get("class") if ddo is not None else None,
                               size=len(raw) if raw is not None else None,
                               sha256=digest(raw) if raw is not None else None)


def audit_case(i, m, original, evidence, recorded, gold, closure_result, catalog, localized=True):
    prefix = m["folder"]
    raw = original.read(prefix + "BDHb.xml")
    file_name = Path(m["vi"]).name
    vi_bytes = original.read(prefix + file_name)
    assert digest(vi_bytes) == m["sha256"] == gold["source"]
    assert digest(raw) == gold["bdhb"]
    program = original.read(prefix + "logic.py").decode("utf8")
    native_fn = body(ast.parse(program))
    folder = "{:03d}_{}/".format(i, file_name)
    diagrams = json.loads(evidence.read(folder + "各子图原接线和正文定位.json"))
    pins = catalog[m["vi"]]["pins"]
    ref = json.loads(evidence.read(folder + "同源工作台IR索引.json"))
    ir_bytes = evidence.read(ref["archive_path"])
    assert digest(ir_bytes) == ref["sha256"] and ref["source"] == m["sha256"]
    ir = json.loads(ir_bytes)["ir"]
    label, source = analysis_logic(ir["vi_path"], ir_bytes.decode("utf8"))
    assert label.startswith("精简框图逻辑") and m["sha256"] in label
    expected_hash = [ast.dump(s) for s in native_fn.body]
    assert expected_hash == [ast.dump(s) for s in body(ast.parse(source)).body]
    native_xml = ET.fromstring(raw)
    front_bytes = original.read(prefix + "FPHb.xml")
    panel = front_panel_bindings(ET.fromstring(front_bytes), native_xml, pins)
    port_evidence = [r for r in json.loads(evidence.read("全批接口原图核验.json")) if r["vi"] == i]
    if (len(port_evidence) != len(pins) or any(r["sha256"] != m["sha256"] or r["checks"] <= 0 for r in port_evidence)
            or {(r["port"], r["slot"]) for r in port_evidence} != {(p["name"], p["slot"]) for p in pins}):
        raise ValueError("frozen interface type evidence differs from the original port inventory")
    defaults = catalog[m["vi"]]["defaults"]
    unused_records = catalog[m["vi"]].get("unused_records", [])
    if catalog[m["vi"]].get("layout"):
        source = source_with_unused_records(source, unused_records)
    literal_output = catalog[m["vi"]].get("literal_output")
    if literal_output:
        program = source_with_native_paths(program, pins[0], literal_output)
        source = source_with_native_paths(source, pins[0], literal_output)
    seed = catalog[m["vi"]].get("filter_seed")
    program = source_with_filter_seed(program, seed)
    source = source_with_filter_seed(source, seed)
    json_case = catalog[m["vi"]].get("json_case")
    program = native_json_program(program, json_case)
    source = native_json_program(source, json_case)
    program = source_with_array_defaults(program, pins, defaults)
    if catalog[m["vi"]].get("wiring"):
        output_casts = catalog[m["vi"]]["numeric_inventory"]["output_casts"]
        program = source_with_storage_types(program, pins, output_casts)
        source = source_with_storage_types(source, pins, output_casts)
        program = source_with_typed_default_zeros(program, pins, defaults)
    native_fn = body(ast.parse(program))
    expected_hash = [ast.dump(stmt) for stmt in native_fn.body]
    source = source_with_array_defaults(source_with_panel_labels(source, panel), pins, defaults)
    if catalog[m["vi"]].get("wiring"):
        source = source_with_typed_default_zeros(source, pins, defaults)
        source = source_with_connector_rules(source, catalog[m["vi"]]["own_connector"], defaults)
    if gold["scalar_case_contract"] or catalog[m["vi"]].get("detailed_cases"):
        source = source_with_case_labels(source, native_xml, pins)
    native_nodes = {x.get("uid"): x for x in native_xml.iter() if x.get("class") == "diag"}
    assert set(native_nodes) == {d["diagram"] for d in diagrams}
    facts = []
    def add(kind, native, scope):
        facts.append(dict(kind=kind, native=native, scope=scope, status="待证"))
    for p in pins:
        add("端子", [p["direction"], p["slot"], p["name"], p["type"]], file_name)
    for unused in unused_records:
        add("原图未用接线", unused, unused["scope"])
    for binding in panel:
        if (binding["name"] == "connector_slot_" + str(binding["slot"])
                and binding["native_label"] and binding["native_label"] != binding["name"]):
            add("面板原标签", [binding["name"], binding["native_label"]], file_name)
    wired = native_call_slots(native_xml, ir["body"][0]["attrs"]["saved_graph"], catalog, m["child_paths"], vi_bytes)
    for slot in wired:
        add("子VI接线槽位", slot, slot["diagram"])
    node_definitions = {n.get("uid"): n for n in native_xml.iter() if n.get("class") and n.get("uid")}
    for g in diagrams:
        for kind, native in extra_diagram_facts(native_nodes[g["diagram"]], node_definitions, g):
            add(kind, native, g["diagram"])
        assert g["source"] == m["sha256"]
        wires = {signal.get("uid"): [t.get("uid") for t in signal.findall("termList/*")]
                 for signal in native_nodes[g["diagram"]].findall("signalList/*")}
        if wires != g["edges"]:
            raise ValueError("Native wire endpoints changed for {} diagram {}".format(file_name, g["diagram"]))
        for wire, endpoints in wires.items():
            add("接线", [wire, endpoints], g["diagram"])
        for kind, key in (("Case范围", "case_ranges"), ("异类型接线", "typed_numeric_edges"),
                          ("输出接线", "output_edges"), ("结构", "structures"), ("原语", "primitive_ids"),
                          ("数值常量", "decoded_numeric_constants")):
            for native in g[key]:
                add(kind, native, g["diagram"])
    original_lines = program.splitlines()
    statements = [dict(line=n.lineno, end=n.end_lineno, kind=type(n).__name__,
                       source=original_lines[n.lineno-1].strip(), status="待证")
                  for n in ast.walk(native_fn) if isinstance(n, ast.stmt) and n is not native_fn]
    result = dict(index=i, vi=file_name, source=m["sha256"], diagrams=len(diagrams), facts=facts,
                  front_panel_sha256=digest(front_bytes), panel_bindings=panel, 子图逐帧核验=native_diagram_rows(native_xml, node_definitions),
                  冻结原图接口类型核对=dict(端子数=len(port_evidence), 比较项=sum(r["checks"] for r in port_evidence),
                                  差异=sum(len(r["differences"]) for r in port_evidence)),
                  statements=sorted(statements,key=lambda s:s["line"]), status="待证", native_status="待证")
    native_frames = catalog[m["vi"]]["native_frames"]
    dependencies = [catalog[path] for path in closure_members(m["vi"], catalog)]
    expected_closure = [member["digest"] for member in dependencies]
    expected_closure.extend(sorted({sha for member in dependencies for sha in member.get("additional_children", [])}))
    result["冻结调用闭包一致"] = bool(recorded and sorted(recorded["closure"]) == sorted(expected_closure))
    inventory = catalog[m["vi"]]["numeric_inventory"]
    mixed = {(row["diagram"], row["wire"], row["source"], row["sink"]): row for row in inventory["numeric_differences"]}
    result["原图端点遍历"] = dict(驱动端汇端对数=inventory["endpoint_pairs"], 未取得两端声明=inventory["unresolved"])
    for fact in list(facts):
        if fact["kind"] != "异类型接线":
            continue
        wire, src, src_type, dst, dst_type = fact["native"]
        row = mixed.pop((fact["scope"], wire, src, dst), None)
        if row is None:
            raise ValueError("frozen mixed-type wire missing from the original endpoint inventory")
        result.setdefault("原图异类型接线两端", []).append(dict(row, types_match=row["types"] == [src_type, dst_type]))
    for row in mixed.values():
        add("额外数值端子声明差异", row, row["diagram"])
    result["原图接线两端有序字段名差异"] = inventory["renamed_fields"]
    for row in inventory["renamed_fields"]:
        for field in row["fields"]:
            add("簇接线字段名变化", dict(wire=row["wire"], source_uid=row["source"], sink_uid=row["sink"],
                                   indicator=row["indicator"], **field), row["diagram"])
    result["原图聚合字段数值接线"] = inventory["aggregate_casts"]
    for row in inventory["aggregate_casts"]:
        if row not in inventory["output_casts"]:
            for leaf in row["leaves"]:
                add("内部簇字段转换", dict(wire=row["wire"], source_uid=row["source"], sink_uid=row["sink"], **leaf), row["diagram"])
    result["原图指示器数值写入"] = inventory["output_casts"]
    for row in inventory["output_casts"]:
        if row["schema"][0] == "fields":
            for leaf in row["leaves"]:
                add("输出簇字段转换", dict(wire=row["wire"], source_uid=row["source"], sink_uid=row["sink"], **leaf), row["diagram"])
    result["原图启用帧及全部调用"] = native_frames
    enabled = {c["node"]: c["enabled"] for c in native_frames["calls"]}
    connectors = [dict(call, enabled=enabled[call["node"]]) for call in catalog[m["vi"]]["connectors"]]
    result["连接板全槽与函数签名一致"] = all(
        call["signature_found"] and len(call["positions"]) == call["parameters"] and {p["slot"] for p in call["positions"]} == set(range(call["parameters"]))
        and all(p["same_type"] and p["function_direction_matches"] and p["wire_direction_matches"] for p in call["positions"])
        for call in connectors)
    result["原VI自身完整连接板"] = catalog[m["vi"]]["own_connector"]
    for pos in result["原VI自身完整连接板"]["positions"]:
        if pos.get("rule"):
            add("端子接线要求", pos, file_name)
    result["原图完整调用连接板"] = connectors
    result["原图全部半字拼接"] = catalog[m["vi"]]["joins"]
    for join in result["原图全部半字拼接"]:
        add("拼接高低半字及写入", join, join["diagram"])
    result["调用点VCTP类型索引"] = catalog[m["vi"]]["connector_types"]
    children = {catalog[path]["digest"]: catalog[path] for path in m["child_paths"]}
    targets = {c["node"]: c["source"] for c in wired if c["source"]}
    result["原图输入缺省"] = catalog[m["vi"]]["defaults"]
    for saved in result["原图输入缺省"].values():
        add("输入缺省", saved, file_name)
        if saved.get("default_type") == "Array" and saved.get("value"):
            add("非空数组缺省", dict(slot=saved["slot"], name=saved["name"], count=len(saved["value"]),
                                 data_sha256=saved["data_sha256"]), file_name)
    for call in connectors:
        if not call["enabled"]:
            continue
        for port in call["positions"]:
            if port["state"] in ("未接线输入", "未接线输出"):
                child = children.get(targets.get(call["node"]), {})
                side = "input" if port["state"] == "未接线输入" else "output"
                match = next((p for p in child.get("pins", []) if p["slot"] == port["slot"] and p["direction"] == side), None)
                native = dict(node=call["node"], target=call["target"], source=child.get("digest"), entry=child.get("entry"), **port)
                if match:
                    native.update(public_name=match["public_name"], name=match["name"], type=match["type"])
                    if side == "input":
                        native["default"] = child["defaults"].get(str(port["slot"]))
                add(port["state"], native, call["diagram"])
    result["冻结调用清单差异"] = compare_frame_inventory(ir["body"][0]["attrs"]["saved_graph"], native_frames)
    external = ir["body"][0]["attrs"]["saved_graph"].get("external_calls", [])
    if external:
        result["外部调用合同"] = external
        result["打包库接口核验"] = packed_interfaces(native_xml, ir["body"][0]["attrs"]["saved_graph"], recorded)
    header = ir["body"][0]["attrs"]["saved_graph"]
    types = {uid.rsplit("::", 1)[-1]: header["type_pool"][v["type_id"]]
             for uid, v in header["terminal_types"].items() if v.get("resolved")}
    filtered = native_filter_nonempty_field(native_xml, pins, types)
    if filtered:
        for field in filtered["initial_field_names"]:
            add("空数组常量元素的字段名变化", dict(terminal=filtered["initial"], **field), native_xml.find("root").get("uid"))
    if localized:
        precision = ao_limit_formula_in_answer(native_xml, wired, types, children, recorded)
        if precision:
            result["AO限值逐级舍入"] = precision
            pin = next(p for p in wired if p["node"] == precision["父调用"] and p["wire"] == precision["比例接线"])
            add("AO限值逐级舍入", dict(node=pin["node"], wire=pin["wire"], expression=precision["两输出逐级精度"]),
                pin["diagram"])
    if not recorded:
        result["reason"] = "没有该编号的工作台回执"
        return result
    assert recorded["source"] == m["sha256"] and recorded["index"] == i
    result["run"] = recorded["status"]
    if recorded.get("unavailable"):
        result["本轮未提供给模型的独立依赖"] = recorded["unavailable"]
    if recorded["question"] != "帮我分析一下这个 VI 的逻辑。" or recorded["model"] != "glm-5.4":
        raise ValueError("Unexpected question or model")
    if recorded["status"] != "completed" or not recorded["source_verified"] or not recorded["turns"]:
        codes = [t.get("http_status") for t in recorded["turns"] if t.get("http_status")]
        result["reason"] = ("模型服务 HTTP " + ",".join(map(str, codes)) if codes else
                            next((s for s in recorded["answer"].splitlines() if s.strip()), "本轮未取得已交付的完整模型正文"))
        return result
    answer_locations(recorded, facts, statements)
    if result["原图全部半字拼接"] and any(
            any(p.get("source", {}).get("primitive") == "1144" for p in j.get("operands", {}).values())
            for j in result["原图全部半字拼接"]):
        mapping = selector_halfword_receipt(recorded, localized)
        if mapping["正文明确指派"]:
            result["正文半字来源顺序"] = mapping
    index_sample = check_packed_index(evidence, native_xml, recorded, pins)
    if index_sample:
        result["拼接与写入"] = index_sample
        if (index_sample["低半字哨兵样例一致"] and index_sample["最高位置位样例一致"]
                and result.get("正文半字来源顺序", {}).get("高位Selector低位Index")):
            for fact in facts:
                if fact["kind"] != "拼接高低半字及写入":
                    continue
                written = fact["native"]["output"]
                if [written["terminal"]] + [p["terminal"] for p in written["sinks"]] == index_sample["拼接写入原线"]:
                    fact["status"] = "两端原始字段、半字顺序和 32 位补码写入样例均已核对"
        if not localized:
            precision = ao_limit_formula_in_answer(native_xml, wired, types, children, recorded, localized=False)
            if precision:
                result["AO限值逐级舍入"] = precision
    last = recorded["turns"][-1]
    result["answer_sha256"] = digest(recorded["answer"].encode("utf8"))
    if last["finish"] not in ("stop","end_turn","stop_sequence"):
        return result
    checker = selector_table(source) or statement_contract(source)
    if closure_result is None:
        candidate = delivered_candidate(checker, recorded["turns"])
    else:
        checker, candidate, members = closure_result
        result["checked_closure"] = members
    if candidate is None:
        result["reason"] = "模型正文未形成完整且逐项相符的结构化执行记录"
        if checker and hasattr(checker, "repair_hint"):
            result["mismatch"] = checker.repair_hint(last["text"])
        return result
    rendered = checker.render(candidate)
    actual = recorded["answer"].strip()
    if closure_result is None:
        if not actual.startswith(rendered) or not source_footer(actual[len(rendered):].strip()):
            return result
    if selector_table(source) and closure_result is None:
        order = [[pin["slot"], pin["name"]] for pin in pins if pin["direction"] == "output"]
        if (not gold["scalar_case_contract"] or visible_selector(actual[:len(rendered)], checker) != candidate
                or candidate != native_decisions(evidence, i, m["sha256"], native_nodes, order)):
            return result
        traced = trace_case_table(native_xml, pins, ir["body"][0]["attrs"]["saved_graph"])
        if not traced:
            return result
        cells, wires, constants, prims, selector = traced
        if candidate != {k: [[c["value"] for c in row] for row in rows] for k, rows in cells.items()}:
            result["native_status"] = "原始 Case 接线输出矛盾"
            return result
        mark_wiring_rules(facts, [[side, p[1], p[0], *p[2:]] for side, ports in (
            ("输入", checker.input_ports), ("输出", checker.output_ports)) for p in ports])
        mark_input_defaults(facts, pins, selector_default_rows(rendered, checker), [])
        result["原图逐格接线"] = cells
        result.update(status="分支表一致",native_status="原图有限分支全域一致")
        for fact in facts:
            if fact["kind"] in ("端子", "Case范围", "输出接线"):
                fact["status"] = "全域输入输出表一致"
            elif ((fact["kind"] == "接线" and fact["native"][0] in wires)
                  or (fact["kind"] == "数值常量" and fact["native"][1] in constants)
                  or (fact["kind"] == "原语" and fact["native"][0] in prims)
                  or (fact["kind"] == "结构" and fact["native"][0] == selector)
                  or (fact["kind"] == "补充运算节点" and fact["native"].get("selectors") == [selector])
                  or (fact["kind"] == "补充常量" and fact["native"]["terminal"] in constants)):
                fact["status"] = "逐格从原始选择器、接线和有符号常量推导一致"
        for statement in statements:
            statement["status"] = "所属分支已核对输入输出表"
        return result
    outputs = [p["name"] for p in pins if p["direction"]=="output"]
    delivered = visible_statements(rendered if closure_result is not None else actual[:len(rendered)])
    if delivered != candidate:
        result["status"] = "可见正文逐项解码矛盾"
        return result
    decoded = reconstructed_body(delivered["steps"], outputs)
    if decoded is None or [ast.dump(n) for n in decoded] != expected_hash:
        result["status"]="执行语义矛盾"
        return result
    mark_wiring_rules(facts, delivered["ports"])
    mark_input_defaults(facts, pins, delivered["ports"], decoded)
    confirmed = [r for r in unused_records if r["text"] in delivered.get("unused_connections", [])]
    constants = {r["terminal"] for r in confirmed if "terminal" in r}
    single_wires = {r["wire"] for r in confirmed if r.get("endpoints") == [r.get("driver"), r.get("outer")]}
    for fact in facts:
        kind, value = fact["kind"], fact["native"]
        if (kind == "原图未用接线" and value in confirmed
                or kind == "补充常量" and value["terminal"] in constants
                or kind == "数值常量" and value[1] in constants
                or kind == "接线" and value[0] in single_wires):
            fact["status"] = "原图未用端点、接线或常量内容已由模型原答及最终正文确认"
    if literal_output and verified_constant_return(decoded, pins[0], literal_output):
        result["原图常量簇直接输出"] = literal_output
        result["native_status"] = "原图常量簇全部字段及输出一致"
        for fact in facts:
            kind, value = fact["kind"], fact["native"]
            if (kind in ("接线", "输出接线") and value[0] == literal_output["wire"]
                    or kind == "补充常量" and value["terminal"] == literal_output["terminal"]):
                fact["status"] = "原常量类型解码、逐字节回写及正文有序字段一致"
    native_thresholds = catalog[m["vi"]].get("fixed_boolean")
    if native_thresholds:
        visible_circuit = fixed_boolean_answer(native_thresholds["outputs"], native_thresholds["input"], delivered["steps"])
        try:
            exact = visible_circuit and all(fixed_boolean_domain(expr) == fixed_boolean_domain(visible_circuit[name])
                                            for name, expr in native_thresholds["outputs"].items())
        except (TypeError, ValueError):
            exact = False
        if exact:
            result["定点输入全部位型"] = dict(位型数=65536, 输出真值数={name: bin(fixed_boolean_domain(expr)).count("1")
                                             for name, expr in visible_circuit.items()}, 原图=native_thresholds)
            result["native_status"] = "原图定点比较及布尔写入全域一致"
            for fact in facts:
                kind, value = fact["kind"], fact["native"]
                if (kind in ("接线", "输出接线") and value[0] in native_thresholds["wires"]
                        or kind == "原语" and value[0] in native_thresholds["operations"]
                        or kind == "补充运算节点" and value["uid"] in native_thresholds["operations"]
                        or kind == "数值常量" and value[1] in native_thresholds["constants"]
                        or kind == "补充常量" and value["terminal"] in native_thresholds["constants"]):
                    fact["status"] = "原图定点常量、参数顺序和布尔输出已核对全部位型"
    joined = catalog[m["vi"]].get("fixed_join")
    if joined:
        proven = {r["source"] for r in result.get("checked_closure", []) if r.get("定点比较全部位型") == 65536}
        child = children.get(targets.get(joined["call"]))
        if child and child["digest"] in proven and hall_join_answer(delivered, joined, child):
            result["定点原始位拼接及两路输出"] = dict(覆盖位型=65536, 布尔子VI=child["digest"], 原图=joined)
            result["native_status"] = "原图定点高字、UVW低字及两路I32输出全域一致"
            for fact in facts:
                kind, value = fact["kind"], fact["native"]
                if (kind in ("接线", "输出接线") and value[0] in joined["wires"]
                        or kind == "拼接高低半字及写入" and value["node"] == joined["join"]
                        or kind == "结构" and value == [joined["call"], "iUse"]
                        or kind == "原语" and value[0] in joined["nodes"]
                        or kind == "补充运算节点" and value["uid"] in joined["nodes"]
                        or kind == "数值常量" and value[1] in joined["constants"]
                        or kind == "补充常量" and value["terminal"] in joined["constants"]):
                    fact["status"] = "原始定点高字、三路布尔位、拼接两侧和两个输出均按原图核对"
    grade_visible_call_slots(decoded, facts, result.get("checked_closure", []), inventory["aggregate_casts"])
    result["直连输出的正文表达式"] = direct_output_wires(native_xml, pins, decoded)
    projected = {row["wires"][-1] for row in result["直连输出的正文表达式"]}
    for fact in facts:
        if fact["kind"] == "输出接线" and fact["native"][0] in projected:
            fact["status"] = "正文返回表达式的输入、字段索引及类型与原直连接线一致"
    declarations, fields = native_port_declarations(pins)
    if catalog[m["vi"]].get("wiring"):
        declarations = [p[:3] + [ordered_fixed_declarations(p[3])] for p in declarations]
        fields = [ordered_fixed_declarations(field) for field in fields]
    if [port[:4] for port in candidate["ports"]] != declarations or candidate.get("fields", []) != fields:
        result["status"] = "原端子或嵌套字段矛盾"
        return result
    result.update(status="完整函数语句一致", model_steps=len(candidate["steps"]),
                  expanded_field_types=candidate.get("expanded_fields", []))
    for statement in statements:
        statement["status"] = "模型正文反向重建一致"
    for index, (row, (line, _)) in enumerate(zip(candidate["steps"], checker.source_lines), 1):
        result.setdefault("正文语句", []).append(dict(index=index, material_line=line, model=row))
    for fact in facts:
        if fact["kind"]=="端子":
            fact["status"] = "正文与同源端子的方向、槽位、类型和有序字段一致"
        elif fact["kind"] == "面板原标签" and fact["native"] in candidate.get("panel_labels", []):
            fact["status"] = "模型原答和可见正文的端子名及面板标签一致"
    assert header["sha256"] == m["sha256"] and header["diagram_sha256"] == digest(raw)
    match_trace = {}
    independent = native_string_outputs(native_xml, pins, types, match_trace)
    if independent:
        try:
            answer_outputs = answer_string_outputs(candidate)
        except (KeyError, TypeError, ValueError):
            answer_outputs = None
        if independent != answer_outputs:
            result["native_status"]="原输出表达式矛盾"
        else:
            result["native_status"]="原图字符串全域一致"
            for fact in facts:
                if fact["kind"] in ("接线", "端子", "输出接线"):
                    fact["status"] = "原始端子连线推导与正文表达式一致"
                elif fact["kind"] == "原语" and fact["native"][0] in match_trace.get("匹配原语", []):
                    fact["status"] = "原 Match Pattern 的字面分隔符、起始偏移和返回槽位与正文一致"
                elif ((fact["kind"] == "补充运算节点" and fact["native"]["uid"] in match_trace["图形运算节点"])
                      or (fact["kind"] == "补充常量" and fact["native"]["terminal"] in match_trace["常量端"])):
                    fact["status"] = "原字符串运算或常量经实际接线到达对应正文输出"
            result["原图字符串输出路径"] = match_trace
            if match_trace["匹配原语"]:
                result["原图字符串分隔数据流"] = match_trace
    array_trace = {}
    arrays = native_array_outputs(native_xml, pins, types, array_trace)
    if arrays:
        try:
            decoded_arrays = answer_array_outputs(candidate)
        except (ValueError, KeyError):
            decoded_arrays = None
        qualified = "原图一维记录数组全域一致" if array_trace.get("bundles") else "原图一维 I32 数组全域一致"
        result["native_status"] = qualified if arrays == decoded_arrays else "原数组分支表达式待核"
        if array_trace.get("bundles"):
            result["原图完整写入的有序簇字段"] = array_trace["bundles"]
        result["原图数组输出"] = [[name, slot, value] for (name, slot), value in arrays.items()]
        if arrays == decoded_arrays:
            for fact in facts:
                if ((fact["kind"] in ("接线", "输出接线") and fact["native"][0] in array_trace["wires"])
                        or (fact["kind"] == "数值常量" and fact["native"][1] in array_trace["constants"])
                        or (fact["kind"] == "原语" and fact["native"][0] in array_trace["nodes"])
                        or (fact["kind"] == "补充运算节点" and fact["native"]["uid"] in array_trace["nodes"])
                        or (fact["kind"] == "补充常量" and fact["native"]["terminal"] in array_trace["constants"]
                            and fact["native"]["representation"] in ("indArr", "stdClust"))):
                    fact["status"] = "从原输出反向追踪的数组分支、接线和取值一致"
    pair_search = native_string_pair_search(native_xml, pins) if catalog[m["vi"]].get("detailed_cases") else None
    if pair_search and answer_string_pair_search(candidate, pair_search):
        result["原图字符串对首次命中搜索"] = pair_search
        result["native_status"] = "原图字符串对逐项首次命中与双输出一致"
        for fact in facts:
            kind, value = fact["kind"], fact["native"]
            if (kind in ("接线", "输出接线") and value[0] in pair_search["wires"]
                    or kind in ("原语", "结构") and value[0] in pair_search["operations"]
                    or kind == "补充运算节点" and value["uid"] in pair_search["operations"]):
                fact["status"] = "原图索引、首个相等即停止和两路末值写入与正文逐项一致"
    if json_case and answer_json_array_case(candidate, json_case):
        result["原图字符串数组逐帧与JSON输出"] = json_case
        result["native_status"] = "原图 U16 全域字符串数组与 JSON 双输出一致"
        unused = {r["terminal"] for r in unused_records if r.get("terminal") and r["text"] in candidate.get("unused_connections", [])}
        for fact in facts:
            kind, value = fact["kind"], fact["native"]
            if (kind in ("接线", "输出接线") and value[0] in json_case["wires"]
                    or kind == "结构" and value == [json_case["selector"], "caseSel"]
                    or kind == "补充运算节点" and value["uid"] == json_case["frames"]["structure"]
                    or kind == "Case范围" and [int(value["start"]), fact["scope"]] in json_case["frames"]["labels"]
                    or kind == "补充常量" and (value["terminal"] in json_case["constants"] or value["terminal"] in unused)
                    or kind == "原语" and value[:2] == [json_case["primitive"], "24201"]):
                fact["status"] = "原 Case 标签与默认帧、常量端和两路输出逐项核对"
    if filtered and seed:
        filtered["seed"] = seed
    if filtered and answer_filter_nonempty_field(candidate, filtered):
        if catalog[m["vi"]].get("detailed_cases"):
            select = node_definitions[filtered["case"]]
            control = select.find("termList/*/dco[@class='caseSel']")
            if control is not None:
                filtered["selector"] = control.get("uid")
                filtered["operations"] = filtered["operations"] + [filtered["case"]]
        result["原图按非空字段筛选记录"] = filtered
        result["native_status"] = "原图按非空字段筛选记录全域一致"
        for fact in facts:
            kind, value = fact["kind"], fact["native"]
            if seed and (kind == "簇接线字段名变化" and value["wire"] == seed["edge"]["wire"]
                         and value["source_uid"] == filtered["initial"]
                         or kind == "空数组常量元素的字段名变化" and value["terminal"] == filtered["initial"]):
                fact["status"] = "原空数组接线的有序字段转换与正文所写的移位寄存器初值一致"
            if (kind in ("接线", "输出接线") and value[0] in filtered["wires"]
                    or kind == "Case范围" or kind == "结构" and value[0] in (filtered["loop"], filtered["case"], filtered.get("selector"))
                    or kind == "原语" and value[0] == filtered["primitive"]
                    or kind == "补充运算节点" and value["uid"] in filtered["operations"]
                    or kind == "补充常量" and value["terminal"] == filtered["initial"]):
                fact["status"] = "原索引隧道、字段判空、两侧有序累加和移位寄存器与正文一致"
    maps = native_string_record_maps(native_xml, pins, types)
    if maps and answer_string_record_maps(candidate, maps, pins, defaults):
        result["原图逐元素映射字符串字段"] = maps
        result["native_status"] = "原图字符串字段逐元素映射全域一致"
        for fact in facts:
            kind, value = fact["kind"], fact["native"]
            if any(kind in ("接线", "输出接线") and value[0] in m["wires"]
                   or kind == "结构" and value[0] == m["loop"]
                   or kind == "补充运算节点" and value["uid"] in m["operations"]
                   or kind == "补充常量" and value["terminal"] == m["constant"] for m in maps):
                fact["status"] = "已逐线核对自动索引、记录常量及读写两侧字段位置"
    counted = native_counted_string_copy(native_xml, pins, types)
    if counted and answer_counted_string_copy(candidate, counted):
        result["原图按次数复制字符串数组"] = counted
        result["native_status"] = "原图按次数复制字符串数组全域一致"
        for fact in facts:
            kind, value = fact["kind"], fact["native"]
            if (kind in ("接线", "输出接线") and value[0] in counted["wires"]
                    or kind == "结构" and value[0] == counted["loop"]
                    or kind == "补充运算节点" and value["uid"] in counted["operations"]):
                fact["status"] = "原计数、循环索引、越界默认元素及尾数组顺序与正文一致"
    boolean = native_boolean_array_case(native_xml, pins, types)
    if boolean:
        visible = (answer_indexed_array_writer(candidate, boolean["selector"], boolean["loop"]["array"]) if boolean["loop"]
                   else answer_boolean_array_case(candidate, boolean["selector"]))
        result["原图布尔分支写数组"] = boolean
        if visible == boolean["paths"]:
            result["native_status"] = "原图布尔分支 I32 数组全域一致"
            for fact in facts:
                kind, value = fact["kind"], fact["native"]
                if (kind == "Case范围" or kind in ("接线", "输出接线") and value[0] in boolean["wires"]
                        or kind == "结构" and (value[0] == boolean["control"] or boolean["loop"] and value[0] == boolean["loop"]["node"])
                        or kind == "数值常量" and value[1] in boolean["constants"]
                        or kind == "补充常量" and value["terminal"] in boolean["constants"]
                        or kind == "补充运算节点" and (value["uid"] in boolean["nodes"] or value["uid"] == boolean["owner"])):
                    fact["status"] = "原布尔选择、隧道、数组元素次序和输出前缀与正文两支一致"
                elif (kind == "额外数值端子声明差异" and boolean["loop"] and value["endpoints_match"]
                      and value["types"] == ["Array[1] NumInt32", "NumInt32"]
                      and value["owners"][0] == {"dco": boolean["loop"]["element_owner"], "kind": "lpTun", "tunnel_type": "01"}
                      and [value["wire"], value["source"], value["sink"]] in boolean["loop"]["indexed_edges"]):
                    fact["status"] = "原索引隧道的一维 I32 数组在每轮取一个 I32，与正文遍历元素及用线一致"
        else:
            result["native_status"] = "原布尔分支数组写入与正文未能对应"
    float_trace = {}
    arithmetic = native_float_outputs(native_xml, pins, types, float_trace)
    if arithmetic:
        try:
            model_arithmetic = answer_float_outputs(candidate)
        except (ValueError, KeyError):
            model_arithmetic = None
        result["native_status"] = "原图浮点数据流一致" if arithmetic == model_arithmetic else "原浮点表达式矛盾"
        result["原图浮点输出"] = [[name, slot, value] for (name, slot), value in arithmetic.items()]
        if arithmetic == model_arithmetic:
            result["原图浮点接线核验"] = float_trace
            for fact in facts:
                if ((fact["kind"] in ("接线", "输出接线") and fact["native"][0] in float_trace["完整接线"])
                        or (fact["kind"] == "原语" and fact["native"][0] in float_trace["操作"])
                        or (fact["kind"] == "数值常量" and fact["native"][1] in float_trace["常量端"])
                        or (fact["kind"] == "补充运算节点" and fact["native"]["uid"] in float_trace["操作"])
                        or (fact["kind"] == "补充常量" and fact["native"]["terminal"] in float_trace["常量端"])):
                    fact["status"] = "原输出数值路径的运算、接线、精度边界与可见返回表达式相符"
    return result


def source_footer(value):
    return re.fullmatch(r"原始框图对照（保存图 IR）：[^\r\n]+[\\/][0-9a-f]{16}-ir\.json", value) is not None


def closure_members(root, registry):
    result = {}
    queue = [(root, 0)]
    for vi, depth in queue:
        if vi in result:
            continue
        result[vi] = depth
        queue.extend((child, depth + 1) for child in registry[vi]["child_paths"])
    return result


def checked_closure(record, depths, catalog):
    if not record or record["status"] != "completed" or len(depths) < 2:
        return None
    turns = record["turns"]
    if not turns or not all(turn.get("subject") for turn in turns):
        return None
    by_digest = {catalog[vi]["digest"]: catalog[vi]["contract"] for vi in depths}
    expanded = []
    for turn in turns:
        if not turn.get("part_keys"):
            expanded.append(turn)
            continue
        parts = read_group_reply(turn["text"])
        if not parts or [key for key, _ in parts] != turn["part_keys"]:
            continue
        if turn["finish"] not in ("stop", "end_turn", "stop_sequence"):
            continue
        group = []
        for key, text in parts:
            sha, position = key.split(":")
            contract = by_digest.get(sha)
            page = int(position) - 1
            if not contract or page < 0:
                break
            divisions = ([contract.pages(target_chars=w) for w in (2500, 3200, 4000, 5000)]
                         if hasattr(contract, "pages") else [[contract]])
            if not any(page < len(pages) and pages[page].checked_rows(text) is not None for pages in divisions):
                break
            group.append(dict(subject=sha, text=text, finish=turn["finish"]))
        if len(group) == len(parts):
            expanded.extend(group)
    turns = expanded
    expected = {catalog[vi]["digest"] for vi in depths}
    if {turn["subject"] for turn in turns} != expected:
        return None
    sections = []
    members = []
    root_result = None
    for vi in depths:
        item = catalog[vi]
        contract = item["contract"]
        member_turns = [t for t in turns if t["subject"] == item["digest"]]
        answer = delivered_candidate(contract, member_turns)
        if answer is None:
            return None
        if item["decisions"] is not None:
            if answer != item["decisions"]:
                return None
            row_count = sum(len(v) for v in answer.values())
        else:
            outputs = [p[2] for p in answer["ports"] if p[0] == "输出"]
            restored = reconstructed_body(answer["steps"], outputs)
            if restored is None or [ast.dump(s) for s in restored] != item["ast"]:
                return None
            row_count = len(answer["steps"])
        section = "### " + Path(vi).name + "\n\n" + item["label"] + "\n\n" + contract.render(answer)
        pos = record["answer"].find(section)
        if pos < 0:
            return None
        actual_section = record["answer"][pos:pos + len(section)].partition(item["label"] + "\n\n")[2]
        visible = (visible_selector(actual_section, contract) if item["decisions"] is not None
                   else visible_statements(actual_section))
        if visible != answer:
            return None
        sections.append((pos, section))
        member = dict(vi=Path(vi).name, source=item["digest"], rows=row_count)
        if item.get("fixed_boolean") and item["decisions"] is None:
            circuit = item["fixed_boolean"]
            parsed = fixed_boolean_answer(circuit["outputs"], circuit["input"], visible["steps"])
            try:
                if parsed and all(fixed_boolean_domain(t) == fixed_boolean_domain(parsed[k]) for k, t in circuit["outputs"].items()):
                    member["定点比较全部位型"] = 65536
            except (TypeError, ValueError):
                pass
        if item.get("defaults"):
            checks = [dict(kind="输入缺省", native=value, status="待证") for value in item["defaults"].values()]
            if item["decisions"] is not None:
                mark_input_defaults(checks, item["pins"], selector_default_rows(actual_section, contract), [])
            else:
                mark_input_defaults(checks, item["pins"], visible["ports"], restored)
            member["已核对的输入缺省"] = [dict(slot=f["native"]["slot"], name=f["native"]["name"])
                                  for f in checks if f["status"] != "待证"]
        members.append(member)
        if depths[vi] == 0:
            root_result = (contract, answer, members)
    combined = "\n\n".join(section for _, section in sorted(sections))
    delivered = record["answer"].strip()
    if not delivered.startswith(combined):
        return None
    footer = delivered[len(combined):].strip()
    if not source_footer(footer):
        return None
    return root_result


def restore_fixed_formats(pins, audited, corrections):
    """Apply only raw-panel-proved precision fields missing from the frozen declaration export."""
    if len(pins) != len(audited):
        raise ValueError("frozen and audited port counts differ")
    for pin, verified in zip(pins, audited):
        if (any(pin[k] != verified[k] for k in ("name", "public_name", "direction", "slot"))
                or pin["uid"].rsplit("::", 1)[-1] != verified["uid"].rsplit("::", 1)[-1]):
            raise ValueError("frozen and audited port identities differ")
        changes = {(path, key): (value, old) for path, key, value, old in corrections.get((pin["name"], pin["slot"]), [])}
        stack = [(pin["name"], pin["type"])]
        while changes and stack:
            path, detail = stack.pop()
            fmt = detail.get("numeric_format") or {}
            if fmt.get("encoding") == "FixedPoint":
                for key in ("width", "integer_bits", "signed"):
                    if (path, key) in changes:
                        value, old = changes.pop((path, key))
                        if old is not None or key in fmt:
                            raise ValueError("unsupported change to a present fixed-point format")
                        fmt[key] = value
            if detail.get("element_type"):
                stack.append((path + "[]", detail["element_type"]))
            stack.extend((path + "." + f["name"], f["type"]) for f in detail.get("fields", []))
        if changes or pin["type"] != verified["type"]:
            raise ValueError("port type differs beyond source-proved fixed-point corrections")
    return pins


def original_catalog(original, evidence, wiring=False, panel_readback=(), layout=False, field_layout=False, detailed_cases=False, empty_shift_layout=False):
    manifest = json.loads(original.read("manifest.json"))
    gold = json.loads(evidence.read("原件核验.json"))["frames"]
    if len(manifest) != len(gold) or len({r["sha256"] for r in manifest}) != len(manifest):
        raise ValueError("invalid cohort")
    registry = {r["vi"]: r for r in manifest}
    if any(r["index"] not in range(1, len(manifest) + 1) for r in panel_readback):
        raise ValueError("readback outside the original manifest")
    pinned = json.loads(evidence.read("原件路径绑定.json"))
    audited_ports = json.loads(evidence.read("本次工作台接口声明.json"))
    corrections = json.loads(evidence.read("原接口六处定点格式差异.json"))
    catalog = {}
    for i, m in enumerate(manifest, 1):
        fixes = {(r["port"], r["slot"]): r["differences"] for r in corrections if r["vi"] == i and r["sha256"] == m["sha256"]}
        pins = restore_fixed_formats(json.loads(original.read(m["folder"] + "declarations.json")), audited_ports[str(i)], fixes)
        folder = "{:03d}_{}/".format(i, Path(m["vi"]).name)
        ref = json.loads(evidence.read(folder + "同源工作台IR索引.json"))
        raw = evidence.read(ref["archive_path"]).decode("utf8")
        doc = json.loads(raw)["ir"]
        label, source = analysis_logic(doc["vi_path"], raw)
        if digest(raw.encode("utf8")) != ref["sha256"] or doc["body"][0]["attrs"]["source_sha256"] != m["sha256"]:
            raise ValueError("callee interface IR has a different source")
        direct = re.search(r"^# 直接调用的 VI：(.+)$", source, re.M)
        children = json.loads(direct[1]) if direct else []
        native_root = ET.fromstring(original.read(m["folder"] + "BDHb.xml"))
        vi = original_rsrc(original.read(m["folder"] + Path(m["vi"]).name))
        type_table = heap_type_table(vi)
        front = ET.fromstring(original.read(m["folder"] + "FPHb.xml"))
        panel = front_panel_bindings(front, native_root, pins)
        defaults = saved_panel_defaults(vi, front, pins, panel, type_table)
        bind_native_panel_readback(i, m["sha256"], front, pins, panel, type_table, defaults,
                                   [r for r in panel_readback if r["index"] == i])
        own_connector = original_public_connector(vi, type_table, panel)
        archived_program = original.read(m["folder"] + "logic.py").decode("utf8")
        unused_records = original_unused_records(native_root)
        if layout:
            source = source_with_unused_records(source, unused_records)
        literal_output = native_constant_output(vi, native_root, pins, type_table)
        if literal_output:
            archived_program = source_with_native_paths(archived_program, pins[0], literal_output)
            source = source_with_native_paths(source, pins[0], literal_output)
        archived_program = source_with_array_defaults(archived_program, pins, defaults)
        source = source_with_array_defaults(source, pins, defaults)
        numeric_inventory = numeric_endpoint_inventory(native_root, front, type_table, field_layout)
        if wiring:
            archived_program = source_with_storage_types(archived_program, pins, numeric_inventory["output_casts"])
            source = source_with_storage_types(source, pins, numeric_inventory["output_casts"])
            archived_program = source_with_typed_default_zeros(archived_program, pins, defaults)
            source = source_with_typed_default_zeros(source, pins, defaults)
        json_case = native_json_array_case(native_root, pins, type_table) if detailed_cases else None
        if detailed_cases:
            source = source_with_case_labels(source, native_root, pins)
            source = native_json_program(source, json_case)
            archived_program = native_json_program(archived_program, json_case)
        seed = original_filter_seed(native_root, pins, doc["body"][0]["attrs"]["saved_graph"], numeric_inventory["aggregate_casts"]) if empty_shift_layout else None
        archived_program = source_with_filter_seed(archived_program, seed)
        source = source_with_filter_seed(source, seed)
        original_body = body(ast.parse(archived_program))
        decisions = None
        if re.search(r'# 接口声明 (?:输入|输出) 连接板槽 \d+ "connector_slot_\d+"', source):
            panel_root = ET.fromstring(original.read(m["folder"] + "FPHb.xml"))
            diagram_root = ET.fromstring(original.read(m["folder"] + "BDHb.xml"))
            source = source_with_panel_labels(source, front_panel_bindings(panel_root, diagram_root, pins))
        if wiring:
            source = source_with_connector_rules(source, own_connector, defaults)
        contract = statement_contract(source, children)
        if gold[i - 1]["scalar_case_contract"]:
            root = ET.fromstring(original.read(m["folder"] + "BDHb.xml"))
            order = [[p["slot"], p["name"]] for p in pins if p["direction"] == "output"]
            ids = {n.get("uid") for n in root.iter() if n.get("class") == "diag"}
            decisions = native_decisions(evidence, i, m["sha256"], ids, order)
            contract = selector_table(source_with_case_labels(source, root, pins))

        joins = original_join_paths(native_root, pins, type_table)
        connectors = original_call_connectors(native_root, type_table)
        header = doc["body"][0]["attrs"]["saved_graph"]
        terminal_types = {uid.rsplit("::", 1)[-1]: header["type_pool"][v["type_id"]]
                          for uid, v in header["terminal_types"].items() if v.get("resolved")}
        floats = native_float_outputs(native_root, pins, terminal_types)
        catalog[m["vi"]] = dict(digest=m["sha256"], label=label, contract=contract, decisions=decisions,
                                entry=doc["body"][0]["attrs"]["entry"], runtime_path=doc["vi_path"],
                                pinned_copy=pinned[m["vi"]]["copy"] if pinned.get(m["vi"], {}).get("source") == m["sha256"] else None,
                                pins=pins, child_paths=m["child_paths"], native_frames=original_frame_inventory(native_root),
                                numeric_inventory=numeric_inventory, connectors=connectors, defaults=defaults, float_expressions=floats, joins=joins, own_connector=own_connector, wiring=wiring,
                                unused_records=unused_records, layout=layout, literal_output=literal_output, json_case=json_case, detailed_cases=detailed_cases, filter_seed=seed,
                                fixed_boolean=native_fixed_boolean_outputs(native_root, pins, type_table),
                                fixed_join=native_hall_join(native_root, pins, type_table, joins),
                                connector_types=connector_type_definitions(connectors, type_table),
                                ast=[ast.dump(s) for s in original_body.body])
    return manifest, gold, registry, catalog


NATIVE_OUTPUT_PROOFS = ("原图字符串对逐项首次命中与双输出一致", "原图 U16 全域字符串数组与 JSON 双输出一致", "原图常量簇全部字段及输出一致", "原图定点高字、UVW低字及两路I32输出全域一致", "原图定点比较及布尔写入全域一致", "原图按非空字段筛选记录全域一致", "原图字符串字段逐元素映射全域一致", "原图按次数复制字符串数组全域一致", "原图布尔分支 I32 数组全域一致", "原图有限分支全域一致", "原图字符串全域一致", "原图一维 I32 数组全域一致", "原图一维记录数组全域一致")


def archived_source_index(original, manifest, catalog):
    """Include a genuine saved VI specialization only when its named RSRC is in the original."""
    from lv_trans._vendor.lvkit.extractor import _make_read_po, labview_text_encoding, vi_instance_bytes
    from lv_trans._vendor.pylabview.LVrsrcontainer import VI
    index = {v["digest"]: v for v in catalog.values()}
    for m in manifest:
        name = Path(m["vi"]).name
        data = original.read(m["folder"] + name)
        if b"VINS" not in data:
            continue
        stream = io.BytesIO(data)
        stream.name = name
        container = VI(_make_read_po(raw_connectors=False), rsrc_fh=stream, text_encoding=labview_text_encoding())
        block = container.get("VINS")
        if not block or 0 not in block.sections:
            continue
        directory = block.getData(0).read()
        for match in re.finditer(rb"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\.vi", directory):
            member = match[0].decode("ascii")
            sha = digest(vi_instance_bytes(container, member))
            index.setdefault(sha, dict(digest=sha, instance_of=m["sha256"], name=member))
    return index


def additional_original_interface(vi):
    """Resolve supplementary callers' source ports directly from the callee's own saved resources."""
    panel = vi.get_or_raise("FPHb")
    panel.parseData()
    front = ET.Element("Section")
    panel.exportXMLSectionData(front, panel.active_section_num, panel.sections[panel.active_section_num], "frozen")
    objects = {node.get("uid"): node for node in front.iter() if node.get("class") == "fPDCO"}
    array = front.find(".//conPane/cons")
    if array is None:
        raise ValueError("supplementary VI has no saved connector pane")
    bindings = []
    slot = -1
    for entry in array:
        slot = int(entry.get("index", slot + 1))
        link = entry.find("ConnectionDCO")
        if link is None:
            continue
        control = objects[link.get("uid")]
        label = [part.findtext("textRec/text") for part in control.findall("ddo/partsList/*")
                 if part.get("class") == "label" and part.findtext("partID") == "16"]
        if len(label) != 1:
            raise ValueError("supplementary connector label is ambiguous")
        bindings.append(dict(slot=slot, name=label[0].strip('"'), type_ref=control.findtext("typeDesc"),
                             panel_uid=control.get("uid"),
                             direction="output" if int(control.findtext("objFlags", "0")) & 1 else "input"))
    table = heap_type_table(vi)
    connector = original_public_connector(vi, table, bindings)
    if (connector["status"] != "本 VI 的连接板槽及类型一致"
            or len(connector["positions"]) != int(array.get("elements"))):
        raise ValueError("supplementary connector pane disagrees with original Function signature")
    return dict(bindings=bindings, connector=connector, types=connector_type_definitions([connector], table))


def bind_additional_sources(index, catalog, spec, archive, paths=None):
    """Keep each separately authorized file bound to an enabled call in a pinned original."""
    specifications = (spec or {}).get("additional_sources", [])
    provided = {Path(path).name: Path(path) for path in paths or ()}
    if paths is not None and set(provided) != {entry["name"] for entry in specifications}:
        raise ValueError("additional VI files differ from the frozen source manifest")
    for entry in specifications:
        name, sha, caller = entry["name"], entry["sha256"], entry["caller_sha256"]
        if (Path(name).name != name or "/" in name or "\\" in name or not name.lower().endswith(".vi")
                or not re.fullmatch("[a-f0-9]{64}", sha) or sha in index or caller not in index):
            raise ValueError("invalid additional VI identity")
        call = next((c for c in index[caller]["native_frames"]["calls"] if c["node"] == entry["call_node"]), None)
        if not call or not call["enabled"] or call["label"] != name:
            raise ValueError("additional VI is not bound to the declared original call")
        key = "附加授权原件/" + sha + "/" + name
        data = provided[name].read_bytes() if paths is not None else archive.read(key)
        vi = original_rsrc(data)
        if digest(data) != sha or vi.get("BDHb") is None:
            raise ValueError("additional VI lacks the declared source diagram")
        if paths is not None:
            archive.writestr(key, data)
        interface = additional_original_interface(vi)
        interface_entry = key.rpartition("/")[0] + "/原件接口.json"
        if paths is not None:
            archive.writestr(interface_entry, json.dumps(interface, ensure_ascii=False))
        elif json.loads(archive.read(interface_entry)) != interface:
            raise ValueError("archived supplementary connector differs from the original VI")
        index[caller].setdefault("additional_children", []).append(sha)
        index[sha] = dict(digest=sha, name=name, additional_caller=caller, own_connector=interface["connector"])


def verify_receipt_sources(record, depths, catalog, index):
    if not record:
        return
    closure = record["closure"]
    baseline = {catalog[v]["digest"] for v in depths}
    if (len(closure) != len(set(closure)) or record["source"] not in closure or not set(closure) <= set(index)
            or any(info["instance_of"] not in closure for sha in closure
                   for info in [index[sha]] if info.get("instance_of"))):
        raise ValueError("request includes material outside the frozen cohort and its bound instances")
    additional = {sha for sha in closure if index[sha].get("additional_caller") in baseline
                  and index[sha].get("additional_caller") in closure}
    if any(not index[sha].get("instance_of") for sha in set(closure) - baseline - additional):
        raise ValueError("additional source is not an embedded specialization of the frozen input")
    if (record["status"] == "completed" and set(closure) - additional != baseline
            and not any(catalog[v]["native_frames"]["frames"] for v in depths)):
        raise ValueError("unexpected change to a frozen closure without a disable structure")


def mark_indicator_facts(item, casts):
    item["输出数值转换正文核验"] = casts
    proven = {(c["diagram"], c["wire"], *c["endpoints"]) for c in casts}
    for fact in item["facts"]:
        if fact["kind"] == "额外数值端子声明差异":
            r = fact["native"]
            if (r["diagram"], r["wire"], r["source"], r["sink"]) in proven:
                fact["status"] = "原输出接线的目标表示与模型原答、交付正文的写入转换一致"
        elif fact["kind"] == "簇接线字段名变化":
            r = fact["native"]
            matches = [field for c in casts if (c["diagram"], c["wire"], *c["endpoints"]) ==
                       (fact["scope"], r["wire"], r["source_uid"], r["sink_uid"]) for field in c.get("fields", [])]
            if any(all(r[k] == field[k] for k in ("path", "source", "destination", "kinds")) for field in matches):
                fact["status"] = "原图两侧有序字段名与模型原答及最终正文的输出转换一致"
        elif fact["kind"] == "输出簇字段转换":
            r = fact["native"]
            if (fact["scope"], r["wire"], r["source_uid"], r["sink_uid"]) in proven:
                fact["status"] = "原字段序号及两端表示与最终写入的完整转换结构一致"


def grade_item(item, depths):
    for fact in item["facts"]:
        if fact["kind"] == "AO限值逐级舍入":
            verified = item["AO限值逐级舍入"]["正文明确包含正确逐级舍入"]
            fact["status"] = "两输出的原始舍入顺序与正文所有限值公式一致" if verified else "待证"
    if "子图逐帧核验" in item:
        grade_diagram_rows(item["子图逐帧核验"], item["facts"], item.get("run"))
    pending = Counter(f["kind"] for f in item["facts"] if f["status"] == "待证")
    item["待证项目数"] = dict(pending)
    # Packed members are judged only at the connected caller interface.
    external = all(p["模型原答明示"] and p["最终正文明示"] and p["最终正文完整类型"] and p["端点同型"] for call in item.get("打包库接口核验", [])
                   for p in call["pins"])
    item["逐项通过"] = bool(item.get("run") == "completed" and item["native_status"] in NATIVE_OUTPUT_PROOFS
                         and item["status"] in ("分支表一致", "完整函数语句一致")
                         and item.get("冻结原图接口类型核对", {}).get("差异") == 0
                         and all(e["endpoints_match"] and e["types_match"] for e in item.get("原图异类型接线两端", []))
                         and item.get("连接板全槽与函数签名一致", True)
                         and not item.get("本轮未提供给模型的独立依赖") and item.get("冻结调用闭包一致", True)
                         and item.get("material_status") == "闭包与执行表示一致" and not pending
                         and all(s["status"] != "待证" for s in item["statements"]) and external
                         and (len(depths) == 1 or len(item.get("checked_closure", [])) == len(depths)))


def observed_completion(record):
    return bool(record["status"] == "completed" and record["source_verified"] and record["answer"] and
                record["turns"] and record["turns"][-1]["finish"] in ("stop", "end_turn", "stop_sequence"))


def observed_provider(record):
    return any(t.get("http_status") or t["finish"] in ("stop", "end_turn", "stop_sequence", "length",
               "max_tokens", "tool_use", "tool_calls", "model_context_window_exceeded") for t in record["turns"])


def frozen_phases(spec, manifest):
    if spec["source_hashes"] != [m["sha256"] for m in manifest]:
        raise ValueError("frozen candidate uses a different cohort or order")
    numbers = spec["normal"] + spec["restricted"]
    if (sorted(numbers) != list(range(1, len(manifest) + 1)) or not spec["implementation"]
            or any(not re.fullmatch("[0-9a-f]{64}", value) for value in spec["implementation"].values())):
        raise ValueError("invalid frozen candidate scope or implementation fingerprints")
    phases = {}
    for group in ("normal", "restricted"):
        phase = spec[group + "_phase"]
        if not re.fullmatch(r"responses-[a-z0-9-]+", phase):
            raise ValueError("invalid frozen candidate phase")
        phases.update((i, phase) for i in spec[group])
    return phases


def check_frozen_receipt(record, index, spec, phase):
    if (not record or record["index"] != index or record["source"] != spec["source_hashes"][index - 1]
            or record["question"] != spec["question"] or record["model"] != spec["model"]
            or record.get("implementation") != spec["implementation"]
            or record.get("workspace") != spec.get("workspaces", {}).get(str(index), phase.replace("responses-", "work-", 1))):
        raise ValueError("case {:03d} has no matching real receipt for the frozen candidate".format(index))


def pack(args, temporary):
    totals = []
    completed_once = 0
    reached_provider = 0
    historical = {}
    fact_counts = Counter()
    fact_outcomes = Counter()
    statement_counts = Counter()
    with zipfile.ZipFile(args.originals) as original, zipfile.ZipFile(args.evidence) as evidence, zipfile.ZipFile(
            temporary, "w", zipfile.ZIP_DEFLATED) as target:
        spec = json.loads(args.frozen_candidate.read_bytes()) if getattr(args, "frozen_candidate", None) else None
        readback = []
        if getattr(args, "native_defaults", None):
            raw_readback = args.native_defaults.read_bytes()
            readback = json.loads(raw_readback)
            target.writestr("LabVIEW原生初值回读.json", raw_readback)
        manifest, gold, registry, catalog = original_catalog(original, evidence, bool(spec and spec.get("wiring_rules")), readback,
                                                         bool(spec and spec.get("check_layout")), bool(spec and spec.get("check_field_names")),
                                                         bool(spec and spec.get("detailed_cases")), bool(spec and spec.get("empty_shift_layout")))
        by_digest = archived_source_index(original, manifest, catalog)
        bind_additional_sources(by_digest, catalog, spec, target, getattr(args, "additional_vi", []) or [])
        phases = frozen_phases(spec, manifest) if spec is not None else {}
        frozen_provider = frozen_completed = 0
        if spec is not None:
            target.writestr("冻结候选版本.json", json.dumps(spec, ensure_ascii=False, indent=2))
        cache = {}
        for i, (m, g) in enumerate(zip(manifest, gold), 1):
            primary = [d for d in args.responses if d.name == phases[i]] if spec is not None else args.responses
            directory, rr = model_receipt(primary, i)
            if spec is not None:
                check_frozen_receipt(rr, i, spec, phases[i])
                frozen_provider += observed_provider(rr)
                frozen_completed += observed_completion(rr)
            depths = closure_members(m["vi"], registry)
            verify_receipt_sources(rr, depths, catalog, by_digest)
            certified = checked_closure(rr, depths, catalog)
            item = audit_case(i, m, original, evidence, rr, g, certified, catalog, bool(spec and spec.get("localized_ao")))
            if args.runtime_root and rr and (rr["status"] == "completed" or rr["source_verified"] and rr["turns"]):
                actual = archive_runtime_materials(args.runtime_root, directory, rr, by_digest, target, cache)
                mark_default_facts(item, actual.get("原数组缺省正文核验", []))
                mark_indicator_facts(item, actual.get("输出数值转换正文核验", []))
                if "成员原接口与最终正文" in actual:
                    mark_member_interfaces(item, actual["成员原接口与最终正文"])
                item["修复后实际模型正文语句"] = actual.get("修复后实际模型正文语句", [])
                item["实际材料正文可还原成员"] = actual.get("实际材料正文可还原成员", [])
                item["material_status"] = actual["status"]
                target.writestr("{:03d}/实际请求材料索引.json".format(i), json.dumps(actual, ensure_ascii=False))
                if actual["status"] != "闭包与执行表示一致":
                    item.update(status="实际请求材料待核", native_status="待证")
            grade_item(item, depths)
            for fact in item["facts"]:
                fact_counts[fact["kind"]] += 1
                fact_outcomes[(fact["kind"], fact["status"])] += 1
            statement_counts.update(s["status"] for s in item["statements"])
            folder = "{:03d}/".format(i)
            target.writestr(folder + "逐项核验.json", json.dumps(item, ensure_ascii=False))
            if rr:
                target.writestr(folder + "实际请求及正文.json", json.dumps(rr, ensure_ascii=False))
                target.writestr(folder + "最终用户正文.md", rr["answer"])
            finished = []
            prior_candidates = []
            reached = False
            for directory in args.responses:
                for path in sorted(directory.glob("{:03d}*.json".format(i))):
                    raw_receipt = path.read_bytes()
                    past = json.loads(raw_receipt)
                    if past["index"] != i or past["source"] != m["sha256"]:
                        raise ValueError("historical receipt identity differs")
                    name = folder + "历次回执/" + directory.name + "/" + path.name
                    target.writestr(name, raw_receipt)
                    reached = reached or observed_provider(past)
                    if observed_completion(past):
                        finished.append((path.stat().st_mtime_ns, name, past["answer"]))
                        if (args.runtime_root and not item["逐项通过"] and past != rr
                                and (g["scalar_case_contract"] or item["diagrams"] == 1)):
                            prior_candidates.append((path.stat().st_mtime_ns, name, directory, past))
            reached_provider += reached
            if finished:
                completed_once += 1
                if not rr or rr["status"] != "completed":
                    _, location, answer = max(finished)
                    target.writestr(folder + "先前完成的正文.md", "历史回执 " + location + "\n\n" + answer)
            for _, name, directory, past in sorted(prior_candidates, key=lambda entry: entry[0], reverse=True):
                previous = audit_case(i, m, original, evidence, past, g, checked_closure(past, depths, catalog), catalog,
                                      bool(spec and spec.get("localized_ao")))
                if previous["native_status"] not in NATIVE_OUTPUT_PROOFS:
                    continue
                evidence_folder = folder + "历史原图核验/" + digest(name.encode("utf8"))[:16] + "/"
                material = archive_runtime_materials(args.runtime_root, directory, past, by_digest, target, cache, evidence_folder)
                mark_default_facts(previous, material.get("原数组缺省正文核验", []))
                mark_indicator_facts(previous, material.get("输出数值转换正文核验", []))
                if "成员原接口与最终正文" in material:
                    mark_member_interfaces(previous, material["成员原接口与最终正文"])
                previous["修复后实际模型正文语句"] = material.get("修复后实际模型正文语句", [])
                previous["实际材料正文可还原成员"] = material.get("实际材料正文可还原成员", [])
                previous["material_status"] = material["status"]
                grade_item(previous, depths)
                if previous["逐项通过"]:
                    historical[str(i)] = dict(receipt=name, folder=evidence_folder)
                    target.writestr(evidence_folder + "实际请求材料索引.json", json.dumps(material, ensure_ascii=False))
                    target.writestr(evidence_folder + "最终用户正文.md", past["answer"])
                    break

            totals.append({k: v for k, v in item.items() if k not in ("facts", "statements", "正文语句", "panel_bindings")})
        summary = dict(
            cohort=len(manifest), completed_once=completed_once, reached_provider=reached_provider,
            original_bundle_sha256=digest(args.originals.read_bytes()),
            evidence_bundle_sha256=digest(args.evidence.read_bytes()),
            diagrams=sum(i["diagrams"] for i in totals),
            run=dict(Counter(i.get("run", "missing") for i in totals)),
            body=dict(Counter(i["status"] for i in totals)),
            native=dict(Counter(i["native_status"] for i in totals)),
            native_whole=sum(i["native_status"] in NATIVE_OUTPUT_PROOFS for i in totals),
            fully_verified=sum(i["逐项通过"] for i in totals),
            confirmed_call_trees=sum("checked_closure" in i for i in totals),
            inventory=dict(fact_counts), statement_status=dict(statement_counts),
            fact_status=[dict(kind=kind, status=status, count=count) for (kind, status), count in sorted(fact_outcomes.items())],
        )
        if spec is not None:
            summary["frozen_candidate"] = dict(requests=len(phases), reached_provider=frozen_provider, delivered=frozen_completed)
        summary["passed"] = summary["cohort"] > 0 and summary["fully_verified"] == summary["cohort"]
        summary["ever_fully_verified"] = summary["fully_verified"] + len(historical)
        target.writestr("逐帧核对.md", diagram_report(totals))
        target.writestr("另有历史通过的编号.json", json.dumps(historical, ensure_ascii=False, indent=2))
        report = ["# 同批 VI 最终正文验收", "",
                  "普通提问为“帮我分析一下这个 VI 的逻辑。”。严格门槛要求每件最终答复都满足其原图的完整判据。",
                  "", "| 编号 | VI | 工作台 | 最终正文 | 独立原图判定 | 逐项验收 |", "|---:|---|---|---|---|---|"]
        for item in totals:
            folder = "{:03d}".format(item["index"])
            report.append("| {} | [{}]({}/逐项核验.json) | {} | {} | {} | {} |".format(
                folder, item["vi"].replace("|", r"\|"), folder, item.get("run", "缺回执"), item["status"],
                item["native_status"], "通过" if item["逐项通过"] else "未通过"))
        target.writestr("逐件核对.md", "\n".join(report) + "\n")
        target.writestr("逐件判定.json", json.dumps(totals, ensure_ascii=False, indent=2))
        target.writestr("验收摘要.json", json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def replay_material(saved, prefix, rr, result, index, checked):
    material = json.loads(saved.read(prefix + "实际请求材料索引.json"))
    for item in material.get("files", []):
        key = item["ir_sha256"]
        if key not in checked:
            raw = saved.read("本轮IR/" + key + ".json")
            if digest(raw) != key:
                raise ValueError("runtime IR digest mismatch")
            ir = json.loads(raw)["ir"]
            sha = ir["body"][0]["attrs"]["source_sha256"]
            label, text = analysis_logic(ir["vi_path"], raw.decode("utf8"))
            if sha not in label or sha not in index:
                raise ValueError("unbound archived runtime program")
            statements = [ast.dump(n) for n in body(ast.parse(text)).body]
            checked[key] = sha, runtime_program_status(ir, statements, index[sha]), ir["body"][0]["attrs"]["saved_graph"].get("disable_frames", [])
        if checked[key] != (item["source"], item["status"], item["saved_frames"]):
            raise ValueError("archived program claim differs")
    if "tree_sha256" in material and digest(saved.read(prefix + "实际请求调用树.json")) != material["tree_sha256"]:
        raise ValueError("actual call tree digest differs")
    complete = (sorted(f["source"] for f in material.get("files", [])) == sorted(rr["closure"])
                and all(f["status"] == "与冻结原件的执行表示一致" for f in material.get("files", [])))
    if complete != (material["status"] == "闭包与执行表示一致"):
        raise ValueError("archived closure coverage differs")
    files = material.get("files", [])
    if "实际材料正文可还原成员" in material:
        visible = checked_runtime_frame_body(saved, files, rr, require_frames=False)
        if visible != material["实际材料正文可还原成员"]:
            raise ValueError("visible model statements differ from the bound request material")
        result["实际材料正文可还原成员"] = visible
        recomputed = visible if any(f.get("saved_frames") for f in files) else []
    else:
        recomputed = checked_runtime_frame_body(saved, files, rr)
    if recomputed != material.get("修复后实际模型正文语句", []):
        raise ValueError("corrected runtime answer proof differs")
    casts = checked_indicator_casts(saved, material.get("files", []), rr, index)
    if casts != material.get("输出数值转换正文核验", []):
        raise ValueError("visible numeric output cast proof differs")
    defaults = checked_array_defaults(saved, material.get("files", []), rr, index)
    if defaults != material.get("原数组缺省正文核验", []):
        raise ValueError("visible saved array default proof differs")
    mark_default_facts(result, defaults)
    mark_indicator_facts(result, casts)
    if "成员原接口与最终正文" in material:
        if "实际材料正文可还原成员" not in material:
            raise ValueError("missing model-backed member identity")
        interfaces = checked_member_interfaces(rr, visible, index)
        if interfaces != material["成员原接口与最终正文"]:
            raise ValueError("original interface differs from the archived final text")
        mark_member_interfaces(result, interfaces)
    result["修复后实际模型正文语句"] = recomputed
    result["material_status"] = material["status"]
    if not complete:
        result.update(status="实际请求材料待核", native_status="待证")


def replay_corrected_receipts(path, saved, manifest, registry, catalog, index):
    """Recheck retained corrected-run replies using original source identities and the actual IR from that run."""
    with zipfile.ZipFile(path) as supplement:
        if len(supplement.namelist()) != len(set(supplement.namelist())) or supplement.testzip() is not None:
            raise ValueError("damaged or ambiguous corrected-run archive")
        base = "真实模型复测/"
        results = json.loads(supplement.read(base + "逐件结果.json"))
        metadata = json.loads(supplement.read(base + "当前材料摘要.json"))
        if metadata["主证据包SHA256"] != digest(Path(saved.filename).read_bytes()):
            raise ValueError("corrected-run archive refers to a different primary archive")
        retained_count = 0
        for number, rows in results.items():
            i = int(number)
            if i < 1 or i > len(manifest):
                raise ValueError("corrected-run receipt outside the cohort")
            prefix = "{:03d}/".format(i)
            original = manifest[i - 1]
            selected = [row for row in rows if row.get("保留完整材料")]
            if len(selected) != int(any(row.get("可从用户正文还原的成员") or row.get("原图输出转换的模型正文") for row in rows)):
                raise ValueError("missing or ambiguous corrected-run material")
            for row in rows:
                raw = saved.read(prefix + "历次回执/" + row["轮次"] + "/" + row["回执"])
                record = json.loads(raw)
                if (digest(raw) != row["回执摘要"] or record["source"] != original["sha256"] or record["index"] != i
                        or record["status"] != row["状态"] or record.get("unavailable", []) != row["未提供依赖"]):
                    raise ValueError("corrected-run history differs from the actual request")
                if not row.get("保留完整材料"):
                    continue
                folder = base + prefix
                if (supplement.read(folder + "普通问题与模型回执.json") != raw
                        or supplement.read(folder + "最终用户正文.md").decode("utf8") != record["answer"]):
                    raise ValueError("corrected-run delivered text differs")
                verify_receipt_sources(record, closure_members(original["vi"], registry), catalog, index)
                files = json.loads(supplement.read(folder + "材料索引.json"))
                if sorted(f["source"] for f in files) != sorted(record["closure"]):
                    raise ValueError("corrected-run material closure differs")
                with zipfile.ZipFile(io.BytesIO(), "w") as material:
                    for f in files:
                        key = "本轮IR/" + f["ir_sha256"] + ".json"
                        data = saved.read(key) if f["归档路径"] == key else supplement.read(base + key)
                        doc = json.loads(data)["ir"]
                        g = doc["body"][0]["attrs"]["saved_graph"]
                        if (digest(data) != f["ir_sha256"] or g["sha256"] != f["source"]
                                or f["saved_frames"] != g.get("disable_frames", [])):
                            raise ValueError("corrected-run IR identity differs")
                        native = index[f["source"]]
                        if not native.get("instance_of"):
                            verdict = compare_frame_inventory(g, native["native_frames"])
                            if verdict["遗漏启用调用"] or verdict["多计禁用调用"] or not verdict["启用帧记录一致"]:
                                raise ValueError("corrected-run IR selects different native frames")
                        material.writestr(key, data)
                    decoded = checked_runtime_frame_body(material, files, record, require_frames=row["轮次"] not in ("responses-output-wires", "responses-frozen", "responses-frozen-defaults", "responses-frozen-types", "responses-frozen-wiring", "responses-wiring-labels", "responses-wiring-paths", "responses-layout", "responses-fields", "responses-settled"))
                    casts = checked_indicator_casts(material, files, record, index)
                    if decoded != row.get("可从用户正文还原的成员", []) or casts != row.get("原图输出转换的模型正文", []):
                        raise ValueError("corrected-run body proof differs")
                retained_count += 1
        return retained_count


def replay(args):
    """Re-evaluate the delivered text and the archived live parser inputs without the original work directories."""
    with zipfile.ZipFile(args.originals) as original, zipfile.ZipFile(args.evidence) as evidence, zipfile.ZipFile(
            args.replay) as saved:
        if len(saved.namelist()) != len(set(saved.namelist())) or saved.testzip() is not None:
            raise ValueError("damaged or ambiguous receipt archive")
        summary = json.loads(saved.read("验收摘要.json"))
        if (summary["original_bundle_sha256"] != digest(args.originals.read_bytes())
                or summary["evidence_bundle_sha256"] != digest(args.evidence.read_bytes())):
            raise ValueError("reference packages changed")
        spec = json.loads(saved.read("冻结候选版本.json")) if "冻结候选版本.json" in saved.namelist() else None
        readback = json.loads(saved.read("LabVIEW原生初值回读.json")) if "LabVIEW原生初值回读.json" in saved.namelist() else []
        manifest, gold, registry, catalog = original_catalog(original, evidence, bool(spec and spec.get("wiring_rules")), readback,
                                                         bool(spec and spec.get("check_layout")), bool(spec and spec.get("check_field_names")),
                                                         bool(spec and spec.get("detailed_cases")), bool(spec and spec.get("empty_shift_layout")))
        index = archived_source_index(original, manifest, catalog)
        bind_additional_sources(index, catalog, spec, saved)
        phases = frozen_phases(spec, manifest) if spec is not None else {}
        frozen_provider = frozen_completed = 0
        checked = {}
        statuses, runs, bodies, facts, outcomes, statements = (Counter() for _ in range(6))
        compact = json.loads(saved.read("逐件判定.json"))
        if len(compact) != len(manifest):
            raise ValueError("saved per-VI index has a different cohort")
        diagram_count = confirmed_trees = 0
        fully_verified = 0
        historical = json.loads(saved.read("另有历史通过的编号.json"))
        earlier_verified = 0
        reached_provider = completed_once = 0
        for i, (m, g) in enumerate(zip(manifest, gold), 1):
            prefix = "{:03d}/".format(i)
            record_name = prefix + "实际请求及正文.json"
            rr = json.loads(saved.read(record_name)) if record_name in saved.namelist() else None
            history = [json.loads(saved.read(name)) for name in saved.namelist() if name.startswith(prefix + "历次回执/")]
            if (any(r["index"] != i or r["source"] != m["sha256"] for r in history)
                    or rr is not None and rr not in history):
                raise ValueError("archived receipt identity differs")
            if spec is not None:
                check_frozen_receipt(rr, i, spec, phases[i])
                if json.loads(saved.read(prefix + "历次回执/" + phases[i] + "/{:03d}.json".format(i))) != rr:
                    raise ValueError("primary response differs from the frozen run")
                frozen_provider += observed_provider(rr)
                frozen_completed += observed_completion(rr)
            reached_provider += any(observed_provider(r) for r in history)
            completed_once += any(observed_completion(r) for r in history)
            depths = closure_members(m["vi"], registry)
            if rr:
                if saved.read(prefix + "最终用户正文.md").decode("utf8") != rr["answer"]:
                    raise ValueError("visible reply changed")
                verify_receipt_sources(rr, depths, catalog, index)
            result = audit_case(i, m, original, evidence, rr, g, checked_closure(rr, depths, catalog), catalog,
                                bool(spec and spec.get("localized_ao")))
            retained = json.loads(saved.read(prefix + "逐项核验.json"))
            if "material_status" in retained:
                replay_material(saved, prefix, rr, result, index, checked)
            grade_item(result, depths)
            fully_verified += result["逐项通过"]
            if str(i) in historical:
                entry = historical[str(i)]
                if result["逐项通过"] or not entry["receipt"].startswith(prefix + "历次回执/"):
                    raise ValueError("historical proof does not identify a separate prior run")
                folder = prefix + "历史原图核验/" + digest(entry["receipt"].encode("utf8"))[:16] + "/"
                old = json.loads(saved.read(entry["receipt"]))
                if (entry["folder"] != folder or not observed_completion(old)
                        or sorted(old["closure"]) != sorted(registry[v]["sha256"] for v in depths)
                        or saved.read(folder + "最终用户正文.md").decode("utf8") != old["answer"]):
                    raise ValueError("historical proof source or reply differs")
                prior = audit_case(i, m, original, evidence, old, g, checked_closure(old, depths, catalog), catalog,
                                   bool(spec and spec.get("localized_ao")))
                replay_material(saved, folder, old, prior, index, checked)
                grade_item(prior, depths)
                if not prior["逐项通过"]:
                    raise ValueError("historical semantic proof no longer passes")
                earlier_verified += 1
            if json.loads(json.dumps(result, ensure_ascii=False)) != retained:
                raise ValueError("case {:03d} does not replay identically".format(i))
            statuses[result["native_status"]] += 1
            expected_row = {k: v for k, v in retained.items() if k not in ("facts", "statements", "正文语句", "panel_bindings")}
            if compact[i - 1] != expected_row:
                raise ValueError("per-VI summary differs from its checked facts")
            runs[result.get("run", "missing")] += 1
            bodies[result["status"]] += 1
            diagram_count += result["diagrams"]
            confirmed_trees += "checked_closure" in result
            statements.update(row["status"] for row in result["statements"])
            for fact in result["facts"]:
                facts[fact["kind"]] += 1
                outcomes[fact["kind"], fact["status"]] += 1
        if saved.read("逐帧核对.md").decode("utf8") != diagram_report(compact):
            raise ValueError("per-diagram report differs from verified original frames")
        verified = sum(statuses[key] for key in NATIVE_OUTPUT_PROOFS)
        expected_outcomes = [dict(kind=kind, status=status, count=count) for (kind, status), count in sorted(outcomes.items())]
        if (dict(runs) != summary["run"] or dict(bodies) != summary["body"] or dict(facts) != summary["inventory"]
                or expected_outcomes != summary["fact_status"] or dict(statements) != summary["statement_status"]
                or diagram_count != summary["diagrams"] or confirmed_trees != summary["confirmed_call_trees"]):
            raise ValueError("aggregate evidence counts differ from the replayed cases")
        if spec is not None and summary.get("frozen_candidate") != dict(requests=len(phases), reached_provider=frozen_provider,
                                                                             delivered=frozen_completed):
            raise ValueError("frozen candidate counters differ")
        if (dict(statuses) != summary["native"] or len(manifest) != summary["cohort"]
                or summary["native_whole"] != verified or summary["fully_verified"] != fully_verified
                or reached_provider != summary["reached_provider"] or completed_once != summary["completed_once"]
                or earlier_verified != len(historical) or summary["ever_fully_verified"] != fully_verified + earlier_verified
                or summary["passed"] != (fully_verified == len(manifest))):
            raise ValueError("native coverage totals differ")
        if getattr(args, "supplement", None):
            print("corrected_replies", replay_corrected_receipts(args.supplement, saved, manifest, registry, catalog, index))
        return summary


def main():
    if not __debug__:
        raise RuntimeError("Audit requires Python assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--originals", required=True, type=Path)
    parser.add_argument("--native-defaults", type=Path, help="Optional independent LabVIEW initial values for missing data-space tables")
    parser.add_argument("--evidence", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--responses", nargs="+", type=Path, help="live receipt directories; latest finalized file wins, later arguments break timestamp ties")
    mode.add_argument("--replay", type=Path, help="recompute the receipt archive using only the two reference bundles")
    parser.add_argument("--additional-vi", type=Path, action="append", help="bind a separately authorized source VI to its named original call in the frozen specification")
    parser.add_argument("--frozen-candidate", type=Path, help="require same-version primary receipts for the entire ordered input cohort")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--supplement", type=Path, help="also replay the retained corrected-run replies with --replay")
    parser.add_argument("--runtime-root", type=Path, help="include and corroborate the exact live Workbench IR files")
    parser.add_argument("--report-only", action="store_true", help="write findings without enforcing full native equivalence")
    args = parser.parse_args()
    if args.replay:
        if args.output or args.runtime_root or args.frozen_candidate or args.additional_vi:
            parser.error("--replay uses the archived runtime material and has no output file")
        summary = replay(args)
        print("replayed", summary["cohort"], "fully_verified", summary["fully_verified"], "passed", summary["passed"])
        return 0 if args.report_only or summary["passed"] else 1
    if args.supplement:
        parser.error("--supplement requires --replay")
    if args.output is None:
        parser.error("--output is required with --responses")
    args.output.parent.mkdir(exist_ok=True, parents=True)
    with NamedTemporaryFile(dir=args.output.parent, prefix=args.output.name + ".", suffix=".tmp", delete=False) as file:
        temporary = Path(file.name)
    try:
        summary = pack(args, temporary)
        with zipfile.ZipFile(temporary) as packed:
            if packed.testzip() is not None:
                raise ValueError("archive verification failed")
        temporary.replace(args.output)
    finally:
        if temporary.is_file():
            temporary.unlink()
    for key in ("run", "body", "native", "native_whole", "fully_verified", "completed_once", "reached_provider", "cohort", "passed"):
        print(key, summary[key])
    return 0 if args.report_only or summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
