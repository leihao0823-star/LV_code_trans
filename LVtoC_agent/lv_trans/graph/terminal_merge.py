"""Reconcile connector-pane terminals with pseudo front-panel controls."""

from __future__ import annotations

import ast as py_ast
import re

from ..ir.type_codec import array_type, panel_call_type, refine_type, type_from_dict, type_from_dtype, type_to_dict

from ..ast.models import ControlNode, VI_AST
from ..ir.types import LvType, LvTypeKind, Terminal, TerminalDirection

_NAMED_UNBUNDLE_RE = re.compile(
    r"^([\w,\s]+)=\s*vicluster\.NamedUnbundle\(([^,]+),\[(.*)\]\)(?:\[[^\]]*\])?\s*$",
    re.I,
)
_CONNECT_TO_RE = re.compile(r"^([\w.]+)\.connectTo\(([\w.]+)\)\s*$")
# 容器无关：panel.add* 以及 tab_control.pages[N].add* 等任意容器的控件定义。
# 此前只认 panel.，导致 Tab 控件页里的前面板控件未并入签名 → body 引用未定义 ctl_X。
_PANEL_CTL_RE = re.compile(
    r"(ctl_\w+)\s*=\s*[\w.\[\]]*\.add(?:NumericControl|Ring|Cluster|StringControl|BooleanControl|ArrayControl|WaveformData|TimeStamp|Array|Control)\(",
    re.I,
)
_LABEL_RE = re.compile(r'label="([^"]*)"', re.I)
_IS_IND_RE = re.compile(r"is_indicator\s*=\s*(True|False)", re.I)
_DTYPE_RE = re.compile(r'dtype="([^"]*)"', re.I)
_FUZZY_STOP_KEYS = frozenset(
    {
        "array",
        "boolean",
        "cluster",
        "data",
        "input",
        "numeric",
        "output",
        "path",
        "result",
        "string",
        "value",
    }
)

# Higher rank = more specific. Prefer structured/typed kinds over UNKNOWN/DBL so
# a weak panel dtype cannot erase connector-pane CLUSTER/ARRAY/ENUM info.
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
    authoritative: bool = False,
) -> list[Terminal]:
    """
    合并 connector-pane 与伪代码面板控件，使函数签名与 connectTo 连线一致。

    策略：以 interface terminals 为底；pseudo/AST 仅补缺 I/O，并用 _prefer_type
    升级弱类型。界面类型在更具体时优先保留（见 _TYPE_RANK），避免伪代码默认
    DBL/UNKNOWN 覆盖真实 CLUSTER/ARRAY。
    """
    merged: list[Terminal] = [Terminal(**_terminal_dict(t)) for t in iface_terminals]
    cluster_vars = _cluster_vars_from_pseudo(pseudo)
    pseudo_controls = _controls_from_pseudo(pseudo) if pseudo else []

    for ctl in list(ast.all_controls()) + pseudo_controls:
        direction = TerminalDirection.OUTPUT if ctl.is_indicator else TerminalDirection.INPUT
        lv_type = (
            type_from_dict(ctl.attrs["type_details"])
            if authoritative and "type_details" in ctl.attrs
            else control_to_lv_type(ctl, pseudo, cluster_vars)
        )
        name = (ctl.label or ctl.ctl_name.replace("ctl_", "")).strip()
        if not name:
            continue
        idx = _find_terminal_index(merged, name, ctl.ctl_name, direction)
        if idx is None:
            if not authoritative:
                merged.append(Terminal(name=name, direction=direction, lv_type=lv_type))
        else:
            merged[idx].lv_type = (
                refine_type(merged[idx].lv_type, lv_type) if authoritative
                else _prefer_type(merged[idx].lv_type, lv_type)
            )

    if not authoritative:
        _ensure_connect_to_outputs(merged, pseudo)
    if ast.connector_pane_order and not authoritative:
        merged = _order_by_connector_pane(merged, ast.connector_pane_order, pseudo)
    return merged


def control_to_lv_type(
    ctl: ControlNode,
    pseudo: str,
    cluster_vars: dict[str, list[str]] | None = None,
) -> LvType:
    """Infer LV type from panel control metadata (no numeric fallback for clusters)."""
    details = ctl.attrs.get("type_details")
    if details is not None:
        recovered = type_from_dict(details)
        if recovered.kind not in (LvTypeKind.DBL, LvTypeKind.I32, LvTypeKind.I64, LvTypeKind.U32, LvTypeKind.UNKNOWN):
            return recovered
    # Prefer add*Control kind over missing/wrong dtype (Numeric often used for clusters).
    if ctl.control_type == "Cluster":
        return LvType(kind=LvTypeKind.CLUSTER)
    if ctl.control_type == "String":
        return LvType(kind=LvTypeKind.STRING)
    if ctl.control_type == "Boolean":
        return LvType(kind=LvTypeKind.BOOLEAN)
    if ctl.control_type == "Array":
        return array_type(type_from_dtype(ctl.dtype), ctl.attrs.get("dim", 1))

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
        # connectTo is also used for internal wiring (notably
        # ``next_value.connectTo(shift_register_tri_alias)``).  Only panel
        # controls can become connector outputs; treating arbitrary ter_*/reg_*
        # targets as indicators creates phantom return values.
        if ctl_ref not in label_by_ctl and not ctl_ref.lower().startswith("ctl_"):
            continue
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
        "lv_type": type_from_dict(type_to_dict(t.lv_type)),
        "required": t.required,
        "default": t.default,
    }


def _prefer_type(existing: LvType, new: LvType) -> LvType:
    """Keep the more specific kind; tie → keep existing (interface usually first)."""
    if existing.kind == new.kind or existing.kind == LvTypeKind.UNKNOWN or new.kind == LvTypeKind.UNKNOWN:
        return refine_type(existing, new)
    # Legacy lists/panel labels were weak hints. Only this compatibility path
    # may prefer a more specific kind; declared connectors use refine_type.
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
    from ..types.type_system import sanitize_py_identifier

    return sanitize_py_identifier(label)


def _find_terminal_index(
    terminals: list[Terminal],
    label: str,
    ctl_name: str,
    direction: TerminalDirection,
) -> int | None:
    """
    Match panel label/ctl to a terminal without short-substring collisions.

    Short keys like ``r`` / ``to`` must not match inside ``fpga_process_info`` —
    that previously overwrote cluster types with scalar DBL.
    """
    label_key = _normalize_key(label)
    ctl_key = _normalize_key(ctl_name.replace("ctl_", ""))
    # Pass 1: exact stem
    for i, term in enumerate(terminals):
        if term.direction != direction:
            continue
        term_key = _normalize_key(term.name)
        if term_key and term_key in (label_key, ctl_key):
            return i
    # Pass 2: strip common in/out suffixes then exact
    for i, term in enumerate(terminals):
        if term.direction != direction:
            continue
        term_key = _strip_io_suffix(_normalize_key(term.name))
        for key in (label_key, ctl_key):
            if key and term_key and term_key == _strip_io_suffix(key):
                return i
    # Pass 3: containment only for longer stems (avoid "r" ⊂ "process")
    for i, term in enumerate(terminals):
        if term.direction != direction:
            continue
        term_key = _normalize_key(term.name)
        for key in (label_key, ctl_key):
            if key in _FUZZY_STOP_KEYS or term_key in _FUZZY_STOP_KEYS:
                continue
            if len(key) >= 6 and (key in term_key or term_key in key):
                return i
    return None


def _strip_io_suffix(key: str) -> str:
    for suffix in ("in", "out", "input", "output"):
        if key.endswith(suffix) and len(key) > len(suffix) + 1:
            return key[: -len(suffix)]
    return key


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
    """
    Heuristic cluster detection from label / NamedUnbundle usage.

    Avoid substring traps: label "R" is almost always present in pseudo text,
    so never treat short labels as clusters via bare `in pseudo` checks.
    """
    norm = _normalize_key(label)
    # *Info* / *Info_in* / *Info_out* → cluster; keep machineinfo as opaque name.
    if re.search(r"info(in|out)?$", norm) or "processinfo" in norm or "cluster" in norm:
        if norm != "machineinfo":
            return True
    if "cluster" in norm:
        return True

    # Exact match against NamedUnbundle source vars (ctl_*.t or semantic names).
    for var in cluster_vars:
        var_key = _normalize_key(var.replace(".t", "").replace("ctl_", ""))
        if var_key and var_key == norm:
            return True

    # ctl_Foo.t used as NamedUnbundle source → Foo is a cluster.
    ctl_stem = ctl_name.replace("ctl_", "")
    ctl_key = _normalize_key(ctl_stem)
    if ctl_key and any(
        _normalize_key(v.replace(".t", "").replace("ctl_", "")) == ctl_key for v in cluster_vars
    ):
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


def find_control_id_collisions(pseudo: str) -> dict[str, list[str]]:
    """Return Advisor control identifiers reused for distinct panel objects.

    vi_advisor derives ``ctl_*`` names from labels. Duplicate labels on
    different Tab pages can therefore collapse multiple controls into one
    identifier, losing the source/output association. The raw definitions are
    retained for diagnostics; downstream must not guess which control a wire
    meant.
    """

    definitions: dict[str, list[str]] = {}
    for line in (pseudo or "").splitlines():
        m = _PANEL_CTL_RE.search(line)
        if not m:
            continue
        ctl = m.group(1)
        source = line.strip()
        bucket = definitions.setdefault(ctl, [])
        if source not in bucket:
            bucket.append(source)
    return {ctl: lines for ctl, lines in definitions.items() if len(lines) > 1}


def _panel_type_attrs(line: str) -> dict:
    try:
        statement = py_ast.parse(line.strip()).body[0]
        if isinstance(statement, py_ast.Assign) and isinstance(statement.value, py_ast.Call):
            return {"type_details": type_to_dict(panel_call_type(statement.value))}
    except (SyntaxError, ValueError):
        pass
    return {}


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
        elif ".addStringControl(" in line or (
            ".addControl(" in line and "string" in line.lower()
        ):
            ctl_type = "String"
        elif ".addBooleanControl(" in line or (
            ".addControl(" in line and "boolean" in line.lower()
        ):
            ctl_type = "Boolean"
        elif ".addArrayControl(" in line or ".addArray(" in line:
            ctl_type = "Array"
        elif ".addRing(" in line:
            ctl_type = "Ring"
        controls.append(
            ControlNode(
                ctl_name=ctl,
                is_indicator=ind.group(1).lower() == "true",
                label=lab.group(1),
                control_type=ctl_type,
                dtype=dtype_m.group(1) if dtype_m else "",
                attrs=_panel_type_attrs(line),
            )
        )
    return controls


def _ensure_connect_to_outputs(merged: list[Terminal], pseudo: str) -> None:
    """
    connectTo 回退：伪代码写了 wire→indicator，但 get_subvi_info 漏了该输出时补上。
    否则 codegen 签名缺返回值，与面板连线不一致。
    """
    label_by_ctl = _label_by_ctl_from_pseudo(pseudo)
    for line in pseudo.splitlines():
        m = _CONNECT_TO_RE.match(line.strip())
        if not m:
            continue
        ctl_ref = m.group(2).replace(".t", "")
        if ctl_ref not in label_by_ctl and not ctl_ref.lower().startswith("ctl_"):
            continue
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


def _order_by_connector_pane(
    merged: list[Terminal],
    order: list[str],
    pseudo: str = "",
) -> list[Terminal]:
    """
    Order terminals by connector-pane rank while tolerating ``ctl_*`` names.

    ``connectControls`` emits panel control ids (``ctl_n_delay__0_``), while
    merged terminals are keyed by panel labels (``n delay (0)``).  Normalizing
    each pane entry through the pseudo's ``ctl_* -> label`` mapping makes
    numeric-suffix labels like ``n delay (0)`` match their control, so the
    generated parameter order follows the real connector pane instead of
    falling back to alphabetical order.
    """
    label_by_ctl = _label_by_ctl_from_pseudo(pseudo)
    rank: dict[str, int] = {}
    for index, entry in enumerate(order):
        control = entry.strip().replace(".t", "")
        label = label_by_ctl.get(control, control.replace("ctl_", ""))
        rank[_normalize_key(label)] = index

    def sort_key(t: Terminal) -> tuple[int, int, str]:
        direction_rank = 0 if t.direction == TerminalDirection.INPUT else 1
        pane_rank = rank.get(_normalize_key(t.name), 999)
        return (direction_rank, pane_rank, t.name.lower())

    return sorted(merged, key=sort_key)


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
