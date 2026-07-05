"""Interface Parser pipeline — connector pane from get_subvi_info (no call graph)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..ir.types import LvType, LvTypeKind, Terminal, TerminalDirection
from ..registry.hashing import sha256_text


@dataclass
class ViInterface:
    description: str = ""
    terminals: list[Terminal] = field(default_factory=list)
    raw: str = ""

    @property
    def interface_hash(self) -> str:
        parts = [self.description]
        for t in self.terminals:
            parts.append(f"{t.direction.value}:{t.name}:{t.lv_type.kind.value}:{t.required}:{t.default}")
        return sha256_text("\n".join(parts) if parts else self.raw)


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
    """Parse connector-pane terminals only (decoupled from call graph)."""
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
    iface.terminals = _extract_terminals(text)
    if not iface.terminals:
        iface.terminals = _extract_vibridge_prototype(text)
    _enrich_terminals_from_call_example(text, iface.terminals)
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
    return m.group(1) if m else ""


def _enrich_terminals_from_call_example(text: str, terminals: list[Terminal]) -> None:
    """Infer array dim / dtype from get_subvi_info #Call Example# panel controls."""
    if not terminals:
        return
    section = _extract_codeblock_after("#Call Example#", text)
    if not section:
        return

    for line in section.splitlines():
        m = re.match(r"(ctl_\w+)=panel\.(add\w+)\((.*)\)\s*$", line.strip())
        if not m:
            continue
        ctl, add_kind, args = m.groups()
        label_m = re.search(r'label="([^"]*)"', args)
        label = label_m.group(1).strip() if label_m else ""
        dim_m = re.search(r"dim=(\d+)", args)
        dtype_m = re.search(r'dtype="([^"]*)"', args)
        dtype = (dtype_m.group(1) if dtype_m else "double").lower()
        is_output = re.search(r"is_indicator\s*=\s*True", args, re.I) is not None

        elem_kind = _LV_TYPE_MAP.get(dtype, LvTypeKind.DBL)
        if "addArray" in add_kind or dim_m is not None:
            dim = int(dim_m.group(1)) if dim_m else 1
            lv_type = _nested_array_type(dim, LvType(kind=elem_kind))
        else:
            lv_type = LvType(kind=elem_kind)

        term = _match_terminal(ctl, label, terminals, prefer_output=is_output)
        if term:
            term.lv_type = lv_type


def _nested_array_type(dim: int, element: LvType) -> LvType:
    t = element
    for _ in range(max(dim, 1)):
        t = LvType(kind=LvTypeKind.ARRAY, element_type=t)
    return t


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


def _extract_vibridge_prototype(text: str) -> list[Terminal]:
    """Parse #Function Prototype# vibridge.subvi(..., in1, in2)[0] lines."""
    m = re.search(
        r"(?P<out>\w+)\s*=\s*vibridge\.subvi\(\s*r?\"[^\"]*\"\s*,\s*(?P<args>[^)]+)\)",
        text,
    )
    if not m:
        return []

    terminals: list[Terminal] = []
    for arg in m.group("args").split(","):
        name = arg.strip()
        if name:
            terminals.append(
                Terminal(
                    name=name,
                    direction=TerminalDirection.INPUT,
                    lv_type=LvType(kind=LvTypeKind.UNKNOWN),
                )
            )
    out_name = m.group("out").lstrip("_").strip()
    if out_name:
        terminals.append(
            Terminal(
                name=out_name,
                direction=TerminalDirection.OUTPUT,
                lv_type=LvType(kind=LvTypeKind.UNKNOWN),
            )
        )
    return terminals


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
    m = re.match(
        r"^(Input|Output|InputOutput|Input/Output|IO)\s*[:：]\s*"
        r"([A-Za-z0-9_]+)(?:\s*[\(\[]\s*([A-Za-z0-9_\s]+)\s*[\)\]])?\s*$",
        s,
        re.IGNORECASE,
    )
    if m:
        g1 = m.group(1).lower().replace(" ", "")
        direction = _DIR_MAP.get(g1, TerminalDirection.INPUT)
        name = m.group(2).strip()
        type_token = (m.group(3) or "Unknown").strip().lower()
    else:
        m2 = re.match(r"^([A-Za-z_][\w]*)\s*[\(\[]\s*([A-Za-z0-9_\s]+)\s*[\)\]]\s*$", s)
        if not m2:
            return None
        direction = section or TerminalDirection.INPUT
        name = m2.group(1).strip()
        type_token = m2.group(2).strip().lower()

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
