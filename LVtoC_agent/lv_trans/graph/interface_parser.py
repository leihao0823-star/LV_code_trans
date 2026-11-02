"""Interface Parser pipeline — connector pane from get_subvi_info (no call graph)."""

from __future__ import annotations

import ast
import json
import re
import textwrap
from dataclasses import dataclass, field

from ..ir.types import LvType, LvTypeKind, Terminal, TerminalDirection
from ..registry.hashing import sha256_text
from ..ir.type_codec import panel_call_type, refine_type, terminal_to_dict


@dataclass
class ViInterface:
    """Connector-pane snapshot from get_subvi_info (not call-graph deps).

    Attributes:
        description: VI help / #Description# text for docs and registry identity.
        terminals: Ordered I/O pins; drives IR signature and SDK ParamSignature.
        raw: Original subvi_info; hash fallback when terminals empty.
    """

    description: str = ""
    terminals: list[Terminal] = field(default_factory=list)
    raw: str = ""
    declaration_status: str = "missing"  # declared | inferred | missing | failed
    output_slots: dict[str, int] = field(default_factory=dict)
    diagnostics: list[str] = field(default_factory=list)

    @property
    def interface_hash(self) -> str:
        return sha256_text(json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False))

    def to_dict(self) -> dict:
        return {
            "description": self.description,
            "declaration_status": self.declaration_status,
            "output_slots": dict(self.output_slots),
            "diagnostics": list(self.diagnostics),
            "terminals": [terminal_to_dict(t) for t in self.terminals],
        }


# Normalize LabVIEW / English type tokens from free-form subvi_info lines.
_LV_TYPE_MAP = {
    "dbl": LvTypeKind.DBL,
    "double": LvTypeKind.DBL,
    "i32": LvTypeKind.I32,
    "i64": LvTypeKind.I64,
    "u32": LvTypeKind.U32,
    "boolean": LvTypeKind.BOOLEAN,
    "bool": LvTypeKind.BOOLEAN,
    "string": LvTypeKind.STRING,
    "path": LvTypeKind.PATH,
    "variant": LvTypeKind.VARIANT,
    "array": LvTypeKind.ARRAY,
    "cluster": LvTypeKind.CLUSTER,
    "enum": LvTypeKind.ENUM,
}

# Accept both section headers and inline "Input:/Output:" prefixes.
_DIR_MAP = {
    "input": TerminalDirection.INPUT,
    "in": TerminalDirection.INPUT,
    "output": TerminalDirection.OUTPUT,
    "out": TerminalDirection.OUTPUT,
    "inputoutput": TerminalDirection.INPUT_OUTPUT,
    "input/output": TerminalDirection.INPUT_OUTPUT,
    "io": TerminalDirection.INPUT_OUTPUT,
}


def parse_interface(subvi_info: str) -> ViInterface:
    """
    从 get_subvi_info 文本解析 connector pane，与 call graph 解耦。

    优先结构化 Inputs/Outputs 段；失败则 vibridge 原型兜底，再用 #Call Example#
    补数组维度等面板细节。
    """
    text = subvi_info or ""
    iface = ViInterface(raw=text)
    if not text:
        return iface

    lines = text.splitlines()
    desc_lines: list[str] = []
    for line in lines:
        s = line.strip()
        if s.startswith(("Input", "Output", "调用", "Call", "def ", "SubVI", "子VI")):
            break
        if s:
            desc_lines.append(s)
    iface.description = _extract_description(text) or " ".join(desc_lines)
    prototype = _extract_codeblock_after("#Function Prototype#", text)
    has_header = "#function prototype#" in text.lower()
    if has_header or ("vibridge.subvi" in text and not _extract_terminals(text)):
        try:
            iface.terminals, iface.output_slots = _parse_prototype(prototype if has_header else text)
            iface.declaration_status = "declared"
        except (SyntaxError, ValueError) as exc:
            iface.declaration_status = "failed"
            iface.diagnostics.append("invalid connector prototype: {}".format(exc))
    else:
        iface.terminals = _extract_terminals(text)
        if iface.terminals:
            # Legacy free-form lists can be partial; they do not prove arity.
            iface.declaration_status = "inferred"
            iface.output_slots = {
                t.name: index for index, t in enumerate(
                    t for t in iface.terminals if t.direction != TerminalDirection.INPUT
                )
            }
    _enrich_terminals_from_call_example(text, iface.terminals, iface.diagnostics)
    if iface.diagnostics and iface.declaration_status == "declared":
        iface.declaration_status = "failed"
    return iface


def _extract_description(text: str) -> str:
    m = re.search(r"#Description#\s*(.*?)(?=#\w|```|\Z)", text, re.S | re.I)
    if not m:
        return ""
    return " ".join(ln.strip() for ln in m.group(1).splitlines() if ln.strip())


def _extract_codeblock_after(header: str, text: str) -> str:
    m = re.search(
        rf"{re.escape(header)}\s*```(?:python)?\s*(.*?)```",
        text,
        re.S | re.I,
    )
    if m:
        return m.group(1)
    # Older Advisor versions emit an unfenced prototype section.
    section = re.search(rf"{re.escape(header)}\s*(.*?)(?=^\s*#[^#\n]+#|\Z)", text, re.S | re.M | re.I)
    return section.group(1).strip() if section else ""


def _enrich_terminals_from_call_example(
    text: str, terminals: list[Terminal], diagnostics: list[str] | None = None,
) -> None:
    """Read static panel metadata without executing the example or adding pins."""
    if not terminals:
        return
    section = _extract_codeblock_after("#Call Example#", text)
    if not section:
        return
    try:
        tree = ast.parse(textwrap.dedent(section))
    except SyntaxError as exc:
        if diagnostics is not None:
            diagnostics.append("invalid Call Example metadata: {}".format(exc))
        return
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target, call = node.targets[0], node.value
        if not isinstance(target, ast.Name) or not isinstance(call, ast.Call):
            continue
        if not isinstance(call.func, ast.Attribute) or not call.func.attr.startswith("add"):
            continue
        keywords = {kw.arg: kw.value for kw in call.keywords}
        label_node = keywords.get("label")
        label = label_node.value if isinstance(label_node, ast.Constant) and isinstance(label_node.value, str) else ""
        indicator = keywords.get("is_indicator")
        is_output = isinstance(indicator, ast.Constant) and indicator.value is True
        term = _match_terminal(target.id, label, terminals, prefer_output=is_output)
        if term is None:
            continue
        try:
            term.lv_type = refine_type(term.lv_type, panel_call_type(call))
        except ValueError as exc:
            if diagnostics is not None:
                diagnostics.append("{}: {}".format(term.name, exc))


def _match_terminal(
    ctl: str,
    label: str,
    terminals: list[Terminal],
    *,
    prefer_output: bool,
) -> Terminal | None:
    ctl_stem = ctl.replace("ctl_", "").replace("_", "").lower()
    label_stem = re.sub(r"[^a-z0-9]", "", label.lower())

    candidates = terminals
    if prefer_output:
        outs = [t for t in terminals if t.direction == TerminalDirection.OUTPUT]
        if outs:
            candidates = outs

    for term in candidates:
        term_stem = term.name.replace("_", "").lower()
        if term_stem == ctl_stem or (label_stem and term_stem == label_stem):
            return term
    return None


def format_connector_doc(terminals: list[Terminal]) -> list[str]:
    """Human-readable connector pane lines for Python docstrings."""
    from ..types.type_system import python_type_annotation, terminal_py_name

    lines: list[str] = []
    for t in terminals:
        py_name = terminal_py_name(t)
        lv_name = t.name
        typ = python_type_annotation(t.lv_type)
        direction = t.direction.value
        lines.append(f"    {direction}: {lv_name} ({py_name}: {typ})")
    return lines


def _is_static_vi_path(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    return (
        isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)
        and isinstance(node.left, ast.Name) and node.left.id == "BASE_PATH"
        and isinstance(node.right, ast.Constant) and isinstance(node.right.value, str)
    )


def _parse_prototype(source: str) -> tuple[list[Terminal], dict[str, int]]:
    tree = ast.parse(textwrap.dedent(source).strip())
    if len(tree.body) != 1:
        raise ValueError("expected exactly one connector declaration")
    statement = tree.body[0]
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
        target, expression = statement.targets[0], statement.value
        if isinstance(target, ast.Name):
            outputs = [target.id.lstrip("_")]
        elif isinstance(target, (ast.Tuple, ast.List)) and all(isinstance(item, ast.Name) for item in target.elts):
            outputs = [item.id.lstrip("_") for item in target.elts]
        else:
            raise ValueError("outputs must be connector names")
    elif isinstance(statement, ast.Expr):
        outputs, expression = [], statement.value
    else:
        raise ValueError("unsupported connector declaration")
    slot = None
    if isinstance(expression, ast.Subscript):
        index = expression.slice
        if isinstance(index, ast.Index):  # Python 3.8 AST shape
            index = index.value
        if not isinstance(index, ast.Constant) or type(index.value) is not int or index.value < 0:
            raise ValueError("output slot must be a nonnegative integer")
        slot, expression = index.value, expression.value
        if len(outputs) != 1:
            raise ValueError("projected output slot requires exactly one output")
    if not isinstance(expression, ast.Call) or not isinstance(expression.func, ast.Attribute):
        raise ValueError("expected vibridge.subvi call")
    func = expression.func
    if not isinstance(func.value, ast.Name) or func.value.id != "vibridge" or func.attr != "subvi":
        raise ValueError("expected vibridge.subvi call")
    if not expression.args or not _is_static_vi_path(expression.args[0]):
        raise ValueError("VI path must be a string or BASE_PATH + string")
    if expression.keywords or any(not isinstance(arg, ast.Name) for arg in expression.args[1:]):
        raise ValueError("prototype inputs must be ordered connector names")
    inputs = [arg.id for arg in expression.args[1:]]
    if any(not name for name in outputs) or len(set(inputs + outputs)) != len(inputs + outputs):
        raise ValueError("connector names must be unique and nonempty")
    terminals = [Terminal(name, TerminalDirection.INPUT, LvType()) for name in inputs]
    terminals.extend(Terminal(name, TerminalDirection.OUTPUT, LvType()) for name in outputs)
    slots = {name: slot if slot is not None else index for index, name in enumerate(outputs)}
    return terminals, slots


def _extract_vibridge_prototype(text: str) -> list[Terminal]:
    """Legacy private projection; public parsing retains failure/empty evidence."""
    source = _extract_codeblock_after("#Function Prototype#", text) or text
    try:
        return _parse_prototype(source)[0]
    except (SyntaxError, ValueError):
        return []


def _extract_terminals(text: str) -> list[Terminal]:
    terminals: list[Terminal] = []
    section: TerminalDirection | None = None

    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue

        header = re.match(r"^(Inputs?|Outputs?|InputOutput|Input/Output|IO)\s*[:：]?\s*$", s, re.I)
        if header:
            key = header.group(1).lower().replace(" ", "")
            if key.startswith("input") and "output" not in key:
                section = TerminalDirection.INPUT
            elif key.startswith("output"):
                section = TerminalDirection.OUTPUT
            else:
                section = TerminalDirection.INPUT_OUTPUT
            continue

        term = _parse_terminal_line(s, section)
        if term:
            terminals.append(term)
    return terminals


def _parse_terminal_line(s: str, section: TerminalDirection | None) -> Terminal | None:
    inline = re.match(
        r"^(Input|Output|InputOutput|Input/Output|In|Out|IO)\s*[:：]\s*(.+?)\s*$",
        s,
        re.IGNORECASE,
    )
    if inline:
        key = inline.group(1).lower().replace(" ", "")
        direction = _DIR_MAP.get(key, TerminalDirection.INPUT)
        payload = inline.group(2).strip()
    elif section is not None:
        direction = section
        payload = s.strip()
    else:
        return None

    name, type_token = _split_terminal_payload(payload)
    if not name:
        return None
    lv_kind = _LV_TYPE_MAP.get(type_token.split()[0], LvTypeKind.UNKNOWN)
    optional = "optional" in s.lower() or "?" in s
    default_m = re.search(r"default\s*[:=]\s*([^,\]]+)", s, re.IGNORECASE)
    return Terminal(
        name=name,
        direction=direction,
        lv_type=LvType(kind=lv_kind),
        required=not optional,
        default=default_m.group(1).strip() if default_m else None,
    )


def _split_terminal_payload(payload: str) -> tuple[str, str]:
    """Split ``multi word name (Type)`` without truncating untyped names."""

    text = (payload or "").strip()
    typed = re.match(r"^(.*?)\s*[\(\[]\s*([^\)\]]+)\s*[\)\]]\s*$", text)
    if typed:
        return typed.group(1).strip(), typed.group(2).strip().lower()
    return text, "unknown"


_PURE_PARSE_INTERFACE = parse_interface

_PURE_INTERFACE_HELPERS = tuple((name, value) for name, value in list(globals().items())
                                if callable(value) or isinstance(value, type(re.compile(''))))


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
