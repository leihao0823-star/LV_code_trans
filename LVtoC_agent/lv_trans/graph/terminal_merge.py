"""Reconcile connector-pane terminals with pseudo front-panel controls."""

from __future__ import annotations

import re

from ..ast.models import ControlNode, VI_AST
from ..ir.types import LvType, LvTypeKind, Terminal, TerminalDirection

_NAMED_UNBUNDLE_RE = re.compile(
    r"^([\w,\s]+)=\s*vicluster\.NamedUnbundle\(([^,]+),\[(.*)\]\)\s*$",
    re.I,
)
_CONNECT_TO_RE = re.compile(r"^(\w+)\.connectTo\(([\w.]+)\)\s*$")
_PANEL_CTL_RE = re.compile(
    r"(ctl_\w+)=panel\.add(?:NumericControl|Ring|Cluster|StringControl|BooleanControl|ArrayControl)\(",
    re.I,
)
_LABEL_RE = re.compile(r'label="([^"]*)"', re.I)
_IS_IND_RE = re.compile(r"is_indicator\s*=\s*(True|False)", re.I)
_DTYPE_RE = re.compile(r'dtype="([^"]*)"', re.I)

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


def merge_terminals(
    iface_terminals: list[Terminal],
    ast: VI_AST,
    *,
    pseudo: str = "",
) -> list[Terminal]:
    """
    Union interface + pseudo panel controls so signature matches connectTo wiring.

    Interface types win when specific; pseudo adds missing I/O and upgrades weak types.
    """
    merged: list[Terminal] = [Terminal(**_terminal_dict(t)) for t in iface_terminals]
    cluster_vars = _cluster_vars_from_pseudo(pseudo)
    pseudo_controls = _controls_from_pseudo(pseudo) if pseudo else []

    for ctl in list(ast.all_controls()) + pseudo_controls:
        direction = TerminalDirection.OUTPUT if ctl.is_indicator else TerminalDirection.INPUT
        lv_type = control_to_lv_type(ctl, pseudo, cluster_vars)
        name = (ctl.label or ctl.ctl_name.replace("ctl_", "")).strip()
        if not name:
            continue
        idx = _find_terminal_index(merged, name, ctl.ctl_name, direction)
        if idx is None:
            merged.append(Terminal(name=name, direction=direction, lv_type=lv_type))
        else:
            merged[idx].lv_type = _prefer_type(merged[idx].lv_type, lv_type)

    _ensure_connect_to_outputs(merged, pseudo)
    if ast.connector_pane_order:
        merged = _order_by_connector_pane(merged, ast.connector_pane_order)
    return merged


def control_to_lv_type(
    ctl: ControlNode,
    pseudo: str,
    cluster_vars: dict[str, list[str]] | None = None,
) -> LvType:
    """Infer LV type from panel control metadata (no numeric fallback for clusters)."""
    if ctl.control_type == "Cluster":
        return LvType(kind=LvTypeKind.CLUSTER)

    dtype = (ctl.dtype or "").lower()
    if dtype in ("string", "str", "path"):
        return LvType(kind=LvTypeKind.STRING)
    if dtype in ("boolean", "bool"):
        return LvType(kind=LvTypeKind.BOOLEAN)
    if dtype in ("cluster",):
        return LvType(kind=LvTypeKind.CLUSTER)

    label = (ctl.label or "").strip()
    norm = _normalize_key(label or ctl.ctl_name)
    if norm in ("name",) or norm.endswith("name"):
        return LvType(kind=LvTypeKind.STRING)

    cluster_vars = cluster_vars if cluster_vars is not None else _cluster_vars_from_pseudo(pseudo)
    if _is_cluster_label(label, ctl.ctl_name, cluster_vars, pseudo):
        return LvType(kind=LvTypeKind.CLUSTER)

    if dtype in ("double", "dbl", "f64", "i32", "int", "u32"):
        return _dtype_token_to_lv(dtype)

    if ctl.control_type == "Ring" and not dtype:
        return LvType(kind=LvTypeKind.ENUM)

    return LvType(kind=LvTypeKind.UNKNOWN)


def output_terminal_names_from_pseudo(pseudo: str) -> list[str]:
    """Ordered python-ish output names from connectTo → panel label mapping."""
    if not pseudo:
        return []
    label_by_ctl = _label_by_ctl_from_pseudo(pseudo)
    names: list[str] = []
    seen: set[str] = set()
    for line in pseudo.splitlines():
        m = _CONNECT_TO_RE.match(line.strip())
        if not m:
            continue
        ctl_ref = m.group(2).replace(".t", "")
        label = label_by_ctl.get(ctl_ref, ctl_ref.replace("ctl_", ""))
        py_name = _sanitize_py_name(label)
        if py_name not in seen:
            seen.add(py_name)
            names.append(py_name)
    return names


def _terminal_dict(t: Terminal) -> dict:
    return {
        "name": t.name,
        "direction": t.direction,
        "lv_type": t.lv_type,
        "required": t.required,
        "default": t.default,
    }


def _prefer_type(existing: LvType, new: LvType) -> LvType:
    if _TYPE_RANK.get(new.kind, 0) > _TYPE_RANK.get(existing.kind, 0):
        return new
    return existing


def _dtype_token_to_lv(token: str) -> LvType:
    t = token.lower().split()[0]
    if t in ("double", "dbl", "f64"):
        return LvType(kind=LvTypeKind.DBL)
    if t in ("i32", "int"):
        return LvType(kind=LvTypeKind.I32)
    if t in ("u32",):
        return LvType(kind=LvTypeKind.U32)
    if t in ("string", "str"):
        return LvType(kind=LvTypeKind.STRING)
    if t in ("boolean", "bool"):
        return LvType(kind=LvTypeKind.BOOLEAN)
    if t in ("cluster",):
        return LvType(kind=LvTypeKind.CLUSTER)
    return LvType(kind=LvTypeKind.UNKNOWN)


def _normalize_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _sanitize_py_name(label: str) -> str:
    import keyword

    n = label.strip().replace(" ", "_").lower()
    if keyword.iskeyword(n):
        n = f"{n}_"
    return n.lstrip("_")


def _find_terminal_index(
    terminals: list[Terminal],
    label: str,
    ctl_name: str,
    direction: TerminalDirection,
) -> int | None:
    label_key = _normalize_key(label)
    ctl_key = _normalize_key(ctl_name.replace("ctl_", ""))
    for i, term in enumerate(terminals):
        if term.direction != direction:
            continue
        term_key = _normalize_key(term.name)
        if term_key in (label_key, ctl_key):
            return i
        if label_key and (label_key in term_key or term_key in label_key):
            return i
    return None


def _cluster_vars_from_pseudo(pseudo: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in pseudo.splitlines():
        m = _NAMED_UNBUNDLE_RE.match(line.strip())
        if not m:
            continue
        var = m.group(2).strip()
        fields_raw = m.group(3)
        try:
            import ast as py_ast

            fields = py_ast.literal_eval(f"[{fields_raw}]")
        except (SyntaxError, ValueError):
            fields = [f.strip().strip('"\'') for f in fields_raw.split(",") if f.strip()]
        out[var] = [str(f) for f in fields]
    return out


def _is_cluster_label(
    label: str,
    ctl_name: str,
    cluster_vars: dict[str, list[str]],
    pseudo: str,
) -> bool:
    norm = _normalize_key(label)
    if "info" in norm and norm not in ("machineinfo",):
        return True
    if "cluster" in norm:
        return True
    for var, _fields in cluster_vars.items():
        if _normalize_key(var) == norm:
            return True
        if var in pseudo and label and label.replace(" ", "") in pseudo:
            return True
    ctl_stem = ctl_name.replace("ctl_", "").lower()
    if ctl_stem and f"{ctl_stem}.t" in pseudo:
        for var in cluster_vars:
            if var.lower().startswith(ctl_stem[:4]):
                return True
    return False


def _label_by_ctl_from_pseudo(pseudo: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for line in pseudo.splitlines():
        m = _PANEL_CTL_RE.search(line)
        if not m:
            continue
        ctl = m.group(1)
        lab = _LABEL_RE.search(line)
        mapping[ctl] = lab.group(1).strip() if lab else ctl.replace("ctl_", "")
        mapping[f"{ctl}.t"] = mapping[ctl]
    return mapping


def _controls_from_pseudo(pseudo: str) -> list[ControlNode]:
    """Parse panel controls directly from pseudo when AST omitted them."""
    controls: list[ControlNode] = []
    for line in pseudo.splitlines():
        m = _PANEL_CTL_RE.search(line)
        if not m:
            continue
        ctl = m.group(1)
        ind = _IS_IND_RE.search(line)
        lab = _LABEL_RE.search(line)
        dtype_m = _DTYPE_RE.search(line)
        if not ind or not lab:
            continue
        ctl_type = "Numeric"
        if ".addCluster(" in line:
            ctl_type = "Cluster"
        elif ".addStringControl(" in line:
            ctl_type = "String"
        elif ".addRing(" in line:
            ctl_type = "Ring"
        controls.append(
            ControlNode(
                ctl_name=ctl,
                is_indicator=ind.group(1).lower() == "true",
                label=lab.group(1),
                control_type=ctl_type,
                dtype=dtype_m.group(1) if dtype_m else "",
            )
        )
    return controls


def _ensure_connect_to_outputs(merged: list[Terminal], pseudo: str) -> None:
    """Add output terminals implied by connectTo when interface omitted them."""
    label_by_ctl = _label_by_ctl_from_pseudo(pseudo)
    for line in pseudo.splitlines():
        m = _CONNECT_TO_RE.match(line.strip())
        if not m:
            continue
        ctl_ref = m.group(2).replace(".t", "")
        label = label_by_ctl.get(ctl_ref, ctl_ref.replace("ctl_", ""))
        idx = _find_terminal_index(merged, label, ctl_ref, TerminalDirection.OUTPUT)
        if idx is None:
            ctl = ControlNode(ctl_name=ctl_ref, label=label, is_indicator=True)
            merged.append(
                Terminal(
                    name=label,
                    direction=TerminalDirection.OUTPUT,
                    lv_type=control_to_lv_type(ctl, pseudo),
                )
            )


def _order_by_connector_pane(merged: list[Terminal], order: list[str]) -> list[Terminal]:
    rank = {_normalize_key(c.replace(".t", "")): i for i, c in enumerate(order)}

    def sort_key(t: Terminal) -> tuple[int, int, str]:
        direction_rank = 0 if t.direction == TerminalDirection.INPUT else 1
        pane_rank = rank.get(_normalize_key(t.name), 999)
        return (direction_rank, pane_rank, t.name.lower())

    return sorted(merged, key=sort_key)
