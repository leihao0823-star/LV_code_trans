"""LabVIEW type system and target-language mappings."""

from __future__ import annotations

import keyword
from dataclasses import dataclass

from ..ir.types import LvType, LvTypeKind, Terminal, TerminalDirection


@dataclass(frozen=True)
class TargetType:
    python: str
    c: str
    rust: str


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
    LvTypeKind.CLUSTER: TargetType("dataclass", "struct", "struct"),
    LvTypeKind.ENUM: TargetType("Enum", "int32_t", "i32"),
    LvTypeKind.UNKNOWN: TargetType("Any", "double", "f64"),
}


def resolve_type(lv_type: LvType) -> TargetType:
    base = _TYPE_TABLE.get(lv_type.kind, _TYPE_TABLE[LvTypeKind.UNKNOWN])
    if lv_type.kind == LvTypeKind.ARRAY and lv_type.element_type:
        elem = resolve_type(lv_type.element_type)
        return TargetType(f"list[{elem.python}]", f"{elem.c}*", f"Vec<{elem.rust}>")
    return base


def terminal_py_name(t: Terminal) -> str:
    return _sanitize_name(t.name)


def python_type_annotation(lv_type: LvType) -> str:
    """Python type hint string (typing.List for 3.8-compatible codegen)."""
    if lv_type.kind == LvTypeKind.ARRAY and lv_type.element_type:
        inner = python_type_annotation(lv_type.element_type)
        return f"List[{inner}]"
    return resolve_type(lv_type).python


def terminal_to_python(t: Terminal) -> str:
    name = terminal_py_name(t)
    py_type = python_type_annotation(t.lv_type)
    if t.default is not None:
        return f"{name}: {py_type} = {t.default!r}"
    if not t.required:
        return f"{name}: {py_type} | None = None"
    return f"{name}: {py_type}"


def terminal_to_c(t: Terminal) -> str:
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
    name = _sanitize_name(t.name)
    rs_type = resolve_type(t.lv_type).rust
    if t.direction != TerminalDirection.INPUT:
        return f"{name}: &mut {rs_type}"
    return f"{name}: &{rs_type}"


def infer_type_from_literal(value: str) -> LvType:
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


def _sanitize_name(name: str) -> str:
    n = name.lstrip("_").replace(" ", "_").lower()
    if keyword.iskeyword(n):
        n = f"{n}_"
    return n
