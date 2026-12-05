"""Verify model-written statements against a complete, scoped saved-graph function."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import io
import json
import re
from pathlib import Path
import tokenize

from .report_pages import FIELD_ROW, INTERFACE_ROW, UNUSED_CONNECTION, interface_rows


_PORT = re.compile(r'# 接口声明 (输入|输出) (?:连接板槽 (\d+)|仅面板) "(\w+)"'
                   r'(?:（(?:标签|公开名) "[^\n]*?"）)*(?:（接线 (?P<wiring>必接|推荐|可选)）)? = (?P<kind>.+?)(?:，入口缺省 (.+))?')
_OPERATIONS = {"set": "赋值", "if": "条件为真", "else": "条件为假", "for": "按顺序遍历",
               "while": "循环条件", "append": "在数组末尾追加", "extend": "在数组末尾连接",
               "effect": "求值", "break": "退出当前循环", "pass": "本侧无操作", "write": "写入输出"}
INSTRUCTION = (
    "按 _lv_body_ 正文逐项还原，返回 JSON 对象，包含 ports 和 steps。不要另加解释。"
    "ports 按接口声明行顺序，每项为 [方向(input 或 output，亦可写输入或输出),槽位整数(仅面板用 null),端子名,原类型字符串]；"
    "FixedPoint 描述按原紧凑 JSON 的字符串写。只有入口缺省时追加原 JSON 缺省值（包括 null）。steps 按执行语句的原行序，每项为 "
    "[缩进深度整数,操作字符串,目标字符串,表达式字符串]。函数体深度为 0。"
    "赋值用 set，目标为原局部变量名，表达式保持原操作数、常量、函数名及顺序，不内联或简化。"
    "if、while 的目标为空字符串；显式 else 记 [与 if 相同的深度,\"else\",\"\",\"\"]，"
    "elif 展开为 else 内的一层 if。for 的目标是迭代变量或解包表达式，表达式是迭代对象。"
    "数组 append/extend 分别用 append/extend，目标为数组名，表达式为添加的值。"
    "独立表达式语句用 effect，目标为空，保留整个表达式。break/pass 两个文本字段留空。return 展开为每个输出一行 write，目标为声明端子名，表达式为该返回项原表达式。"
    "引用输入或先前变量时沿用原代码标识符。表达式为 Python 表达式本身，注意 JSON 对引号与反斜杠的转义。\n"
)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate property")
        result[key] = value
    return result


def read_group_reply(content):
    """Read a multi-VI turn without losing repeated keys or accepting trailing prose."""
    if not isinstance(content, str) or len(content) > 24000:
        return None
    text = content.strip()
    fence = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, re.S | re.I)
    try:
        answer = json.loads(fence[1] if fence else text, object_pairs_hook=_unique)
        if (not isinstance(answer, dict) or set(answer) != {"parts"} or not isinstance(answer["parts"], list)
                or not 1 <= len(answer["parts"]) <= 3):
            return None
        parts = []
        for pair in answer["parts"]:
            if (not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str)
                    or not re.fullmatch(r"[0-9a-f]{64}:\d+", pair[0]) or not isinstance(pair[1], dict)):
                return None
            parts.append((pair[0], json.dumps(pair[1], ensure_ascii=False, allow_nan=False)))
        return parts if len({key for key, _ in parts}) == len(parts) else None
    except (ValueError, TypeError, RecursionError):
        return None


def _expression_key(text):
    if not text:
        return ""
    if not isinstance(text, str) or len(text) > 20000 or len(text.splitlines()) != 1:
        raise ValueError("invalid expression")
    # Never run the answer. Comments, e.g. a contradictory appended claim, are not expressions.
    if any(t.type == tokenize.COMMENT for t in tokenize.generate_tokens(io.StringIO(text).readline)):
        raise ValueError("comment in expression")
    return ast.dump(ast.parse(text.strip(), mode="eval").body, include_attributes=False)


def _code_span(text):
    ticks = "`" * (1 + max([0] + [len(s) for s in re.findall(r"`+", text)]))
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return ticks + pad + text + pad + ticks


def _json_equal(left, right):
    return json.dumps(left, ensure_ascii=True, allow_nan=False, sort_keys=True) == json.dumps(right, ensure_ascii=True, allow_nan=False, sort_keys=True)


@dataclass
class StatementContract:
    ports: list
    steps: list
    fields: list
    source_lines: list = field(default_factory=list)
    panel_labels: list = field(default_factory=list)
    original_labels: list = field(default_factory=list)
    unused_connections: list = field(default_factory=list)
    case_frames: dict = field(default_factory=dict)
    require_case_frames: bool = False

    def field_references(self):
        """Name long declared types within this VI; paths and type identities are both required."""
        types = {}
        entries = {}
        for i, row in enumerate(self.fields):
            if len(row) <= 300:
                continue
            match = re.fullmatch(r'(.*?\.字段\[\d+\] "(?:[^"\\]|\\.)*") = (.+)', row)
            if match:
                typ = match[2]
                key = types.setdefault(typ, "T{}".format(len(types) + 1))
                entries[i] = [match[1], key]
        return entries

    def unused_literal_parts(self):
        """Show printable portions of long saved bytes while retaining every binary byte."""
        result = {}
        for index, note in enumerate(self.unused_connections):
            match = re.fullmatch(r"(图 \d+ 中的常量端子 \d+ 未接线，类型 TypeID\(\d+\))，保存字节 ([0-9a-f]{128,})。", note)
            if not match or len(match[2]) % 2:
                continue
            data = bytes.fromhex(match[2])
            parts = []
            for block in re.finditer(rb"[ -~]{4,}|(?:(?![ -~]{4,}).)+", data, re.S):
                raw = block.group()
                parts.append(raw.decode("ascii") if re.fullmatch(rb"[ -~]{4,}", raw) else {"hex": raw.hex()})
            result[index] = [match[1], parts]
        return result

    def _read_unused_literals(self, doc):
        actual = doc.get("unused_connections")
        if not isinstance(actual, list) or len(actual) != len(self.unused_connections):
            return False
        references = self.unused_literal_parts()
        for i, (row, note) in enumerate(zip(actual, self.unused_connections)):
            if row == note:
                continue
            if i not in references or not _json_equal(row, references[i]):
                return False
            data = b"".join(part.encode("ascii") if isinstance(part, str) else bytes.fromhex(part["hex"])
                            for part in row[1])
            actual[i] = row[0] + "，保存字节 " + data.hex() + "。"
            if actual[i] != note:
                return False
        return True

    def _valid_type_dictionary(self, supplied, refs):
        expected = {key: self.fields[i][len(path) + 3:] for i, (path, key) in refs.items()}
        return bool(expected) and isinstance(supplied, dict) and _json_equal(supplied, expected)

    def _checked_labels(self, supplied):
        if not isinstance(supplied, list) or any(not isinstance(pair, list) or len(pair) != 2
                or not all(isinstance(v, str) for v in pair) for pair in supplied):
            return False
        original = self.original_labels or self.panel_labels
        return (len({pair[0] for pair in supplied}) == len(supplied) and all(pair in supplied for pair in self.panel_labels)
                and supplied == [pair for pair in original if pair in supplied])

    def _read_type_dictionary(self, doc):
        numbered = {key: value for key, value in doc.items() if re.fullmatch(r"T[1-9][0-9]*", key)}
        if not numbered and "types" not in doc:
            return True
        supplied = numbered or doc.get("types")
        if (numbered and "types" in doc) or not self._valid_type_dictionary(supplied, self.field_references()):
            return False
        for key in numbered or ("types",):
            del doc[key]
        return True

    @property
    def instruction(self):
        base = INSTRUCTION
        if self.case_frames:
            base += ("在 case_frames 对象中写出“原图整数 Case 标签”的 selector、structure、default_diagram、labels；"
                     "逐一保留整数标签及其帧 UID，包括与默认帧共用的标签。\n")
        if self.unused_connections:
            base += ("补充 unused_connections 数组，按原顺序写出每条“原图未用接线”之后的原文，保留端点、"
                     "接线号、常量字节。这些条目说明原框图的接线状态。\n")
            parts = self.unused_literal_parts()
            if parts:
                base += ("以下长常量请用所列二元数组填写对应的 unused_connections 项。第一项是原图及端子说明，"
                         "第二项按顺序写出所有字节，明文字符串逐字保留空格，hex 对象保留其余字节。\n")
                base += "".join("第 {} 项 {}\n".format(i + 1, json.dumps(v, ensure_ascii=False)) for i, v in parts.items())
        if any(isinstance(p[-1], dict) and "接线" in p[-1] for p in self.ports):
            base += '声明标有“接线”的端子，须在其数组末尾追加 {"接线":"必接/推荐/可选中的原值"}，放在已声明的缺省值之后。\n'
        if self.panel_labels:
            base += ("此外必须给出 panel_labels，按声明顺序列出使用 connector_slot 名称的原面板标签，"
                     "每项为 [端子名,原标签]，保留空格和大小写。\n")
        if not self.fields:
            return base
        guide = (base + "此外必须包含 fields 键，数组按原接口字段行顺序。"
                 "每项是删除行首 '# 接口字段 ' 后的完整字符串，保留字段下标、名字和嵌套声明。\n")
        refs = self.field_references()
        if refs:
            guide += ("对于下列长类型，使用二元数组 [完整字段路径字符串,类型编号字符串]。"
                      "路径为原字段行去掉前缀后等号左侧的文本，必须包括方向、所属端子、字段下标和原字段名。"
                      "编号引用本 VI 原声明等号右侧的完整类型。同一类型可复用编号。类型字典 " +
                      "、".join("{} 对应第 {} 项右侧类型".format(ref[1], i + 1) for i, ref in refs.items()) + "。\n")
        if any(row[1] == "for" and row[3].startswith("enumerate(") for row in self.steps):
            guide += ("for 行的目标是 in 左边的完整解包，表达式是 in 右边直至冒号前的整个表达式。"
                      "例如 for (i, v) in enumerate(rows) 的第四项写 enumerate(rows)，包含函数名、括号及实参。\n")
        return guide

    def pages(self, *, target_chars=2500):
        """Partition operations at original statement boundaries, keeping a tuple return together."""
        if len(self.steps) <= 36 and sum(len(row[3]) for row in self.steps) <= 2700:
            return [self]
        groups = []
        start = 0
        size = 0
        for i, (row, (line, _)) in enumerate(zip(self.steps, self.source_lines)):
            cost = len(json.dumps(row, ensure_ascii=False)) + 8
            if i > start and size + cost > target_chars and self.source_lines[i - 1][0] != line:
                groups.append((start, i))
                start, size = i, 0
            size += cost
        groups.append((start, len(self.steps)))
        return [StatementContract(self.ports, self.steps[a:b], self.fields, self.source_lines[a:b], self.panel_labels, self.original_labels, self.unused_connections,
                                  self.case_frames, self.require_case_frames)
                for a, b in groups]

    def page_source(self, source):
        header = source.split("# 直接调用的 VI：", 1)[0]
        lines = []
        for (line, original), row in zip(self.source_lines, self.steps):
            entry = "L{} 作用域深度 {}  {}".format(line, row[0], original)
            if not lines or entry != lines[-1]:
                lines.append(entry)
        return header + "\n本段原语句，按所列顺序；返回元组各项依次对应输出端子。\n" + "\n".join(lines)

    def checked_rows(self, content):
        if not isinstance(content, str) or len(content) > 24000:
            return None
        text = content.strip()
        fence = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, re.S | re.I)
        try:
            doc = json.loads(fence[1] if fence else text, object_pairs_hook=_unique)
            keys = {"ports", "steps"}
            if self.case_frames and (self.require_case_frames or isinstance(doc, dict) and "case_frames" in doc):
                if not isinstance(doc, dict) or not _json_equal(doc.get("case_frames"), self.case_frames):
                    return None
                keys.add("case_frames")
            if self.unused_connections:
                keys.add("unused_connections")
                if not isinstance(doc, dict) or not self._read_unused_literals(doc):
                    return None
            if self.fields:
                keys.add("fields")
            if self.panel_labels or isinstance(doc, dict) and self.original_labels and "panel_labels" in doc:
                keys.add("panel_labels")
            if isinstance(doc, dict) and not self._read_type_dictionary(doc):
                return None
            if not isinstance(doc, dict) or set(doc) != keys or not isinstance(doc["ports"], list):
                return None
            if "panel_labels" in keys and not self._checked_labels(doc["panel_labels"]):
                return None
            for port in doc["ports"]:
                if not isinstance(port, list) or not port or not isinstance(port[0], str):
                    return None
                port[0] = {"input": "输入", "output": "输出"}.get(port[0], port[0])
            if not _json_equal(doc["ports"], self.ports):
                return None
            if self.fields:
                actual = doc["fields"]
                if not isinstance(actual, list) or len(actual) != len(self.fields):
                    return None
                refs = self.field_references()
                expanded = []
                for i, (row, original) in enumerate(zip(actual, self.fields)):
                    if row == original:
                        continue
                    if i not in refs or row != refs[i]:
                        return None
                    expanded.append(i + 1)
                    actual[i] = original
                if expanded:
                    doc["expanded_fields"] = expanded
            rows = doc["steps"]
            if not isinstance(rows, list) or len(rows) != len(self.steps):
                return None
            for answer, expected in zip(rows, self.steps):
                if not isinstance(answer, list) or len(answer) != 4 or not _json_equal(answer[:3], expected[:3]):
                    return None
                if type(answer[3]) is not str or _expression_key(answer[3]) != _expression_key(expected[3]):
                    return None
            return doc
        except (SyntaxError, ValueError, TypeError, OverflowError, RecursionError, tokenize.TokenError):
            return None

    def repair_hint(self, content):
        """Locate the first mismatch so the next model turn can reread that source row."""
        if not isinstance(content, str) or len(content) > 24000:
            return ""
        text = content.strip()
        fence = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, re.S | re.I)
        try:
            doc = json.loads(fence[1] if fence else text, object_pairs_hook=_unique)
            if not isinstance(doc, dict):
                return ""
            refs = self.field_references()
            if not self._read_type_dictionary(doc):
                return "上次附带的 types 字典与本 VI 的长类型声明存在差异。可省略该字典，或逐项保留完整原类型。\n"
            if self.unused_connections and not self._read_unused_literals(doc) and isinstance(doc.get("unused_connections"), list) and any(isinstance(v, list) for v in doc["unused_connections"]):
                return "请逐项保留长常量的端子说明和全部字节片段，包括空格与大小写。\n"
            for key, expected in (("ports", self.ports), ("panel_labels", self.panel_labels),
                                  ("fields", self.fields), ("unused_connections", self.unused_connections), ("steps", self.steps)):
                actual = doc.get(key, [])
                if key == "panel_labels" and self._checked_labels(actual):
                    continue
                if not isinstance(actual, list) or len(actual) != len(expected):
                    return "请重读 {}，应有 {} 项。\n".format(key, len(expected))
                for i, (row, value) in enumerate(zip(actual, expected)):
                    if key == "ports" and isinstance(row, list) and row and isinstance(row[0], str):
                        row[0] = {"input": "输入", "output": "输出"}.get(row[0], row[0])
                    if _json_equal(row, value) or (key == "fields" and i in refs and refs[i] == row):
                        continue
                    if key == "steps" and isinstance(row, list) and len(row) == 4:
                        if _json_equal(row[:3], value[:3]) and _expression_key(row[3]) == _expression_key(value[3]):
                            continue
                    hint = "首个差异在 {} 的第 {} 项。".format(key, i + 1)
                    if key == "steps" and isinstance(row, list) and len(row) == 4 and not _json_equal(row[:3], value[:3]):
                        return hint + "请读取此行原标注的绝对深度、操作和目标 {}。\n".format(
                            json.dumps(value[:3], ensure_ascii=False))
                    original = value[3] if key == "steps" else value
                    written = row[3] if key == "steps" and isinstance(row, list) and len(row) == 4 else row
                    if isinstance(original, str) and isinstance(written, str):
                        offset = next((j for j, pair in enumerate(zip(original, written)) if pair[0] != pair[1]),
                                      min(len(original), len(written)))
                        start = max(0, offset - 32)
                        hint += "请核对原文第 {} 字符附近的片段 {}。".format(offset + 1, repr(original[start:offset + 68]))
                    return hint + "\n"
        except json.JSONDecodeError as error:
            return "上次正文无法按 JSON 读取（第 {} 行、第 {} 列）。请直接输出规定的完整对象。\n".format(
                error.lineno, error.colno)
        except (SyntaxError, ValueError, TypeError, RecursionError, tokenize.TokenError):
            pass
        return ""

    def render(self, answer):
        lines = ["**接口**", ""]
        labels = dict(answer.get("panel_labels", []))
        for direction, slot, name, kind, *default in answer["ports"]:
            origin = "仅面板" if slot is None else "槽 {}".format(slot)
            line = "- {}{} {}，类型 {}".format(direction, origin, _code_span(name), _code_span(kind))
            if name in labels:
                line += "，原面板标签 " + _code_span(labels[name])
            wiring = default.pop() if default and isinstance(default[-1], dict) and set(default[-1]) == {"接线"} else None
            if wiring:
                line += "，接线" + wiring["接线"]
            if default:
                line += "，入口缺省 " + _code_span(json.dumps(default[0], ensure_ascii=False))
            lines.append(line)
        if self.fields:
            lines.extend(["", "有序字段", ""] + ["- " + field for field in answer["fields"]])
            if answer.get("expanded_fields"):
                indices = "、".join(map(str, answer["expanded_fields"]))
                lines.append("第 {} 项的嵌套类型按模型返回的字段路径和类型引用展开。".format(indices))
        if answer.get("case_frames"):
            case = answer["case_frames"]
            lines.extend(["", "整数 Case 帧", "", "- 选择器 {}，结构 {}，默认帧 {}".format(
                _code_span(case["selector"]), case["structure"], case["default_diagram"])])
            lines.extend("- 标签 {} → 帧 {}".format(label, frame) for label, frame in case["labels"])
        if self.unused_connections:
            lines.extend(["", "图上未用的接线和常量", ""])
            lines.extend("- " + note for note in answer["unused_connections"])
        lines.extend(["", "**执行逻辑与写入**", ""])
        for depth, operation, target, expr in answer["steps"]:
            line = "    " * depth + "- " + _OPERATIONS[operation]
            if target:
                line += " " + _code_span(target)
            if expr:
                line += (" ← " if target else " ") + _code_span(expr)
            lines.append(line)
        lines.extend(["", "模型给出的端子、语句顺序、分支作用域和每个返回端子的表达式已与本 VI 的完整保存图逻辑逐项比对。"])
        return "\n".join(lines)


def statement_contract(source, children=(), *, require_case_frames=False):
    """Recognize a complete function with the declared, independently resolved callees."""
    header = interface_rows(source)
    declarations = [row for row in header if row.startswith(INTERFACE_ROW)]
    fields = [row[len(FIELD_ROW):] for row in header if row.startswith(FIELD_ROW)]
    declared = re.search(r"^# 直接调用的 VI：(.+)$", source, re.M)
    try:
        paths = json.loads(declared[1]) if declared else None
        if (not isinstance(paths, list) or any(not isinstance(p, str) for p in paths)
                or {Path(p) for p in paths} != {Path(p) for p in children}):
            return None
    except ValueError:
        return None
    if not declarations:
        return None
    ports = []
    panel_labels = []
    original_labels = []
    for row in declarations:
        match = _PORT.fullmatch(row)
        if not match or "Unknown" in match["kind"] or len(row) > 20000:
            return None
        port = [match[1], int(match[2]) if match[2] else None, match[3], match["kind"]]
        label = re.search(r'（标签 ("(?:[^"\\]|\\.)*")）', row)
        if label:
            pair = [match[3], json.loads(label[1])]
            original_labels.append(pair)
            if re.fullmatch(r"connector_slot_\d+", match[3]):
                panel_labels.append(pair)
        if match[6] is not None:
            try:
                port.append(json.loads(match[6]))
            except ValueError:
                return None
        if match["wiring"]:
            port.append({"接线": match["wiring"]})
        ports.append(port)
    expected_fields = []
    for side, _, name, kind, *_ in ports:
        count = re.search(r"Cluster\((\d+)字段\)", kind)
        if count:
            path = side + ' "' + name + '"' + ".元素" * kind.count("Array[")
            expected_fields.extend(path + ".字段[{}] ".format(i) for i in range(int(count[1])))
    if len(fields) != len(expected_fields) or any(not f.startswith(prefix) for f, prefix in zip(fields, expected_fields)):
        return None
    inputs = [p[2] for p in ports if p[0] == "输入"]
    outputs = [p[2] for p in ports if p[0] == "输出"]
    slots = [p[1] for p in ports if p[1] is not None]
    if not outputs or len(set(slots)) != len(slots) or len(set(inputs)) != len(inputs) or len(set(outputs)) != len(outputs):
        return None
    try:
        functions = [n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name.startswith("_lv_body_")]
        if len(functions) != 1:
            return None
        function = functions[0]
        args = function.args
        if (function.decorator_list or args.defaults or args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg
                or [a.arg for a in args.args] != inputs or not isinstance(function.body[-1], ast.Return)
                or sum(isinstance(n, ast.Return) for n in ast.walk(function)) != 1):
            return None
        steps = []
        source_lines = []
        lines = source.splitlines(keepends=True)
        def expr(node):
            if node.lineno != node.end_lineno:
                raise ValueError("multiline expression")
            value = lines[node.lineno - 1].encode("utf8")[node.col_offset:node.end_col_offset].decode("utf8")
            _expression_key(value)
            return value

        def visit(statements, depth):
            for stmt in statements:
                source_lines.append((stmt.lineno, lines[stmt.lineno - 1].strip()))
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                    steps.append([depth, "set", stmt.targets[0].id, expr(stmt.value)])
                elif isinstance(stmt, (ast.If, ast.For, ast.While)):
                    op = {ast.If: "if", ast.For: "for", ast.While: "while"}[type(stmt)]
                    steps.append([depth, op, expr(stmt.target) if op == "for" else "",
                                  expr(stmt.iter if op == "for" else stmt.test)])
                    visit(stmt.body, depth + 1)
                    if stmt.orelse:
                        if op != "if":
                            raise ValueError("loop else")
                        source_lines.append((stmt.orelse[0].lineno, "else:"))
                        steps.append([depth, "else", "", ""])
                        visit(stmt.orelse, depth + 1)
                elif isinstance(stmt, ast.Expr):
                    call = stmt.value
                    if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                            and isinstance(call.func.value, ast.Name) and call.func.attr in ("append", "extend")
                            and len(call.args) == 1 and not call.keywords):
                        steps.append([depth, call.func.attr, call.func.value.id, expr(call.args[0])])
                    elif ((isinstance(call, ast.Subscript) and isinstance(call.value, ast.Call)) or
                          (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "len")):
                        steps.append([depth, "effect", "", expr(call)])
                    else:
                        raise ValueError("unrepresented effect")
                elif isinstance(stmt, (ast.Break, ast.Pass)):
                    steps.append([depth, "break" if isinstance(stmt, ast.Break) else "pass", "", ""])
                elif isinstance(stmt, ast.Return):
                    values = stmt.value.elts if isinstance(stmt.value, ast.Tuple) else [stmt.value]
                    if len(values) != len(outputs) or stmt.value is None:
                        raise ValueError("output arity")
                    source_lines.extend([source_lines[-1]] * (len(outputs) - 1))
                    steps.extend([depth, "write", name, expr(value)] for name, value in zip(outputs, values))
                else:
                    raise ValueError("unrepresented statement")
        visit(function.body, 0)
        unused = [line[len(UNUSED_CONNECTION):] for line in source.splitlines() if line.startswith(UNUSED_CONNECTION)]
        markers = re.findall(r"^# 原图整数 Case 标签 (.+)$", source, re.M)
        frames = json.loads(markers[0], object_pairs_hook=_unique) if len(markers) == 1 else {}
        if frames and (not isinstance(frames, dict) or set(frames) != {"selector", "structure", "default_diagram", "labels"}
                       or not all(isinstance(frames[k], str) and frames[k].isdigit() for k in ("structure", "default_diagram"))
                       or not isinstance(frames["selector"], str) or not frames["selector"].isidentifier()
                       or not isinstance(frames["labels"], list) or not frames["labels"]
                       or any(not isinstance(row, list) or len(row) != 2 or type(row[0]) is not int
                              or not isinstance(row[1], str) or not row[1].isdigit() for row in frames["labels"])
                       or len({row[0] for row in frames["labels"]}) != len(frames["labels"])):
            return None
        return StatementContract(ports, steps, fields, source_lines, panel_labels, original_labels, unused,
                                 frames, require_case_frames)
    except (SyntaxError, ValueError, TypeError, RecursionError):
        return None
    return None
