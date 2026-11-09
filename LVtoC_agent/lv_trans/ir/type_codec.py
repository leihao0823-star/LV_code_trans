"""Shared recursive type persistence and evidence-based panel type recovery."""

from __future__ import annotations

import ast
import copy
from typing import Any

from .types import LvType, LvTypeKind, Terminal, TerminalDirection

_DTYPE_KINDS = {
    "double": LvTypeKind.DBL, "dbl": LvTypeKind.DBL, "f64": LvTypeKind.DBL,
    "i32": LvTypeKind.I32, "int": LvTypeKind.I32, "i64": LvTypeKind.I64,
    "u32": LvTypeKind.U32, "bool": LvTypeKind.BOOLEAN, "boolean": LvTypeKind.BOOLEAN,
    "str": LvTypeKind.STRING, "string": LvTypeKind.STRING, "path": LvTypeKind.PATH,
    "variant": LvTypeKind.VARIANT, "enum": LvTypeKind.ENUM,
    "array": LvTypeKind.ARRAY, "cluster": LvTypeKind.CLUSTER,
    "timestamp": LvTypeKind.TIMESTAMP, "waveform": LvTypeKind.WAVEFORM,
}


def type_to_dict(value: LvType) -> dict:
    result = {
        "kind": value.kind.value,
        "element_type": type_to_dict(value.element_type) if value.element_type else None,
        "fields": [{"name": name, "type": type_to_dict(typ)} for name, typ in value.fields],
        "rank": value.rank,
        "shape": list(value.shape),
    }
    if value.numeric_format:
        result["numeric_format"] = copy.deepcopy(value.numeric_format)
    return result


def type_from_dict(data: Any) -> LvType:
    """Legacy kind-only data stays incomplete; malformed new data is rejected."""
    if data is None:
        return LvType()
    if isinstance(data, str):
        return LvType(LvTypeKind(data))
    if not isinstance(data, dict):
        raise ValueError("type details must be a kind or object")
    kind = LvTypeKind(data.get("kind", "Unknown"))
    rank = data.get("rank")
    shape = data.get("shape", [])
    if rank is not None and (type(rank) is not int or rank < 1):
        raise ValueError("array rank must be a positive integer or unknown")
    if not isinstance(shape, list) or any(
        dim is not None and (type(dim) is not int or dim < 0) for dim in shape
    ):
        raise ValueError("array dimensions must be nonnegative integers or unknown")
    if shape and (rank is None or len(shape) != rank):
        raise ValueError("shape and rank disagree")
    if kind != LvTypeKind.ARRAY and (rank is not None or shape):
        raise ValueError("only arrays have rank/shape")
    element = data.get("element_type")
    fields = data.get("fields", [])
    if not isinstance(fields, list):
        raise ValueError("type fields must be an ordered list")
    names = [entry["name"] for entry in fields]
    if any(not isinstance(name, str) or not name for name in names) or len(set(names)) != len(names):
        raise ValueError("type field names must be unique nonempty strings")
    numeric = data.get("numeric_format", {})
    if not isinstance(numeric, dict) or any(
        not isinstance(key, str) or type(value) not in (str, int, bool)
        for key, value in numeric.items()
    ):
        raise ValueError("numeric format must contain scalar metadata")
    return LvType(
        kind, type_from_dict(element) if element is not None else None,
        [(entry["name"], type_from_dict(entry["type"])) for entry in fields],
        rank, list(shape), copy.deepcopy(numeric),
    )


def terminal_to_dict(terminal: Terminal) -> dict:
    return {
        "name": terminal.name, "direction": terminal.direction.value,
        "type": terminal.lv_type.kind.value, "type_details": type_to_dict(terminal.lv_type),
        "required": terminal.required, "default": terminal.default,
    }


def terminal_from_dict(data: dict) -> Terminal:
    return Terminal(
        data["name"], TerminalDirection(data["direction"]),
        type_from_dict(data.get("type_details", data.get("type", "Unknown"))),
        data.get("required", True), data.get("default"),
    )


def array_type(element: LvType, rank: int = 1) -> LvType:
    if type(rank) is not int or rank < 1:
        raise ValueError("array rank must be positive")
    result = element
    for depth in range(1, rank + 1):
        result = LvType(LvTypeKind.ARRAY, element_type=result, rank=depth, shape=[None] * depth)
    return result


def type_from_dtype(dtype: Any) -> LvType:
    if isinstance(dtype, dict):
        return LvType(LvTypeKind.CLUSTER, fields=[
            (str(name), type_from_dtype(value) if isinstance(value, (str, dict)) else literal_type(value))
            for name, value in dtype.items()
        ])
    if isinstance(dtype, str):
        return LvType(_DTYPE_KINDS.get(dtype.lower().strip(), LvTypeKind.UNKNOWN))
    return LvType()


def literal_type(value: Any) -> LvType:
    if isinstance(value, bool):
        return LvType(LvTypeKind.BOOLEAN)
    if isinstance(value, float):
        return LvType(LvTypeKind.DBL)
    if isinstance(value, int):
        return LvType(LvTypeKind.I32 if -(2 ** 31) <= value < 2 ** 31 else LvTypeKind.I64)
    if isinstance(value, str):
        return LvType(LvTypeKind.STRING)
    if isinstance(value, dict):
        return LvType(LvTypeKind.CLUSTER, fields=[(str(key), literal_type(val)) for key, val in value.items()])
    return LvType()


def panel_call_type(call: ast.Call) -> LvType:
    """Read only literal metadata; computed/default data is never executed."""
    metadata = {}
    for keyword in call.keywords:
        try:
            metadata[keyword.arg] = ast.literal_eval(keyword.value)
        except (ValueError, TypeError, SyntaxError):
            continue
    method = call.func.attr.lower() if isinstance(call.func, ast.Attribute) else ""
    classname = str(metadata.get("className", "")).lower()
    dtype = type_from_dtype(metadata.get("dtype"))
    if "addarray" in method:
        rank = metadata.get("dim", 1)
        return array_type(dtype, rank)
    if "addwaveform" in method:
        return LvType(LvTypeKind.WAVEFORM, fields=[
            ("t0", LvType(LvTypeKind.TIMESTAMP)), ("dt", LvType(LvTypeKind.DBL)),
            ("Y", array_type(LvType(LvTypeKind.DBL))),
        ])
    if "addtimestamp" in method:
        return LvType(LvTypeKind.TIMESTAMP)
    if "addcluster" in method:
        return dtype if dtype.kind == LvTypeKind.CLUSTER else LvType(LvTypeKind.CLUSTER)
    if "addstring" in method or "string" in classname:
        return LvType(LvTypeKind.STRING)
    if "addboolean" in method or "boolean" in classname:
        return LvType(LvTypeKind.BOOLEAN)
    if "addring" in method:
        return LvType(LvTypeKind.ENUM)
    return dtype


def refine_type(existing: LvType, evidence: LvType) -> LvType:
    """Fill missing recursive evidence; conflicting concrete types never disappear."""
    if existing.kind == LvTypeKind.UNKNOWN:
        return type_from_dict(type_to_dict(evidence))
    if evidence.kind == LvTypeKind.UNKNOWN:
        return type_from_dict(type_to_dict(existing))
    if existing.kind != evidence.kind:
        raise ValueError("conflicting types: {} vs {}".format(existing.kind.value, evidence.kind.value))
    result = type_from_dict(type_to_dict(existing))
    if evidence.element_type is not None:
        result.element_type = refine_type(existing.element_type or LvType(), evidence.element_type)
    if existing.rank is not None and evidence.rank is not None and existing.rank != evidence.rank:
        raise ValueError("conflicting array ranks")
    result.rank = existing.rank if existing.rank is not None else evidence.rank
    if not result.shape:
        result.shape = list(evidence.shape)
    elif evidence.shape:
        if len(result.shape) != len(evidence.shape):
            raise ValueError("conflicting array shapes")
        for index, dim in enumerate(evidence.shape):
            if result.shape[index] is not None and dim is not None and result.shape[index] != dim:
                raise ValueError("conflicting array dimensions")
            if result.shape[index] is None:
                result.shape[index] = dim
    if evidence.fields:
        if not existing.fields:
            result.fields = [(name, type_from_dict(type_to_dict(typ))) for name, typ in evidence.fields]
        else:
            if [name for name, _ in existing.fields] != [name for name, _ in evidence.fields]:
                raise ValueError("conflicting cluster fields")
            result.fields = [(name, refine_type(typ, other)) for (name, typ), (_, other) in zip(existing.fields, evidence.fields)]
    return result


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
