"""Self-contained Python 3.8 runtime emitted only for typed operations in use."""
from __future__ import annotations

# Templates are source, never evaluated by the conversion process.
_RUNTIME = {
    "json_i32": '''def _lv_flatten_i32_json(value, node_id):
    if not isinstance(value, (list, tuple)) or any(
        type(item) is not int or not -(1 << 31) <= item < (1 << 31) for item in value
    ):
        raise NotImplementedError("Flatten To JSON node {}: only one-dimensional I32 arrays are qualified".format(node_id))
    return json.dumps(list(value), separators=(",", ":"), allow_nan=False)
''',
    "i32": '''def _lv_i32(value):
    return (value + (1 << 31)) % (1 << 32) - (1 << 31)
''',
    "divide": '''def _lv_divide(left, right):
    if right != 0:
        return left / right
    if left == 0 or math.isnan(left):
        return math.nan
    return math.copysign(math.inf, left * math.copysign(1.0, right))
''',
    "sin": '''def _lv_sin(value):
    return math.sin(value) if math.isfinite(value) else math.nan
''',
    "array_binary": '''def _lv_array_binary(left, right, operation, wrap_i32=False):
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            raise ValueError("array-array arithmetic requires matching dimensions")
        return [_lv_array_binary(a, b, operation, wrap_i32) for a, b in zip(left, right)]
    if isinstance(left, list):
        return [_lv_array_binary(a, right, operation, wrap_i32) for a in left]
    if isinstance(right, list):
        return [_lv_array_binary(left, b, operation, wrap_i32) for b in right]
    if operation == "+":
        result = left + right
    elif operation == "-":
        result = left - right
    elif operation == "*":
        result = left * right
    else:
        result = _lv_divide(left, right)
    return _lv_i32(result) if wrap_i32 else result
''',
    "array_build": '''def _lv_array_shape(value, rank):
    if rank == 1:
        if any(isinstance(item, list) for item in value):
            raise ValueError("array rank differs from the declared type")
        return (len(value),)
    children = [_lv_array_shape(item, rank - 1) for item in value]
    if children and any(shape != children[0] for shape in children):
        raise ValueError("array input is not rectangular")
    return (len(value),) + (children[0] if children else (0,) * (rank - 1))


def _lv_array_pad(value, dimensions, default):
    if len(dimensions) == 1:
        return list(value) + [default] * (dimensions[0] - len(value))
    return [_lv_array_pad(value[index] if index < len(value) else [], dimensions[1:], default)
            for index in range(dimensions[0])]


def _lv_array_build(inputs, rank, stack, default):
    shapes = [_lv_array_shape(value, rank) for value in inputs]
    dimensions = tuple(max(shape[axis] for shape in shapes) for axis in range(rank))
    if stack:
        return [_lv_array_pad(value, dimensions, default) for value in inputs]
    result = []
    for value, shape in zip(inputs, shapes):
        result.extend(_lv_array_pad(value, (shape[0],) + dimensions[1:], default))
    return result
''',
    "timestamp": '''def _lv_timestamp(seconds):
    if not math.isfinite(seconds) or not -(2 ** 63) <= seconds < 2 ** 63:
        raise ValueError("timestamp seconds must be finite and fit int64")
    whole = math.floor(seconds)
    return {"seconds": whole, "fraction": int((seconds - whole) * (2 ** 64))}


def _lv_system_clock():
    # LabVIEW timestamp epoch: 1904-01-01 UTC, not the Unix epoch.
    return _lv_timestamp(time.time() + 2082844800.0)


_lv_clock = _lv_system_clock
''',
}


def emit_runtime(features):
    features = set(features)
    if "array_binary" in features:
        features.add("divide")
    imports = []
    if "json_i32" in features:
        imports.append("import json")
    if features & {"divide", "sin", "timestamp"}:
        imports.append("import math")
    if "timestamp" in features:
        imports.append("import time")
    helpers = "\n\n".join(_RUNTIME[name].rstrip() for name in _RUNTIME if name in features)
    return imports, helpers


# Definition-time observations for optional native typed-emission reuse.
from ..common.native_snapshot import capture_native_namespace as _capture_emission_namespace

_EMISSION_NATIVE = _capture_emission_namespace(globals())
