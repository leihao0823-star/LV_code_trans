"""Interface Parser pipeline — connector pane from get_subvi_info (no call graph)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..ir.types import LvType, LvTypeKind, Terminal, TerminalDirection
from ..registry.hashing import sha256_text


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

    @property
    def interface_hash(self) -> str:
        # Stable identity for stale checks — semantic prose in ``raw`` alone is ignored
        # once terminals exist, so wording churn does not invalidate the registry.
        parts = [self.description]
        for t in self.terminals:
            parts.append(f"{t.direction.value}:{t.name}:{t.lv_type.kind.value}:{t.required}:{t.default}")
        return sha256_text("\n".join(parts) if parts else self.raw)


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
        class_m = re.search(r'className="([^"]*)"', args)
        classname = (class_m.group(1) if class_m else "").lower()
        is_output = re.search(r"is_indicator\s*=\s*True", args, re.I) is not None

        lv_type = _lv_type_from_panel_add(add_kind, args, classname, dtype_m, dim_m)
        if lv_type is None:
            continue

        term = _match_terminal(ctl, label, terminals, prefer_output=is_output)
        if term:
            # Prefer more specific kinds (STRING/CLUSTER) over weak DBL defaults.
            if _TYPE_RANK.get(lv_type.kind, 0) >= _TYPE_RANK.get(term.lv_type.kind, 0):
                term.lv_type = lv_type


# Mirror terminal_merge ranks so Call Example upgrades beat prototype DBL.
_TYPE_RANK = {
    LvTypeKind.UNKNOWN: 0,
    LvTypeKind.DBL: 1,
    LvTypeKind.I32: 2,
    LvTypeKind.STRING: 3,
    LvTypeKind.BOOLEAN: 4,
    LvTypeKind.ARRAY: 5,
    LvTypeKind.CLUSTER: 6,
    LvTypeKind.ENUM: 6,
    LvTypeKind.VARIANT: 4,
    LvTypeKind.PATH: 3,
}


def _lv_type_from_panel_add(
    add_kind: str,
    args: str,
    classname: str,
    dtype_m: re.Match | None,
    dim_m: re.Match | None,
) -> LvType | None:
    """Infer type from panel.add* line; return None when evidence is too weak."""
    kind_l = add_kind.lower()
    if "addarray" in kind_l or dim_m is not None:
        dtype = (dtype_m.group(1) if dtype_m else "double").lower()
        # Structured dtype dicts (cluster elements) → unknown element, not DBL.
        if dtype.startswith("{") or not dtype:
            elem = LvType(kind=LvTypeKind.UNKNOWN)
        else:
            elem = LvType(kind=_LV_TYPE_MAP.get(dtype, LvTypeKind.DBL))
        dim = int(dim_m.group(1)) if dim_m else 1
        return _nested_array_type(dim, elem)
    if "addcluster" in kind_l:
        return LvType(kind=LvTypeKind.CLUSTER)
    if "addstring" in kind_l or "string" in classname:
        return LvType(kind=LvTypeKind.STRING)
    if "addboolean" in kind_l or "boolean" in classname:
        return LvType(kind=LvTypeKind.BOOLEAN)
    if "addring" in kind_l:
        return LvType(kind=LvTypeKind.ENUM)
    if dtype_m:
        dtype = dtype_m.group(1).lower()
        return LvType(kind=_LV_TYPE_MAP.get(dtype, LvTypeKind.DBL))
    # Generic addControl / missing dtype: do not invent double.
    return None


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
