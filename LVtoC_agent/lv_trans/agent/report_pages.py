"""Structured model pages for the saved-graph JSON representation."""

from __future__ import annotations

import json

from .context import encoded_text_chars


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
