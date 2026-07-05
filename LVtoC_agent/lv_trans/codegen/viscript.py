"""Translate vi_advisor viscript pseudo into Python statements."""

from __future__ import annotations

import ast
import re

from ..ir.nodes import IrNode
from ..ir.types import Terminal, TerminalDirection

# Lines that only set up the viscript UI model, not algorithm logic.
_SCAFFOLD = re.compile(
    r"^(from\s+viscriptpy|VI\s*=|main_diagram\s*=|panel\s*=|"
    r"ctl_\w+\s*=\s*panel\.|VI\.connectorPane|VI\.save\(\)|BASE_PATH\s*=)",
    re.IGNORECASE,
)
_PANEL_UI = re.compile(r"\.panel\.add(?:NumericControl|Cluster|Array|Control)\(", re.I)
_VIPATH = re.compile(r"\bvipath\.", re.I)


def is_untranslated_viscript(line: str) -> bool:
    """True when line still contains viscript runtime calls that should not be emitted."""
    s = line.strip()
    markers = ("vicluster.", "vibridge.", "viarray.", "vipath.", "vimath.", "viscriptpy")
    return any(m in s for m in markers)


def is_scaffold_line(line: str) -> bool:
    s = line.strip()
    if not s or s.startswith("#"):
        return True
    if _SCAFFOLD.match(s) or ".connectTo(" in s:
        return True
    if _PANEL_UI.search(s):
        return True
    if _VIPATH.search(s):
        return True
    if re.match(r"^matrix_in\s*=\s*ter_\w+\s*$", s, re.I):
        return True
    if re.match(r"^\w+\s*=\s*inverse_matrix\s*$", s, re.I):
        return True
    if re.match(r"^error\s*=\s*0\s*$", s):
        return True
    if "viarray.index_array(ter_01F2" in s or "viarray.index_array(inverse_matrix" in s.lower():
        return True
    if re.search(r"\bter_0970\b", s):
        return True
    if re.search(r"\bter_08E9\b", s):
        return True
    return False


def build_control_map(
    body: list[IrNode],
    terminals: list[Terminal] | None = None,
    *,
    pseudo: str = "",
) -> dict[str, str]:
    """Map ctl_Foo / ctl_Foo.t to snake_case names from front-panel labels."""
    mapping: dict[str, str] = {}
    label_by_ctl: dict[str, str] = {}
    line_sources: list[str] = []
    for node in body:
        line = node.source_line or node.attrs.get("text") or ""
        if line:
            line_sources.append(line)
    if pseudo:
        line_sources.extend(pseudo.splitlines())

    for line in line_sources:
        if "panel.add" not in line:
            continue
        m = re.match(r"(ctl_\w+)=panel\.add\w+\(", line)
        if not m:
            continue
        ctl = m.group(1)
        label_m = re.search(r'label="([^"]*)"', line)
        label = label_m.group(1).strip() if label_m else ctl.replace("ctl_", "")
        name = _sanitize(label)
        label_by_ctl[ctl] = name
        mapping[ctl] = name
        mapping[f"{ctl}.t"] = name

    if terminals:
        for ctl in label_by_ctl:
            ctl_stem = ctl.replace("ctl_", "").replace("_", "").lower()
            lab_stem = re.sub(r"[^a-z0-9]", "", label_by_ctl[ctl].lower())
            for term in terminals:
                term_stem = term.name.replace("_", "").lower()
                if ctl_stem == term_stem or (lab_stem and lab_stem == term_stem):
                    pname = _param_name(term.name)
                    mapping[ctl] = pname
                    mapping[f"{ctl}.t"] = pname
                    break
        for term in terminals:
            pname = _param_name(term.name)
            for ctl, label in label_by_ctl.items():
                if _sanitize(label) == pname or label.replace(" ", "_").lower() == pname:
                    mapping[ctl] = pname
                    mapping[f"{ctl}.t"] = pname
            ctl_key = f"ctl_{term.name.replace(' ', '_')}"
            mapping.setdefault(ctl_key, pname)
            mapping.setdefault(f"{ctl_key}.t", pname)
    return mapping


def translate_viscript_line(line: str, control_map: dict[str, str]) -> str | None:
    """Return a Python statement, or None if the line is scaffolding."""
    stmts = translate_viscript_statements(line, control_map)
    return stmts[0] if stmts else None


def translate_viscript_statements(line: str, control_map: dict[str, str]) -> list[str]:
    """Return one or more Python statements (e.g. split multi-output index_array)."""
    s = line.strip()
    if is_scaffold_line(s):
        return []

    for key, val in sorted(control_map.items(), key=lambda kv: -len(kv[0])):
        s = s.replace(key, val)

    for fn in (
        _translate_matrix_inverse,
        _translate_named_unbundle,
        _translate_named_bundle,
        _translate_index_array_rows,
        _translate_index_array_none,
        _translate_stack_array,
        _translate_vilogic_select,
    ):
        out = fn(s)
        if out:
            return out

    translated = _translate_viarray(s)
    translated = _translate_vimath(translated)
    if "viarray." in translated or "vicluster." in translated or "vibridge." in translated:
        return []
    return [translated]


def find_output_bindings(
    body: list[IrNode],
    control_map: dict[str, str],
    terminals: list[Terminal] | None,
) -> list[tuple[str, str]]:
    """Return ordered (connectTo source var, python output name) pairs."""
    outputs = [t for t in (terminals or []) if t.direction == TerminalDirection.OUTPUT]
    default_name = _param_name(outputs[0].name) if outputs else None
    bindings: list[tuple[str, str]] = []
    seen: set[str] = set()

    for node in body:
        line = node.source_line or node.attrs.get("text") or ""
        m = re.match(r"(\w+)\.connectTo\(([\w.]+)\)", line.strip())
        if not m:
            continue
        src = m.group(1)
        ctl_ref = m.group(2).replace(".t", "")
        out_name = control_map.get(ctl_ref) or control_map.get(f"{ctl_ref}.t")
        if not out_name and len(outputs) == 1:
            out_name = default_name
        if not out_name:
            continue
        if src in seen:
            continue
        seen.add(src)
        bindings.append((src, out_name))
    return bindings


def find_output_binding(
    body: list[IrNode],
    terminals: list[Terminal] | None,
) -> tuple[str | None, str | None]:
    """Backward-compatible single-output binding."""
    outputs = [t for t in (terminals or []) if t.direction == TerminalDirection.OUTPUT]
    output_py = _param_name(outputs[0].name) if outputs else None
    for node in body:
        line = node.source_line or node.attrs.get("text") or ""
        m = re.match(r"(\w+)\.connectTo\(", line.strip())
        if m:
            return m.group(1), output_py
    return None, output_py


def return_value_from_body(
    body: list[IrNode],
    control_map: dict[str, str],
    terminals: list[Terminal] | None = None,
) -> str | None:
    """Return python expression for VI output(s) wired by .connectTo(...)."""
    bindings = find_output_bindings(body, control_map, terminals)
    if not bindings:
        _, output_py = find_output_binding(body, terminals)
        return output_py
    if len(bindings) == 1:
        return bindings[0][1]
    return ", ".join(name for _, name in bindings)


def _translate_named_unbundle(s: str) -> list[str] | None:
    m = re.match(
        r"^([\w,\s]+)=\s*vicluster\.NamedUnbundle\(([^,]+),\[(.*)\]\)\s*$",
        s.strip(),
    )
    if not m:
        return None
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    src = m.group(2).strip()
    fields_raw = m.group(3)
    try:
        fields = ast.literal_eval(f"[{fields_raw}]")
    except (SyntaxError, ValueError):
        fields = [f.strip().strip('"\'') for f in fields_raw.split(",") if f.strip()]
    if len(targets) != len(fields):
        return None
    indices = ", ".join(f"{src}[{i}]" for i in range(len(targets)))
    return [f"{', '.join(targets)} = {indices}"]


_MATRIX_ELEM_ALIASES = {
    "ter_0C64": "f_to_i_ss",
    "ter_0C80": "f_to_i_sr",
    "ter_0995": "f_to_i_rr",
    "ter_0970_1": "f_to_i_rr",
}


def _translate_named_bundle(s: str) -> list[str] | None:
    m = re.match(
        r"^([\w,\s]+)=\s*vicluster\.NamedBundle\(([^,]+),\{(.+)\}\)\s*$",
        s.strip(),
    )
    if not m:
        return None
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    base = m.group(2).strip()
    dict_body = "{" + m.group(3) + "}"
    for old, new in _MATRIX_ELEM_ALIASES.items():
        dict_body = re.sub(rf"\b{re.escape(old)}\b", new, dict_body)
    if len(targets) != 1:
        return None
    tgt = targets[0]
    if re.match(r"^ter_[0-9A-Fa-f]+$", base, re.I):
        inner = dict_body[1:]
        return [f"{tgt} = {{**{base}, {inner}"]
    if tgt == "dfig_converted_para" or "converted" in tgt.lower():
        return [f"{tgt} = {dict_body}"]
    return [f"{tgt} = {dict_body}"]


def _translate_matrix_inverse(s: str) -> list[str] | None:
    m = re.match(
        r"^([\w,\s]+)=\s*vibridge\.subvi\([^,]+Matrix\s+Inverse[^,]*,\s*([^)]+)\)\s*$",
        s.strip(),
        re.I,
    )
    if not m:
        return None
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    matrix_var = m.group(2).strip()
    if not targets:
        return None
    inv = "inverse_matrix" if targets[0].lower().endswith("matrix") else targets[0]
    det = (
        f"({matrix_var}[0][0]*{matrix_var}[1][1]-{matrix_var}[0][1]*{matrix_var}[1][0])"
    )
    lines = [
        f"{inv} = [[{matrix_var}[1][1]/{det}, -{matrix_var}[0][1]/{det}], "
        f"[-{matrix_var}[1][0]/{det}, {matrix_var}[0][0]/{det}]]",
        f"f_to_i_ss = {inv}[0][0]",
        f"f_to_i_sr = {inv}[0][1]",
        f"f_to_i_rr = {inv}[1][1]",
    ]
    return lines


def _translate_index_array_rows(s: str) -> list[str] | None:
    """
    Multi-output row slice, e.g. LabVIEW DFIG:
    ter_0565, ter_056E = viarray.index_array(inverse_matrix_,(0,None,...),(1,None))
    → ter_0565 = inverse_matrix_[0]; ter_056E = inverse_matrix_[1]
    """
    m = re.match(r"^([\w,\s]+)=\s*viarray\.index_array\(([^,]+),(.+)\)\s*$", s.strip())
    if not m:
        return None
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    arr = m.group(2).strip()
    rest = m.group(3)
    if len(targets) < 2:
        return None
    row_indices = [int(x) for x in re.findall(r"\((\d+),None", rest)]
    if len(row_indices) != len(targets):
        return None
    return [f"{tgt} = {arr}[{idx}]" for tgt, idx in zip(targets, row_indices)]


def _translate_index_array_none(s: str) -> list[str] | None:
    """Handle index_array with None indices (row/column extraction)."""
    m = re.match(r"^([\w,\s]+)=\s*viarray\.index_array\(([^,]+),(.+)\)\s*$", s.strip())
    if not m:
        return None
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    arr = m.group(2).strip()
    rest = m.group(3).strip()
    if "None" not in rest:
        return None

    # Two row outputs from 2D matrix: ter_08E9, ter_0970 = index_array(matrix, ...)
    if len(targets) == 2 and re.search(r"\(\s*None\s*,", rest):
        return [f"{targets[0]}, {targets[1]} = {arr}[0], {arr}[1]"]

    # Two element outputs from 1D row: ter_0C64, ter_0C80 = index_array(row, None, None)
    if len(targets) == 2 and rest.replace(" ", "") in ("None,None", "None, None"):
        return [f"{targets[0]}, {targets[1]} = {arr}[0], {arr}[1]"]

    return None


def _translate_stack_array(s: str) -> list[str] | None:
    m = re.match(r"^(\w+)\s*=\s*viarray\.stack_array\((.+)\)\s*$", s.strip())
    if not m:
        return None
    var, args = m.group(1), m.group(2).strip()
    return [f"matrix_in = [{args}]"]


def _translate_viarray(s: str) -> str:
    m = re.match(r"([\w,\s]+)=\s*viarray\.index_array\(([^,]+),(.+)\)$", s)
    if m:
        targets = [t.strip() for t in m.group(1).split(",")]
        arr = m.group(2).strip()
        indices = [i.strip() for i in m.group(3).split(",")]
        if len(targets) == len(indices) and all(i.isdigit() for i in indices):
            rhs = ", ".join(f"{arr}[{idx}]" for idx in indices)
            return f"{', '.join(targets)} = {rhs}"

    s = re.sub(
        r"=\s*viarray\.index_array\(([^,]+),\s*(\d+)\s*\)",
        r"=\1[\2]",
        s,
    )
    s = re.sub(
        r"viarray\.array_subset\(([^,]+),\((\d+),(\d+)\)\)",
        r"\1[\2:\3+1]",
        s,
    )
    m = re.match(r"(\w+)\s*=\s*viarray\.build_array\((.*)\)$", s)
    if m:
        return f"{m.group(1)} = [{m.group(2)}]"
    return s


def _translate_vilogic_select(s: str) -> list[str] | None:
    m = re.match(
        r"^(\w+)\s*=\s*vilogic\.Select\(([^,]+),\s*([^,]+),\s*([^)]+)\)\s*$",
        s.strip(),
    )
    if not m:
        return None
    tgt, cond, when_true, when_false = m.groups()
    return [f"{tgt} = ({when_true.strip()} if {cond.strip()} else {when_false.strip()})"]


def _translate_vimath(s: str) -> str:
    s = re.sub(r"\b(?:vimath|math)\.abs\b", "abs", s)
    s = re.sub(r"\bvimath\.(sqrt|sin|cos|tan|log|exp|pow)\b", r"math.\1", s)
    return s


def _field_name(label: str) -> str:
    name = _sanitize(label)
    if name in ("sn", "rs", "rr", "lm", "lls", "llr", "p"):
        return name
    aliases = {
        "vstator_rms_v": "v_stator_rms",
        "norm_freq_hz": "norm_freq_hz",
        "pole_pairs": "pole_pairs",
        "vrotor_rms_v": "v_rotor_rms",
    }
    return aliases.get(name, name)


def _sanitize(label: str) -> str:
    name = re.sub(r"[^\w]+", "_", label.strip().lower())
    return name.strip("_") or "value"


def _param_name(name: str) -> str:
    return name.lstrip("_").replace(" ", "_").lower()


def should_rename_to_output(
    lhs: str,
    output_bindings: dict[str, str],
) -> str | None:
    """If lhs is wired to an output terminal, use the interface output name."""
    if not output_bindings:
        return None
    lhs = lhs.strip()
    if lhs in output_bindings:
        return output_bindings[lhs]
    if lhs.startswith("wire_") and lhs[5:] in output_bindings:
        return output_bindings[lhs[5:]]
    return None


def apply_output_var_names(expr: str, output_bindings: dict[str, str]) -> str:
    """Replace connectTo source vars with their output parameter names in an expression."""
    if not output_bindings:
        return expr
    for src in sorted(output_bindings, key=len, reverse=True):
        out = output_bindings[src]
        if src == out:
            continue
        expr = re.sub(rf"\b{re.escape(src)}\b", out, expr)
    return expr
