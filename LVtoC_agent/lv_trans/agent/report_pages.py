"""Structured model pages for the saved-graph JSON representation."""

from __future__ import annotations

import json
import os
import re
from collections import Counter

from .context import encoded_text_chars


UNUSED_CONNECTION = "# 原图未用接线 "


LOGIC_ANSWER_GUIDE = (
    "默认先用一句话串起输入来源 → 关键处理 → 输出去向。后文只展开会改变结果的条件、公式和回写，"
    "用原端子、字段或已证实的用途指代数据，合并只传值的步骤。运行时数量写成有来源的表达式。"
    "缺少关键接线时，在受影响的步骤写明哪项结果待定；省略无关缺口和逐组未读材料清单。"
    "仅在用户要求源码定位时列出 value_ 数字编号等临时名。"
)


FRAME_DATAFLOW_GUIDE = (
    "涉及帧时追踪输入字段到输出记录，保留类型转换、位宽与高低位来源、条件和哨兵值、"
    "循环边界、记录字段顺序及写入去向。保存图中的 _num.join_numbers(high, low, w) "
    "分别取两输入的低 w 位，将第一项置于高半字、第二项置于低半字。"
    "调用实参中的 coerce_shape 按接收端表示转换，fields 仅更新列出的有序簇字段。整数源转整数"
    "保留目标位宽的低位，有符号目标按补码解释；有限浮点转整数先最近偶数取整再饱和。"
    "目标 NumFloat32 在调用前逐标量舍入到单精度。"
    "_front.numeric_cast 按目标类型重解释源字节。说明循环时沿接线找出真正被遍历的数组。"
    "array_subset 的请求长度是上限，enumerate 遍历实际取得的元素。交代空数组或不足长度时的结果。"
    "多个输出分别沿各自接线找来源。分析空数组时，一次只置空一根线，其余输入保持任意非零值，"
    "将这些值代入输出簇字段取值接线，逐字段核对边界结论。某循环为空时，只改变依赖该循环的输出。"
    "逐项查找没有去重接线时，重复的外层键仍分别执行。内层 break 只结束当前查找。"
    "index_array 的越界返回值与循环次数分别说明。replace_typed 复制目标数组，依次覆盖范围内的位置，"
    "保持目标原长和未覆盖项。首个缺省起点为 0，空替换保留全部原值。分别给出构造和最终写出循环的次数。"
    "integer_convert 对整数按位宽收窄，对有限浮点数先最近偶数取整再饱和到目标范围。"
    "fixed_bits 的三个类型参数依次是总位宽、整数位数、有无符号，小数位数是总位宽减整数位数。"
    "只说明本帧实际出现的运算。涉及物理单位换算时指出单位证据的来源；仅有变量名称或数值运算时保留数值公式。"
)

INTERFACE_ROW = "# 接口声明 "
FIELD_ROW = "# 接口字段 "
CALL_COUNTS = "# 保存图静态子 VI 调用位置"
OUTPUT_WIRES = "# 输出簇字段取值接线"
EXACT_CONSTANTS = "# 框图浮点常量的精确比值"


def exact_constant_ratios(nodes, ast):
    """Compact exact ratios for the floating literals in these saved statements."""
    signs = {id(n.operand): -1 for n in nodes if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub)}
    ratios = {}
    for n in nodes:
        if not isinstance(n, ast.Constant) or type(n.value) is not float:
            continue
        value = signs.get(id(n), 1) * n.value
        if not 0 < abs(value) < 1 or len(repr(abs(value))) < 8:
            continue
        numerator, denominator = value.as_integer_ratio()
        if denominator <= 2 ** 24 and abs(numerator) <= 65535:
            ratios[value] = "{} = {}/{}".format(repr(value), numerator, denominator)
    return [ratios[v] for v in sorted(ratios)[:16]]


def _exact_constants(tree, ast):
    body = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("_lv_body_")), None)
    ratios = exact_constant_ratios(list(ast.walk(body)), ast) if body else []
    if not ratios:
        return ""
    return EXACT_CONSTANTS + "（由已保存的数值约分，物理单位由接线另证）：" + "，".join(ratios) + "\n"


def _output_wires(tree, ast):
    """Trace straight-line cluster assembly through input fields and subVI return ports."""
    body = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("_lv_body_")), None)
    if not body or not all(isinstance(n, (ast.Assign, ast.Return)) for n in body.body):
        return ""
    inputs = {arg.arg for arg in body.args.args}
    values = {name: name for name in inputs}

    def trace(node):
        if isinstance(node, ast.Name):
            return values.get(node.id)
        if isinstance(node, ast.Constant) and type(node.value) in (int, str):
            return repr(node.value)
        if isinstance(node, ast.Attribute):
            owner = trace(node.value)
            return owner + "." + node.attr if isinstance(owner, str) else None
        if not isinstance(node, ast.Call):
            return None
        name = ast.unparse(node.func)
        args = node.args
        if name == "_front.call_saved_vi" and len(args) >= 2 and isinstance(args[1], ast.Constant):
            return "子VI调用点({})".format(args[1].value)
        if name == "_front.replace_fields" and len(args) == 2 and isinstance(args[1], ast.List):
            wires = {}
            for pair in args[1].elts:
                if not isinstance(pair, ast.Tuple) or len(pair.elts) != 2:
                    return None
                path, value = pair.elts
                if not isinstance(path, ast.List) or len(path.elts) != 1:
                    return None
                field = path.elts[0]
                if not isinstance(field, ast.Tuple) or len(field.elts) != 2 or not isinstance(field.elts[1], ast.Constant):
                    return None
                wires[field.elts[1].value] = trace(value)
            return wires
        if name in ("_front.field", "_lv.index_array", "_front.integer_coerce", "_num.sgl"):
            parts = [trace(a) for a in args]
            if all(isinstance(p, str) for p in parts):
                value = "{}({})".format(name.split(".")[-1], ", ".join(parts))
                return value if len(value) <= 240 else None
            if name == "_lv.index_array" and len(parts) == 3 and all(isinstance(p, str) for p in parts[:2]):
                default = ast.unparse(args[2])
                if len(default) <= 160:
                    return "index_array({}, {}, {})".format(parts[0], parts[1], default)
        return None

    for stmt in body.body:
        if isinstance(stmt, ast.Return):
            wires = trace(stmt.value)
            if isinstance(wires, dict):
                def known(value):
                    return {k: known(v) for k, v in value.items() if v is not None} if isinstance(value, dict) else value
                evidence = _json(known(wires))
                if "子VI调用点(" in evidence and "index_array(" in evidence and len(evidence) <= 2000:
                    return OUTPUT_WIRES + "（各字段按各自索引与缺省取值）" + evidence + "\n"
            break
        if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
            return ""
        key = stmt.targets[0].id
        if key in inputs:
            value = stmt.value
            # Only the generated entry normalizations preserve this input's identity.
            if (isinstance(value, ast.IfExp) and ast.unparse(value.test) == key + " is None"
                    and isinstance(value.orelse, ast.Name) and value.orelse.id == key):
                continue
            if (isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or) and len(value.values) == 2
                    and isinstance(value.values[0], ast.Name) and value.values[0].id == key
                    and isinstance(value.values[1], ast.List) and not value.values[1].elts):
                continue
        values[key] = trace(stmt.value)
    return ""


def _call_counts(calls):
    counts = Counter((c["callee"], c.get("frame_scope", "unknown")) for c in calls)
    if not any(n > 1 for n in counts.values()):
        return ""
    names = Counter(os.path.basename(path) for path in {key[0] for key in counts})
    rows = [[os.path.basename(path) if names[os.path.basename(path)] == 1 else path, scope, count]
            for (path, scope), count in counts.items()]
    return "{}共 {} 处（目标、结构范围、位置数；循环每处只计一次）：{}\n".format(
        CALL_COUNTS, sum(counts.values()), _json(rows))


def _array_element(detail):
    element = detail.get("element_type") or {"kind": "Unknown"}
    rank = detail.get("rank")
    # Saved IR also describes what one indexing step returns. Those remaining
    # dimensions belong to the same array and are already counted in its rank.
    while (isinstance(rank, int) and rank > 1 and element.get("kind") == "Array"
           and element.get("rank") == rank - 1):
        element = element.get("element_type") or {"kind": "Unknown"}
        rank -= 1
    return element


def _declared_type(detail, *, expand=True):
    """Render the saved numeric encoding, not its broader shared IR category."""
    kind = detail["kind"]
    numeric = detail.get("numeric_format") or {}
    if numeric:
        encoding = numeric.get("encoding", kind)
        match = re.fullmatch(r"(?:Num|Unit)(UInt|Int|Float)(\d+)", encoding)
        if match and numeric == {"encoding": encoding, "width": int(match[2]), "signed": match[1] != "UInt",
                                 "representation": "float" if match[1] == "Float" else "integer"}:
            return encoding
        return _json(numeric)
    if kind == "Array":
        rank = detail.get("rank")
        shape = detail.get("shape") or []
        dimensions = "{}D".format(rank) if rank is not None else "秩未知"
        if any(d is not None for d in shape):
            dimensions += ",shape=" + _json(shape)
        element = _array_element(detail)
        return "Array[{}]<{}>".format(dimensions, _declared_type(element, expand=expand))
    fields = detail.get("fields") or []
    if fields or kind == "Cluster":
        if not expand:
            return "{}({}字段)".format(kind, len(fields))
        return kind + "{" + ", ".join(_json(f["name"]) + ": " + _declared_type(f["type"])
                                      for f in fields) + "}"
    return kind


EXTERNAL_PIN = "# 打包库调用端接线 "
EXTERNAL_TYPE = "# 打包库端子完整类型 "
CALL_FIXED = "# 子VI调用端定点格式 "


def external_pin_rows(graph):
    rows = []
    schemas = {}
    for call in graph.get("external_calls", []):
        for pin in call.get("pins", []):
            prefix = call["call_uid"].rsplit("::", 1)[0] + "::"
            key = prefix + pin["terminal"]
            reference = graph["terminal_types"].get(key, {})
            detail = graph["type_pool"].get(reference.get("type_id"), {}) if reference.get("resolved") else {}
            display = _declared_type(detail) if detail else "未解析"
            if len(display) > 400:
                schemas[(call["saved_path"].rsplit("/", 1)[-1], pin["type_ref"])] = display
                display = _declared_type(detail, expand=False) + "，原端子 " + pin["type_ref"]
            links = []
            for peer in pin.get("peers", []):
                if peer.get("member"):
                    links.append("{} 槽 {}".format(peer["member"], peer["slot"]))
                elif "aggregate" in peer:
                    agg = graph["terminal_types"].get(prefix + peer["aggregate"], {})
                    fields = graph["type_pool"].get(agg.get("type_id"), {}).get("fields", [])
                    if agg.get("resolved") and 0 <= peer["field"] < len(fields):
                        links.append("簇字段[{}] {}".format(peer["field"], fields[peer["field"]]["name"]))
            if links:
                display += "，相连端 " + "、".join(links)
            member = call["saved_path"].rsplit("/", 1)[-1]
            direction = {"input": "输入", "output": "输出"}[pin["direction"]]
            rows.append("{}{} ({}) {}槽 {}，{}，图 {} 接线 {}，{} → {}。".format(
                EXTERNAL_PIN, member, call["contract"]["function"], direction, pin["slot"], display,
                pin["diagram"], pin["wire"], pin["source"], "、".join(pin["sinks"])))
    return rows + [EXTERNAL_TYPE + member + " " + reference + " = " + declaration
                   for (member, reference), declaration in schemas.items()]


def _interface_rows(ir, header, parameters):
    panel = {(t["direction"], t["name"]): t for t in ir.get("panel_terminals", [])}
    connectors = {(t["direction"], t["name"]): t["type"] for t in header.get("type_contract", {}).get("connectors", [])}
    defaults = {p["name"]: p.get("default") for p in parameters}
    graph = header["saved_graph"]
    rows, fields = [], []
    for pin in header["connector_bindings"]:
        name = pin["name"]
        key = pin["direction"], pin["public_name"]
        terminal = panel.get(key, {})
        detail = terminal.get("type_details") or connectors.get(key) or {"kind": terminal.get("type") or "Unknown"}
        if pin["slot"] is not None and key in connectors and connectors[key] != detail:
            raise ValueError("Inconsistent saved connector and panel types")
        if graph.get("terminal_types") and pin.get("uid"):
            saved = graph["terminal_types"].get(pin["uid"], {})
            if saved.get("resolved") and graph["type_pool"].get(saved["type_id"]) != detail:
                raise ValueError("Interface declaration differs from saved graph terminal type")
        origin = "仅面板" if pin["slot"] is None else "连接板槽 {}".format(pin["slot"])
        direction = {"input": "输入", "output": "输出"}[pin["direction"]]
        identity = _json(name)
        if pin.get("label") and pin["label"] != name:
            identity += "（标签 " + _json(pin["label"]) + "）"
        if key[1] != name:
            identity += "（公开名 " + _json(key[1]) + "）"
        if pin.get("wiring_rule") is not None:
            if pin["slot"] is None or pin["wiring_rule"] not in ("required", "recommended", "optional"):
                raise ValueError("Invalid connector wiring rule")
            rule = {"required": "必接", "recommended": "推荐", "optional": "可选"}[pin["wiring_rule"]]
            identity += "（接线 " + rule + "）"
        row = "{}{} {} {} = {}".format(INTERFACE_ROW, direction, origin, identity, _declared_type(detail, expand=False))
        if direction == "输入" and defaults.get(name) is not None:
            default = defaults[name]
            row += "，入口缺省 " + (_json(default["value"]) if default.get("op") == "constant" else _json(default))
        rows.append(row)
        path = direction + " " + _json(name)
        while detail["kind"] == "Array" and detail.get("element_type"):
            path += ".元素"
            detail = _array_element(detail)
        for i, field in enumerate(detail.get("fields") or []):
            fields.append("{}{}.字段[{}] {} = {}".format(FIELD_ROW, path, i, _json(field["name"]),
                                                          _declared_type(field["type"])))
    return rows + fields or [INTERFACE_ROW + "无输入输出端子"]


def interface_rows(source):
    """Read only the generated declaration header, never comments in the VI body."""
    header, sep, _ = source.partition("\n# 直接调用的 VI：")
    if not sep or not header.startswith("# 入口："):
        return []
    return [line for line in header.split("\n") if line.startswith((INTERFACE_ROW, FIELD_ROW))]


def analysis_logic(vi_path, raw, *, degraded=False):
    """Build a model-only view from the retained report. Never execute the rendering."""
    original = ("解析原文", raw)
    if "saved-graph-ir-json" not in raw[:512]:
        return original
    try:
        document = json.loads(raw)
        if document["representation"] != "saved-graph-ir-json":
            return original
        ir = document["ir"]
        if os.path.normcase(os.path.normpath(ir["vi_path"])) != os.path.normcase(os.path.normpath(vi_path)):
            return "报告路径与目标不一致，材料不可用", ""
        from ..ir.structured_program import PROFILE, validate_program

        if (degraded or ir.get("capability_strategy") != PROFILE
                or ir.get("interface_status") != "declared" or ir.get("dataflow_status") != "complete"
                or ir.get("interface_diagnostics") or ir.get("dataflow_diagnostics")):
            return original
        from .._vendor import ast_compat as ast
        from ..codegen.python_gen import PythonGenerator
        from ..ir.serialize import module_from_dict
        from ..saved_graph.saved_graph_ir import _digest

        module = module_from_dict(ir)
        header = validate_program(module)
        graph = header["saved_graph"]
        digest = header["source_sha256"]
        if (not re.fullmatch("[0-9a-f]{64}", digest) or graph["sha256"] != digest
                or _digest(graph) != header["graph_sha256"]):
            return original
        generator = PythonGenerator()
        rendered, _ = generator.generate(module, [])
        if generator.last_quality_report["readability"]["contract"]["status"] != "passed":
            return original
        tree = ast.parse(rendered)
        compact = ast.unparse(tree)
        if ast.dump(ast.parse(compact)) != ast.dump(tree):
            return original
        index = next(i for i, node in enumerate(module.body) if node.attrs is header)
        label = "精简框图逻辑（源 VI SHA-256 {}，原报告 /ir/body/{}/attrs/saved_graph，逻辑 /ir/body）".format(
            digest, index)
        # Copy connector declarations from the original header so slot identity
        # and panel-only outputs stay visible alongside the executable logic.
        connectors = [[pin["direction"], pin["slot"], pin["name"]] for pin in header["connector_bindings"]]
        entry = next(node for node in module.body if node.attrs.get("entry") is True)
        declarations = _interface_rows(ir, header, entry.attrs["parameters"])
        source = ("# 入口：" + str(header["entry"]) + "\n"
                  + "# 连接板原文对照 [方向, 槽位, 名称]，null 为面板端子\n# "
                  + _json(connectors) + "\n" + "\n".join(declarations)
                  + "\n" + _call_counts(graph.get("calls", [])) + _output_wires(tree, ast) + _exact_constants(tree, ast)
                  + ("# 原图整数 Case 标签 " + _json(graph["scalar_case_labels"]) + "\n" if graph.get("scalar_case_labels") else "")
                  + "".join(UNUSED_CONNECTION + note + "\n" for note in graph.get("unused_connections", []))
                  + "".join(line + "\n" for line in external_pin_rows(graph))
                  + "".join("# 原图保存的启用子图 " + _json(row) + "\n" for row in graph.get("disable_frames", []))
                  + "".join(CALL_FIXED + _json(row) + "\n" for row in graph.get("call_fixed_formats", []))
                  + "# 直接调用的 VI：" + _json(list(module.callees))
                  + "\n" + min((rendered, compact), key=encoded_text_chars))
        if encoded_text_chars(label + source) < encoded_text_chars(raw):
            return label, source
    except (KeyError, TypeError, ValueError, AttributeError, RuntimeError, SyntaxError, IndexError,
            OverflowError, StopIteration):
        pass
    return original


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _local_references(value):
    """Factor identical JSON containers; references are scoped to one report."""
    index = {}
    values = []
    uses = []

    def intern(item):
        if isinstance(item, dict):
            if set(item) in ({"$vi_ref"}, {"$row"}):
                raise ValueError("reserved reference in source")
            result = {key: intern(child) for key, child in item.items()}
        elif isinstance(item, list):
            result = [intern(child) for child in item]
        else:
            return item
        key = _json(result)
        if len(key) < 40:
            return result
        number = index.get(key)
        if number is None:
            number = len(values)
            index[key] = number
            values.append(result)
            uses.append(0)
        uses[number] += 1
        return {"$vi_ref": number}

    def inline(item):
        if isinstance(item, list):
            return [inline(child) for child in item]
        if isinstance(item, dict):
            if set(item) == {"$vi_ref"}:
                number = item["$vi_ref"]
                return inline(values[number]) if uses[number] == 1 else item
            return {key: inline(child) for key, child in item.items()}
        return item

    root = intern(value)
    definitions = {i: inline(item) for i, item in enumerate(values) if uses[i] > 1}
    value = inline(root)
    # Repeated IR node shapes often have a dozen identical empty type fields.
    # Store their invariant fields once and keep varying fields in named column order.
    shapes = {}

    def observe(item):
        if isinstance(item, dict):
            if set(item) == {"$vi_ref"}:
                return
            keys = tuple(item)
            if len(keys) >= 2:
                if keys not in shapes:
                    fixed = {key: val for key, val in item.items() if
                             not isinstance(val, (dict, list)) or not val}
                    shapes[keys] = [0, fixed]
                stats = shapes[keys]
                stats[0] += 1
                for key, val in tuple(stats[1].items()):
                    if type(val) is not type(item[key]) or _json(val) != _json(item[key]):
                        del stats[1][key]
            for child in item.values():
                observe(child)
        elif isinstance(item, list):
            for child in item:
                observe(child)

    observe(value)
    for item in definitions.values():
        observe(item)
    columns = {}
    templates = []
    for keys, (count, fixed) in shapes.items():
        if count >= 3:
            varying = [key for key in keys if key not in fixed]
            columns[keys] = (len(templates), varying)
            templates.append({"fixed": fixed, "fields": varying})

    def rows(item):
        if isinstance(item, dict):
            shape = columns.get(tuple(item))
            if shape is not None:
                number, fields = shape
                return {"$row": [number] + [rows(item[key]) for key in fields]}
            return {key: rows(val) for key, val in item.items()}
        if isinstance(item, list):
            return [rows(val) for val in item]
        return item

    return {"templates": templates, "definitions": {i: rows(v) for i, v in definitions.items()},
            "value": rows(value)}


def saved_graph_pages(text, capacity):
    """Emit the full field dictionary, bottom-up definitions, then the root value."""
    if capacity <= 0 or not text.lstrip().startswith("{") or "saved-graph-ir-json" not in text[:512]:
        return None
    try:
        document = json.loads(text)
        if not isinstance(document, dict) or document.get("representation") != "saved-graph-ir-json":
            return None
        if not isinstance(document.get("ir"), dict):
            return None
        packed = _local_references(document)
        # Each page carries the templates so its varying columns can be read locally.
        legend = _json({"templates": packed["templates"]}) + "\n"
        room = capacity - encoded_text_chars(legend)
        if room < 256:
            return None

        def sections(path, value, offset=0):
            record = _json({"path": path, "offset": offset, "value": value})
            if encoded_text_chars(record) <= room:
                yield record
            elif isinstance(value, dict) and len(value) > 1:
                keys = list(value)
                middle = len(keys) // 2
                for group in (keys[:middle], keys[middle:]):
                    yield from sections(path, {key: value[key] for key in group})
            elif isinstance(value, dict) and value:
                key, child = next(iter(value.items()))
                yield from sections(path + [key], child)
            elif isinstance(value, list) and len(value) > 1:
                middle = len(value) // 2
                yield from sections(path, value[:middle], offset)
                yield from sections(path, value[middle:], offset + middle)
            elif isinstance(value, list) and value:
                yield from sections(path + [offset], value[0])
            else:
                raise ValueError("atomic value exceeds budget")

        def records():
            # Keep adjacent definitions in one object, sharing the record header.
            group = {}
            header_size = encoded_text_chars(_json({"path": ["definitions"], "offset": 0, "value": {}}))
            used = header_size
            for number, item in packed["definitions"].items():
                key = str(number)
                addition = encoded_text_chars(_json({key: item})[1:-1])
                if group and used + 1 + addition > room:
                    yield from sections(["definitions"], group)
                    group, used = {}, header_size
                if header_size + addition > room:
                    yield from sections(["definitions", key], item)
                else:
                    used += (1 if group else 0) + addition
                    group[key] = item
            if group:
                yield from sections(["definitions"], group)
            yield from sections(["root"], packed["value"])

        pages = []
        current = []
        used = 0
        for record in records():
            addition = encoded_text_chars(record)
            if current and used + 2 + addition > room:
                pages.append(legend + "\n".join(current))
                current, used = [], 0
            used += (2 if current else 0) + addition
            current.append(record)
        if current:
            pages.append(legend + "\n".join(current))
        return pages
    except (ValueError, RecursionError):
        return None


REPORT_PAGE_GUIDE = (
    "以下是保存图 JSON 的结构分片。每页首行是字段模板，之后每行给出 path、数组起点 offset 和值；"
    "相同路径的对象按字段合并。$row 的首项是 templates 索引，其 fixed 与 fields 对应的后续值合并成原对象。"
    "$vi_ref 指向本 VI 的 definitions 编号，定义按依赖顺序先给出，root 最后给出。笔记须保留有业务含义的"
    "定义编号、字段、数值、条件及调用关系，未解析的引用保留编号供综合时核对。\n"
)
