"""LabVIEW type system and target-language mappings."""

from __future__ import annotations

import keyword
import re
from dataclasses import dataclass

from ..ir.types import LvType, LvTypeKind, Terminal, TerminalDirection


@dataclass(frozen=True)
class TargetType:
    """Cross-language type triple used by Python/C/Rust codegen."""

    python: str
    c: str
    rust: str


# Single source of truth for LvTypeKind → target bindings.
# CLUSTER→dict (not NamedTuple): pseudo/codegen treat clusters as keyed bags;
# field order is not reliable from advisor text, so dict matches runtime access.
_TYPE_TABLE: dict[LvTypeKind, TargetType] = {
    LvTypeKind.DBL: TargetType("float", "double", "f64"),
    LvTypeKind.I32: TargetType("int", "int32_t", "i32"),
    LvTypeKind.I64: TargetType("int", "int64_t", "i64"),
    LvTypeKind.U32: TargetType("int", "uint32_t", "u32"),
    LvTypeKind.BOOLEAN: TargetType("bool", "bool", "bool"),
    LvTypeKind.STRING: TargetType("str", "const char*", "String"),
    LvTypeKind.PATH: TargetType("str", "const char*", "PathBuf"),
    LvTypeKind.VARIANT: TargetType("Any", "void*", "serde_json::Value"),
    LvTypeKind.ARRAY: TargetType("list", "void*", "Vec"),
    # C侧无名 "struct" 会生成非法的 `struct* x`；退化为 void*（真实VI冒烟发现）
    LvTypeKind.CLUSTER: TargetType("dict", "void*", "struct"),
    LvTypeKind.ENUM: TargetType("Enum", "int32_t", "i32"),
    LvTypeKind.UNKNOWN: TargetType("Any", "double", "f64"),
}


def resolve_type(lv_type: LvType) -> TargetType:
    """Map LvType to TargetType; nests element types for ARRAY."""
    base = _TYPE_TABLE.get(lv_type.kind, _TYPE_TABLE[LvTypeKind.UNKNOWN])
    if lv_type.kind == LvTypeKind.ARRAY and lv_type.element_type:
        elem = resolve_type(lv_type.element_type)
        return TargetType(f"list[{elem.python}]", f"{elem.c}*", f"Vec<{elem.rust}>")
    return base


def terminal_py_name(t: Terminal) -> str:
    """Sanitized Python identifier for a connector-pane terminal."""
    return _sanitize_name(t.name)


def python_type_annotation(lv_type: LvType) -> str:
    """Python type hint string (typing.List for 3.8-compatible codegen)."""
    if lv_type.kind == LvTypeKind.ARRAY and lv_type.element_type:
        inner = python_type_annotation(lv_type.element_type)
        return f"List[{inner}]"
    return resolve_type(lv_type).python


def terminal_to_python(t: Terminal) -> str:
    """Emit `name: Type [= default]` for a Python function parameter."""
    name = terminal_py_name(t)
    py_type = python_type_annotation(t.lv_type)
    if t.default is not None:
        return f"{name}: {py_type} = {t.default!r}"
    if not t.required:
        return f"{name}: {py_type} | None = None"
    return f"{name}: {py_type}"


def terminal_to_c(t: Terminal) -> str:
    """Emit C parameter; outputs/IO and aggregate inputs use pointers."""
    name = _sanitize_name(t.name)
    c_type = resolve_type(t.lv_type).c
    if t.direction == TerminalDirection.OUTPUT:
        return f"{c_type}* {name}"
    if t.direction == TerminalDirection.INPUT_OUTPUT:
        return f"{c_type}* {name}"
    if t.direction == TerminalDirection.INPUT and t.lv_type.kind in (LvTypeKind.ARRAY, LvTypeKind.CLUSTER):
        return f"const {c_type}* {name}"
    return f"{c_type} {name}"


def terminal_to_rust(t: Terminal) -> str:
    """Emit Rust parameter; non-inputs take &mut so callers can write back."""
    name = _sanitize_name(t.name)
    rs_type = resolve_type(t.lv_type).rust
    if t.direction != TerminalDirection.INPUT:
        return f"{name}: &mut {rs_type}"
    return f"{name}: &{rs_type}"


def infer_type_from_literal(value: str) -> LvType:
    """Best-effort LvType from a pseudo literal when advisor omits the type."""
    v = value.strip()
    if v in ("True", "False"):
        return LvType(kind=LvTypeKind.BOOLEAN)
    if v.startswith(('"', "'")):
        return LvType(kind=LvTypeKind.STRING)
    if "." in v:
        try:
            float(v)
            return LvType(kind=LvTypeKind.DBL)
        except ValueError:
            pass
    try:
        int(v)
        return LvType(kind=LvTypeKind.I32)
    except ValueError:
        pass
    return LvType(kind=LvTypeKind.UNKNOWN)


def sanitize_py_identifier(name: str) -> str:
    """Make a valid non-keyword Python identifier from a LabVIEW label.

    ``ABC-`` → ``abc_minus`` (trailing ``-`` is meaningful in StarSim nets),
    ``Y or Yg point out`` → ``y_or_yg_point_out``, ``from`` → ``from_``.
    """
    raw = (name or "").strip()
    # Trailing minus is common on LV net labels (ABC-); keep it distinguishable.
    if raw.endswith("-") and not raw.endswith("--"):
        raw = raw[:-1].rstrip() + "_minus"
    n = re.sub(r"[^A-Za-z0-9_]+", "_", raw).strip("_").lower()
    if not n:
        n = "param"
    if n[0].isdigit():
        n = f"n_{n}"
    if keyword.iskeyword(n):
        n = f"{n}_"
    return n


def _sanitize_name(name: str) -> str:
    return sanitize_py_identifier(name)


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
