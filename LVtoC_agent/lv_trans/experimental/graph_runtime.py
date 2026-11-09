"""By-value aggregate and scalar operations for fresh saved-graph emission."""

from __future__ import annotations

import copy
import re
import struct
import math
from types import SimpleNamespace


class Cluster(tuple):
    """Positional saved cluster with stable field aliases for connector adapters."""

    def __new__(cls, values, names):
        result = super().__new__(cls, values)
        result.names = tuple(names)
        return result

    def __getattr__(self, name):
        try:
            return self[self.names.index(name)]
        except ValueError:
            raise AttributeError(name) from None

    def __reduce__(self):
        return Cluster, (tuple(self), self.names)


def make_cluster(values, names):
    return Cluster(values, names)


def field(value, index, name):
    if isinstance(value, (tuple, list)):
        return value[index]
    if isinstance(value, dict):
        return value[name]
    return getattr(value, name)


def replace_fields(value, updates):
    result = copy.deepcopy(value)
    for path, replacement in updates:
        def replace(current, remaining):
            index, name = remaining[0]
            changed = replace(field(current, index, name), remaining[1:]) if len(remaining) > 1 else replacement
            if isinstance(current, (tuple, list)):
                items = list(current)
                items[index] = changed
                return (Cluster(items, current.names) if isinstance(current, Cluster)
                        else tuple(items) if isinstance(current, tuple) else items)
            if isinstance(current, dict):
                current[name] = changed
            else:
                setattr(current, name, changed)
            return current
        result = replace(result, path)
    return result


def cluster_array(value, names):
    return [field(value, i, name) for i, name in enumerate(names)]


def concatenate(parts):
    result = []
    for part in parts:
        result.extend(part)
    return result


def initialize_array(value, dimensions):
    dimensions = [max(0, integer_convert(size, 32, True)) for size in dimensions]
    def build(depth):
        if depth == len(dimensions):
            return copy.deepcopy(value)
        return [build(depth + 1) for _ in range(dimensions[depth])]
    return build(0) if dimensions else []


def integer_convert(value, width, signed):
    if isinstance(value, (list, tuple)):
        return [integer_convert(v, width, signed) for v in value]
    low = -(1 << (width - 1)) if signed else 0
    high = (1 << (width - int(signed))) - 1
    if isinstance(value, float):
        if math.isnan(value):
            return 0
        if math.isinf(value):
            return high if value > 0 else low
        return min(high, max(low, round(value)))
    return integer_coerce(value, width, signed)


def fractional_number(text, offset=0, default=0.0):
    if isinstance(text, (list, tuple)):
        values = [fractional_number(item, offset, default) for item in text]
        return [item[0] for item in values], values[-1][1] if values else max(0, offset)
    offset = max(0, offset)
    match = re.match(r"\s*[+-]?(?:(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|Inf|NaN)", text[offset:])
    return (float(match.group()), offset + match.end()) if match else (default, offset)


def decimal_number(text, offset=0, default=0, width=32, signed=True):
    offset = max(0, offset)
    match = re.match(r"\s*[+-]?\d+", text[offset:])
    if match is None:
        return default, offset
    value = int(match.group())
    low = -(1 << (width - 1)) if signed else 0
    high = (1 << (width - (1 if signed else 0))) - 1
    return max(low, min(high, value)), offset + match.end()


def numeric_cast(value, source, target):
    formats = {"NumFloat32": "f", "NumFloat64": "d", "NumInt8": "b", "NumUInt8": "B",
               "NumInt16": "h", "NumUInt16": "H", "NumInt32": "i", "NumUInt32": "I",
               "NumInt64": "q", "NumUInt64": "Q"}
    source_name, source_array = source
    target_name, target_array = target
    if source_name not in formats or target_name not in formats:
        raise NotImplementedError("Unqualified Type Cast pair")
    values = list(value) if source_array else [value]
    data = b"".join(struct.pack(">" + formats[source_name], item) for item in values)
    fmt = ">" + formats[target_name]
    size = struct.calcsize(fmt)
    if target_array:
        return [struct.unpack(fmt, data[i:i + size])[0] for i in range(0, len(data) - size + 1, size)]
    return struct.unpack(fmt, data[:size].ljust(size, b"\0"))[0]


def integer_coerce(value, width, signed):
    """Integer wire narrowing preserves low bits; floating conversions saturate."""
    if isinstance(value, (list, tuple)):
        return [integer_coerce(v, width, signed) for v in value]
    if isinstance(value, float):
        return integer_convert(value, width, signed)
    bits = int(value) & ((1 << width) - 1)
    return bits - (1 << width) if signed and bits >= (1 << (width - 1)) else bits


def index_row(value, index):
    return list(value[index]) if 0 <= index < len(value) else []


def search_array(value, element, start=0):
    return next((position for position in range(max(0, int(start)), len(value))
                 if value[position] == element), -1)


def coerce_shape(value, schema):
    kind, detail = schema
    if kind == "cluster":
        return Cluster([coerce_shape(field(value, i, name), child)
                        for i, (name, child) in enumerate(detail)], [n for n, _ in detail])
    if kind == "array":
        return [coerce_shape(v, detail) for v in value]
    if detail and detail.startswith(("NumInt", "NumUInt")):
        signed = detail.startswith("NumInt")
        return integer_coerce(value, int(detail[6:] if signed else detail[7:]), signed)
    if detail == "NumFloat32":
        from .numeric_semantics import sgl
        return sgl(value)
    return value


def replace_typed(value, updates, schema):
    result = list(value)
    next_index = 0
    for start, replacement, is_array in updates:
        start = next_index if start is None else start
        next_index = start + 1
        items = replacement if is_array else [replacement]
        for offset, item in enumerate(items):
            index = start + offset
            if 0 <= index < len(result):
                result[index] = coerce_shape(item, schema)
    return result


def replace_substring(text, substring, offset=0, length=None):
    offset = min(len(text), max(0, offset))
    length = len(substring) if length is None else max(0, length)
    return text[offset:offset + length], text[:offset] + substring + text[offset + length:]


def flatten_u8(value, error=None):
    error = error if error is not None else Cluster([False, 0, ""], ["status", "code", "source"])
    return error, "" if field(error, 0, "status") else chr(integer_coerce(value, 8, False))


def unflatten(text, schema, byte_order=0, includes_size=True, error=None, prototype=None):
    """Read typed flattened data; preserve error-cluster flow and unused bytes."""
    error = error if error is not None else Cluster([False, 0, ""], ["status", "code", "source"])
    if field(error, 0, "status"):
        return error, copy.deepcopy(prototype), text
    data = text.encode("latin-1") if isinstance(text, str) else bytes(text)
    endian = {0: ">", 1: "=", 2: "<"}.get(byte_order)
    if endian is None:
        raise NotImplementedError("Unqualified flattened byte order")
    position = 0
    formats = {"NumInt8":"b", "NumUInt8":"B", "NumInt16":"h", "NumUInt16":"H",
               "NumInt32":"i", "NumUInt32":"I", "NumInt64":"q", "NumUInt64":"Q",
               "NumFloat32":"f", "NumFloat64":"d", "Boolean":"?"}
    def take(size):
        nonlocal position
        if size < 0 or position + size > len(data):
            raise ValueError("Truncated flattened value")
        result = data[position:position + size]
        position += size
        return result
    def read(shape):
        nonlocal position
        kind, detail = shape
        if kind == "cluster":
            return Cluster([read(child) for _, child in detail], [name for name, _ in detail])
        if kind == "array":
            if not includes_size:
                raise NotImplementedError("Unqualified array without length prefix")
            length = struct.unpack(endian + "i", take(4))[0]
            if not 0 <= length <= len(data):
                raise ValueError("Invalid flattened array length")
            return [read(detail) for _ in range(length)]
        if detail in ("Variant", "LVVariant"):
            if byte_order != 0:
                raise NotImplementedError("Native Variant byte order is unqualified")
            from .variant_support import unflatten_native_variant
            value = unflatten_native_variant(data[position:])
            if value is None:
                raise ValueError("Missing flattened Variant")
            position = len(data) - len(value.remainder)
            return value
        if detail == "String":
            if not includes_size:
                return take(len(data) - position).decode("latin-1")
            return take(struct.unpack(endian + "i", take(4))[0]).decode("latin-1")
        if detail in formats:
            fmt = endian + formats[detail]
            return struct.unpack(fmt, take(struct.calcsize(fmt)))[0]
        raise NotImplementedError("Unqualified flattened type " + str(detail))
    try:
        value = read(schema)
    except ValueError:
        return Cluster([True, 74, "Unflatten From String"], ["status", "code", "source"]), copy.deepcopy(prototype), text
    rest = data[position:]
    return error, value, rest.decode("latin-1") if isinstance(text, str) else rest


def merge_errors(values):
    errors = []
    for value in values:
        if value is None:
            continue
        if isinstance(value, list) and (not value or not isinstance(value[0], bool)):
            errors.extend(value)
        else:
            errors.append(value)
    for value in errors:
        if field(value, 0, "status"):
            return value
    for value in errors:
        if field(value, 1, "code"):
            return value
    return Cluster([False, 0, ""], ["status", "code", "source"])
