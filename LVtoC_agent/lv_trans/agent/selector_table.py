"""Exact comparison of model answers for fully described scalar Case/Select tables."""

from __future__ import annotations

import ast
from dataclasses import dataclass
import json
import re
from typing import Dict, List

from .report_pages import INTERFACE_ROW, interface_rows


def _integer(node):
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant):
        if type(node.operand.value) is int:
            return -node.operand.value
    return None


def _name(node):
    return node.id if isinstance(node, ast.Name) else None


def _assignment(stmt):
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        return _name(stmt.targets[0])
    return None


def _vectors(statements, flag, outputs):
    columns = {}
    for stmt in statements:
        name = _assignment(stmt)
        if name not in outputs or name in columns:
            return None
        expr = stmt.value
        if flag and isinstance(expr, ast.IfExp) and _name(expr.test) == flag:
            values = [_integer(expr.orelse), _integer(expr.body)]
        else:
            values = [_integer(expr)] * (2 if flag else 1)
        if any(v is None or not -32768 <= v <= 32767 for v in values):
            return None
        columns[name] = values
    if set(columns) == set(outputs):
        return [[columns[name][index] for name in outputs] for index in range(2 if flag else 1)]
    return None


@dataclass
class SelectorTable:
    selector: str
    flag: str
    outputs: List[str]
    rows: Dict[str, List[List[int]]]
    declarations: List[str]
    input_ports: List[list]
    output_ports: List[list]
    default_labels: tuple = ()

    def checked_rows(self, content):
        # JSON accepts repeated object keys by default. A conflicting first row
        # must not disappear before comparison.
        def unique(pairs):
            obj = {}
            for key, value in pairs:
                if key in obj:
                    raise ValueError("duplicate selector")
                obj[key] = value
            return obj

        text = content.strip()
        fence = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, re.S | re.I)
        try:
            answer = json.loads(fence.group(1) if fence else text, object_pairs_hook=unique)
        except (ValueError, RecursionError):
            return None
        if not isinstance(answer, dict) or set(answer) != {"inputs", "outputs", "cases"}:
            return None
        for key, ports in (("inputs", self.input_ports), ("outputs", self.output_ports)):
            declared = answer[key]
            if not isinstance(declared, list) or len(declared) != len(ports):
                return None
            for port, expected in zip(declared, ports):
                if (not isinstance(port, list) or len(port) != len(expected)
                        or any(type(a) is not type(b) or a != b for a, b in zip(port, expected))):
                    return None
        rows = answer["cases"]
        if not isinstance(rows, dict) or rows.keys() != self.rows.keys():
            return None
        for key, expected in self.rows.items():
            pair = rows[key]
            if not isinstance(pair, list) or len(pair) != len(expected):
                return None
            for vector, reference in zip(pair, expected):
                if not isinstance(vector, list) or any(type(v) is not int for v in vector) or vector != reference:
                    return None
        return rows

    def render(self, rows):
        inputs = [self.selector] + ([self.flag] if self.flag else [])
        description = ("按 `{}` 选择分支，再按 `{}` 选取各输出的整数值。".format(*inputs) if self.flag
                       else "按 `{}` 选择分支，各分支返回下表中的整数。".format(self.selector))
        lines = [description, "", "| " + " | ".join(inputs + self.outputs) + " |",
                 "|" + "---|" * (len(inputs) + len(self.outputs))]
        for key in self.rows:
            for index, vector in enumerate(rows[key]):
                cells = [key if key != "default" else "其余所有值"]
                if self.flag:
                    cells.append(("False", "True")[index])
                cells.extend(map(str, vector))
                lines.append("| " + " | ".join(cells) + " |")
        if self.default_labels:
            lines.extend(["", "原图中 " + "、".join(map(str, self.default_labels)) + " 与其余值进入同一个默认帧。"])
        lines.extend(["", "连接板声明", ""] + ["- " + row[len(INTERFACE_ROW):] for row in self.declarations])
        lines.extend(["", "已核对模型给出的端子、槽位、类型、已声明输入缺省值，以及每个分支的全部输出。"])
        return "\n".join(lines)


def selector_table(source):
    """Recognize only an entire function consisting of a finite constant lookup."""
    if any(line.startswith("# 原图未用接线 ") for line in source.splitlines()):
        return None
    declarations = [r for r in interface_rows(source) if r.startswith(INTERFACE_ROW)]
    pins = []
    input_ports, output_ports = [], []
    for row in declarations:
        match = re.fullmatch(re.escape(INTERFACE_ROW) + r'(输入|输出) 连接板槽 (\d+) "(\w+)"(?:（[^\n]*）)? = '
                             r'(NumInt32|NumUInt16|NumInt16|Boolean)(?:，入口缺省 (-?\d+|true|false))?', row)
        if not match:
            return None
        direction, slot, name, kind, default = match.groups()
        pins.append((direction, name, kind))
        port = [name, int(slot), kind]
        if default is not None:
            port.append(json.loads(default))
        wiring = re.search(r"（接线 (必接|推荐|可选)） = ", row)
        if wiring:
            port.append({"接线": wiring[1]})
        (input_ports if direction == "输入" else output_ports).append(port)
    inputs = {name: kind for direction, name, kind in pins if direction == "输入"}
    outputs = [name for direction, name, kind in pins if direction == "输出" and kind == "NumInt16"]
    selectors = [name for name, kind in inputs.items() if kind in ("NumInt32", "NumUInt16")]
    flags = [name for name, kind in inputs.items() if kind == "Boolean"]
    if (len(selectors) != 1 or len(flags) > 1 or len(inputs) != 1 + len(flags)
            or not outputs or len(pins) != len(outputs) + len(inputs)
            or len(set(outputs)) != len(outputs) or set(inputs).intersection(outputs)):
        return None
    selector = selectors[0]
    flag = flags[0] if flags else ""
    low, high = (-2**31, 2**31) if inputs[selector] == "NumInt32" else (0, 2**16)
    try:
        functions = [n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name.startswith("_lv_body_")]
    except (SyntaxError, ValueError, RecursionError):
        return None
    if len(functions) != 1:
        return None
    function = functions[0]
    args = function.args
    if (function.decorator_list or args.posonlyargs or args.vararg or args.kwarg or args.kwonlyargs or args.defaults
            or [a.arg for a in args.args] != list(inputs)):
        return None
    body = function.body
    if len(body) < 2 or not isinstance(body[-1], ast.Return):
        return None
    returned = body[-1].value
    if [_name(n) for n in (returned.elts if isinstance(returned, ast.Tuple) else [returned])] != outputs:
        return None
    tag = selector
    for stmt in body[:-2]:
        name = _assignment(stmt)
        if name in outputs and _integer(stmt.value) is not None:
            continue
        if name and name not in inputs and name not in outputs and _name(stmt.value) == selector:
            tag = name
        else:
            return None
    branch = body[-2]
    rows = {}
    while isinstance(branch, ast.If):
        test = branch.test
        if (isinstance(test, ast.Compare) and _name(test.left) == tag and len(test.ops) == 1
                and isinstance(test.ops[0], ast.Eq) and _integer(test.comparators[0]) is not None):
            value = _integer(test.comparators[0])
            if not low <= value < high:
                return None
            key = str(value)
        elif isinstance(test, ast.Constant) and test.value is True and not branch.orelse:
            key = "default"
        else:
            return None
        rows_for_key = _vectors(branch.body, flag, outputs)
        if key in rows or rows_for_key is None:
            return None
        rows[key] = rows_for_key
        if key == "default":
            break
        if len(branch.orelse) == 1 and isinstance(branch.orelse[0], ast.If):
            branch = branch.orelse[0]
            continue
        fallback = _vectors(branch.orelse, flag, outputs)
        if fallback is None:
            return None
        rows["default"] = fallback
        break
    if "default" in rows and len(rows) > 1:
        default_labels = ()
        marker = re.findall(r"^# 原图整数 Case 标签 (.+)$", source, re.M)
        if marker:
            try:
                if len(marker) != 1:
                    return None
                native = json.loads(marker[0])
                labels = native["labels"]
                if (native["selector"] != selector or not isinstance(labels, list)
                        or not all(isinstance(row, list) and len(row) == 2 and type(row[0]) is int
                                   and low <= row[0] < high and isinstance(row[1], str) for row in labels)
                        or len({v for v, _ in labels}) != len(labels)):
                    return None
                explicit = {str(v) for v, frame in labels if frame != native["default_diagram"]}
                if explicit != set(rows) - {"default"}:
                    return None
                default_labels = tuple(v for v, frame in labels if frame == native["default_diagram"])
                fallback = rows["default"]
                rows = {str(v): rows.get(str(v), fallback) for v, _ in labels}
                rows["default"] = fallback
            except (KeyError, ValueError, TypeError, RecursionError):
                return None
        return SelectorTable(selector, flag, outputs, rows, declarations, input_ports, output_ports, default_labels)
    return None
