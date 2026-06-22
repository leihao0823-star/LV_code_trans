"""Canonical type layer: LV → CanonicalType → target languages."""

from __future__ import annotations

from enum import Enum

from ..ir.types import LvType, LvTypeKind


class CanonicalType(str, Enum):
    FLOAT64 = "Float64"
    INT32 = "Int32"
    INT64 = "Int64"
    UINT32 = "UInt32"
    BOOL = "Bool"
    STRING = "String"
    ARRAY = "Array"
    CLUSTER = "Cluster"
    VARIANT = "Variant"
    UNKNOWN = "Unknown"


_CANONICAL_MAP: dict[LvTypeKind, CanonicalType] = {
    LvTypeKind.DBL: CanonicalType.FLOAT64,
    LvTypeKind.I32: CanonicalType.INT32,
    LvTypeKind.I64: CanonicalType.INT64,
    LvTypeKind.U32: CanonicalType.UINT32,
    LvTypeKind.BOOLEAN: CanonicalType.BOOL,
    LvTypeKind.STRING: CanonicalType.STRING,
    LvTypeKind.ARRAY: CanonicalType.ARRAY,
    LvTypeKind.CLUSTER: CanonicalType.CLUSTER,
    LvTypeKind.VARIANT: CanonicalType.VARIANT,
}

_TARGET_MAP: dict[CanonicalType, dict[str, str]] = {
    CanonicalType.FLOAT64: {"python": "float", "c": "double", "rust": "f64", "cuda": "double"},
    CanonicalType.INT32: {"python": "int", "c": "int32_t", "rust": "i32", "cuda": "int"},
    CanonicalType.INT64: {"python": "int", "c": "int64_t", "rust": "i64", "cuda": "long long"},
    CanonicalType.UINT32: {"python": "int", "c": "uint32_t", "rust": "u32", "cuda": "unsigned int"},
    CanonicalType.BOOL: {"python": "bool", "c": "bool", "rust": "bool", "cuda": "bool"},
    CanonicalType.STRING: {"python": "str", "c": "const char*", "rust": "String", "cuda": "const char*"},
    CanonicalType.ARRAY: {"python": "list", "c": "void*", "rust": "Vec", "cuda": "void*"},
    CanonicalType.CLUSTER: {"python": "dataclass", "c": "struct", "rust": "struct", "cuda": "struct"},
    CanonicalType.VARIANT: {"python": "Any", "c": "void*", "rust": "serde_json::Value", "cuda": "void*"},
    CanonicalType.UNKNOWN: {"python": "Any", "c": "double", "rust": "f64", "cuda": "double"},
}


def to_canonical(lv_type: LvType) -> CanonicalType:
    return _CANONICAL_MAP.get(lv_type.kind, CanonicalType.UNKNOWN)


def to_target(canonical: CanonicalType, lang: str) -> str:
    return _TARGET_MAP.get(canonical, _TARGET_MAP[CanonicalType.UNKNOWN]).get(lang, "double")
