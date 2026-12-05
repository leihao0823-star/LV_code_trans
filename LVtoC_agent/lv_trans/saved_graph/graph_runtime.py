"""By-value aggregate and scalar operations for fresh saved-graph emission."""

from __future__ import annotations

import copy
import json
import operator
import os
import re
import struct
import math
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace


_vi_reference_provider = ContextVar("labview_vi_reference_provider", default=None)
_saved_state = ContextVar("labview_saved_state", default=None)
_saved_call_path = ContextVar("labview_saved_call_path", default=())
_saved_vi_names = ContextVar("labview_saved_vi_names", default=())
_saved_clone_name_provider = ContextVar("labview_saved_clone_names", default=None)


@contextmanager
def use_vi_references(provider):
    """Resolve saved VI reference constants through the caller's LabVIEW host."""
    token = _vi_reference_provider.set(provider)
    try:
        yield
    finally:
        _vi_reference_provider.reset(token)


def open_saved_vi_reference(caller, path_tokens):
    provider = _vi_reference_provider.get()
    if provider is None:
        raise RuntimeError("Provide saved front panel references using use_vi_references(...)")
    return provider(caller, path_tokens)


@contextmanager
def saved_execution():
    """Own the preallocated subVI instances for one top-level execution."""
    token = _saved_state.set({})
    path_token = _saved_call_path.set(())
    try:
        yield
    finally:
        _saved_call_path.reset(path_token)
        _saved_state.reset(token)


def run_saved_vi(body, /, *args):
    if _saved_state.get() is not None:
        return body(*args)
    with saved_execution():
        return body(*args)


def run_named_saved_vi(qualified_name, body, /, *args):
    provider = _saved_clone_name_provider.get()
    if provider is not None:
        actual = provider(qualified_name, _saved_call_path.get())
        if actual is not None:
            if actual != qualified_name and not re.fullmatch(re.escape(qualified_name) + r":[0-9]+", actual):
                raise ValueError("Clone name does not identify " + qualified_name)
            qualified_name = actual
    token = _saved_vi_names.set((qualified_name,) + _saved_vi_names.get())
    try:
        return run_saved_vi(body, *args)
    finally:
        _saved_vi_names.reset(token)


def call_chain():
    """Return saved qualified VI names from the current VI to its top-level caller."""
    return list(_saved_vi_names.get())


@contextmanager
def use_saved_call_context(clone_names=None, *, callers=()):
    """Supply a native caller chain and host-assigned instance names at saved call sites."""
    token = _saved_clone_name_provider.set(clone_names)
    names = _saved_vi_names.set(tuple(callers) + _saved_vi_names.get())
    try:
        yield
    finally:
        _saved_vi_names.reset(names)
        _saved_clone_name_provider.reset(token)


def replace_first_literal(text, search, replacement, error):
    if error is None:
        error = make_cluster((False, 0, ""), ("status", "code", "source"))
    if field(error, 0, "status"):
        return text, 0, -1, error
    if any("\x00" in value for value in (text, search, replacement)):
        raise ValueError("Search and Replace String requires native error handling for NUL bytes")
    start = text.find(search)
    if start < 0:
        return text, 0, -1, error
    return text[:start] + replacement + text[start + len(search):], 1, start + len(replacement), error


def call_saved_vi(body, call_site, /, **kwargs):
    token = _saved_call_path.set(_saved_call_path.get() + (call_site,))
    try:
        return body(**kwargs)
    finally:
        _saved_call_path.reset(token)


def read_vi_state(cell, default):
    state = _saved_state.get()
    return default if state is None else state.get((_saved_call_path.get(), cell), default)


def write_vi_state(cell, value):
    state = _saved_state.get()
    if state is not None:
        state[_saved_call_path.get(), cell] = value


def to_timestamp(seconds):
    """Encode numerical seconds since 1904 as signed seconds and an unsigned fraction."""
    numerator, denominator = seconds.as_integer_ratio()
    integral, fraction = divmod(numerator, denominator)
    if not -(1 << 63) <= integral < (1 << 63):
        raise OverflowError("Value is outside the saved LabVIEW timestamp range")
    return integral, (fraction << 64) // denominator


def sinc(value):
    if not math.isfinite(value):
        return math.nan
    return math.sin(value) / value if value else 1.0


def sine_cosine(value):
    return (math.sin(value), math.cos(value)) if math.isfinite(value) else (math.nan, math.nan)


def dvr_valid(reference):
    """Recognize the package's one-cell data value reference representation."""
    return isinstance(reference, list) and len(reference) == 1


def dvr_error(reference, vi_name):
    if dvr_valid(reference):
        return make_cluster((False, 0, ""), ("status", "code", "source"))
    return make_cluster((True, 1556, "In Place Element Structure in " + vi_name),
                        ("status", "code", "source"))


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


_FORMAT_TOKEN = re.compile(r"%(?:(\d+)\$)?([-+ 0]*)(\d{0,4})(\.\d{1,3})?([dsfuxo])")
_FORMAT_ESCAPE = {"\\": "\\", "s": " ", "r": "\r", "n": "\n", "t": "\t",
                  "b": "\b", "f": "\f"}


class LabVIEWStop(RuntimeError):
    """The current generated VI call hierarchy was aborted by Stop."""


def stop_vi(condition):
    if condition:
        raise LabVIEWStop("The saved Stop node aborted this VI call hierarchy")


def format_into_string(template, initial, arguments, error):
    error_names = ("status", "code", "source")
    if error is None:
        error = make_cluster((False, 0, ""), error_names)
    if field(error, 0, "status"):
        return initial, error
    if template is None:
        template = " ".join("%s" if isinstance(value, (str, bool)) else
                            "%d" if isinstance(value, int) else "%f" for value in arguments)

    parts = [initial]
    cursor = sequential = 0
    positional = False

    def failure(code, index):
        return "".join(parts), make_cluster((True, code, "Format Into String (arg {})".format(index + 1)), error_names)

    while cursor < len(template):
        char = template[cursor]
        cursor += 1
        if char == "\\":
            escaped = template[cursor:cursor + 2]
            if escaped[:1] in _FORMAT_ESCAPE:
                parts.append(_FORMAT_ESCAPE[escaped[0]])
                cursor += 1
            elif re.fullmatch(r"[\da-fA-F]{2}", escaped):
                parts.append(chr(int(escaped, 16)))
                cursor += 2
            else:
                raise ValueError("Unsupported saved Format Into String escape")
        elif char != "%":
            parts.append(char)
        elif template[cursor:cursor + 1] == "%":
            parts.append("%")
            cursor += 1
        else:
            match = _FORMAT_TOKEN.match(template, cursor - 1)
            if match is None:
                raise ValueError("Unsupported saved Format Into String specifier: " + repr(template[cursor - 1:]))
            position, flags, width, precision, conversion = match.groups()
            index = int(position) - 1 if position else sequential
            sequential += position is None
            positional |= position is not None
            if index < 0 or index >= len(arguments):
                return failure(84, index)
            value = arguments[index]
            if isinstance(value, complex):
                value = value.real
            if conversion == "s":
                if isinstance(value, bool):
                    value = "TRUE" if value else "FALSE"
                if not isinstance(value, str):
                    return failure(81, index)
            elif not isinstance(value, (int, float)):
                return failure(81, index)
            elif conversion != "f" and isinstance(value, float):
                low, high = -(1 << 63), (1 << 63) - 1
                value = high if math.isnan(value) else round(min(high, max(low, value)))
            if conversion in "uxo" and value < 0:
                raise ValueError("Unsigned string formatting needs the saved integer width")
            if conversion == "x":
                conversion = "X"
            parts.append(("%" + flags + width + (precision or "") + conversion) % value)
            cursor = match.end()
    if sequential < len(arguments) and not positional:
        return failure(83, sequential)
    return "".join(parts), error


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


def class_fields(value, owner):
    """Select the declared owning class's private data from an explicit value."""
    if not isinstance(value, dict) or owner not in value:
        raise ValueError("Missing saved class data for " + owner)
    return value[owner]


def extend_class_value(parent, owner, fields):
    value = dict(parent)
    value[owner] = fields
    return value


def replace_class_fields(value, owner, updates):
    fields = class_fields(value, owner)
    result = dict(value)
    result[owner] = replace_fields(fields, updates)
    return result


def cluster_array(value, names):
    return [field(value, i, name) for i, name in enumerate(names)]


def array_cluster(value, names, default):
    return make_cluster([value[i] if i < len(value) else default for i in range(len(names))], names)


def complex_numeric(operation, operands, ranks, encoding, position):
    rank = max(ranks)
    if rank:
        size = min(len(value) for value, depth in zip(operands, ranks) if depth)
        child_ranks = tuple(max(0, depth - 1) for depth in ranks)
        return [complex_numeric(operation, [value[index] if depth else value
                                           for value, depth in zip(operands, ranks)],
                                child_ranks, encoding, position) for index in range(size)]

    from .numeric_semantics import sgl

    if operation == "from_polar":
        radius, angle = operands
        sine, cosine = sine_cosine(angle)
        value = complex(radius * cosine, radius * sine)
    else:
        value = complex(*operands)
    if operation == "conjugate":
        value = value.conjugate()
    elif operation == "components":
        value = value.imag if position else value.real
    elif operation == "polar":
        value = math.atan2(value.imag, value.real) if position else abs(value)
    if encoding == "NumComplex64":
        return complex(sgl(value.real), sgl(value.imag))
    return sgl(value) if encoding == "NumFloat32" else value


def insert_string_set(values, element):
    """Return the prior membership flag and an independently updated set."""
    prior = frozenset(values)
    return element in prior, prior.union((element,))


def concatenate(parts, rank=1, default=None):
    result = []
    for part in parts:
        result.extend(part)
    if rank == 1:
        return result

    sizes = [len(result)] + [0] * (rank - 1)

    def measure(array, depth):
        sizes[depth] = max(sizes[depth], len(array))
        if depth + 1 < rank:
            for child in array:
                measure(child, depth + 1)

    def padded(array, depth):
        if depth + 1 == rank:
            return list(array) + [copy.deepcopy(default) for _ in range(sizes[depth] - len(array))]
        return [padded(array[i] if i < len(array) else (), depth + 1) for i in range(sizes[depth])]

    measure(result, 0)
    return padded(result, 0)


def aggregate_logic(operation, operands, schema):
    complement = operation in ("not", "nand", "nor", "xnor")
    combine = {"and": operator.and_, "or": operator.or_, "xor": operator.xor,
               "nand": operator.and_, "nor": operator.or_, "xnor": operator.xor}.get(operation)

    def evaluate(values, shape):
        kind, detail = shape
        if kind == "array":
            is_array = [isinstance(v, (tuple, list)) and not isinstance(v, Cluster) for v in values]
            length = min(len(v) for v, array in zip(values, is_array) if array)
            return [evaluate([v[i] if array else v for v, array in zip(values, is_array)], detail)
                    for i in range(length)]
        if kind == "cluster":
            return Cluster([evaluate([field(v, i, name) if type(v) not in (bool, int, float) else v
                                       for v in values], child)
                            for i, (name, child) in enumerate(detail)], [name for name, _ in detail])
        if kind == "boolean":
            result = bool(values[0]) if combine is None else combine(bool(values[0]), bool(values[1]))
            return not result if complement else result
        width, signed = detail
        ints = [integer_coerce(v, width, signed) for v in values]
        result = ints[0] if combine is None else combine(*ints)
        return integer_coerce(~result if complement else result, width, signed)

    return evaluate(operands, schema)


_SPREADSHEET_FORMAT = re.compile(r"%[-+ #0]*[0-9]*(?:\.[0-9]+)?([disfFeEgG])")


def array_to_spreadsheet_string(values, format_string, delimiter, rank):
    if not values:
        return ""
    match = _SPREADSHEET_FORMAT.fullmatch(format_string)
    if not match:
        raise ValueError("Unsupported saved spreadsheet format: " + repr(format_string))
    integer_format = match.group(1) in ("d", "i")
    delimiter = delimiter or "\t"
    rows = (values,) if rank == 1 else values
    return "".join(delimiter.join(format_string % (round(value) if integer_format else value)
                                  for value in row) + os.linesep for row in rows)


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
            return high if width == 32 and not signed else 0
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


def scan_decimal_u8(text, prefix, suffix, default):
    """Scan a single literal-delimited %d into a saved U8 argument."""
    if not text.startswith(prefix):
        return default
    match = re.match(r"[ \t\r\n\v\f]*([+-]?)([0-9]+)", text[len(prefix):])
    if match is None or not text.startswith(suffix, len(prefix) + match.end()):
        return default
    digits = match.group(2).lstrip("0") or "0"
    negative = match.group(1) == "-"
    limit = "2147483648" if negative else "2147483647"
    if len(digits) > 10 or (len(digits) == 10 and digits > limit):
        return default
    return 0 if negative else min(int(digits), 255)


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


def insert_columns(matrix, index, parts, zero=0):
    """Insert numeric vectors or matrix blocks along the saved column axis."""
    width = len(matrix[0]) if matrix else 0
    if any(len(row) != width for row in matrix):
        raise ValueError("Column insertion requires a rectangular matrix")
    rows = [list(row) for row in matrix]
    if not 0 <= index <= width:
        return rows
    for value, rank in parts:
        if rank == 1:
            block = [[item] for item in value]
            columns = 1
        else:
            block = value
            columns = len(block[0]) if block else 0
            if any(len(row) != columns for row in block):
                raise ValueError("Column insertion requires a rectangular block")
        if not rows and columns:
            rows = [[zero] * index for _ in block]
        for i, row in enumerate(rows):
            row[index:index] = block[i] if i < len(block) else [zero] * columns
        index += columns
    return rows


def transpose_matrix(matrix):
    if matrix and any(len(row) != len(matrix[0]) for row in matrix):
        raise ValueError("Transpose requires a rectangular matrix")
    return [list(column) for column in zip(*matrix)]


def index_column(value, index):
    return [row[index] for row in value] if value and 0 <= index < min(map(len, value)) else []


def index_cell(value, row, column, default):
    if 0 <= row < len(value) and 0 <= column < len(value[row]):
        return value[row][column]
    return copy.deepcopy(default)


def decimate_lane(values, lane, count):
    if count <= 0 or not 0 <= lane < count:
        raise ValueError("Invalid Decimate 1D Array lane")
    end = len(values) - len(values) % count
    return list(values[lane:end:count])


def interleave_arrays(lanes):
    if not lanes:
        raise ValueError("Interleave 1D Arrays requires at least one input")
    return [value for group in zip(*lanes) for value in group]


def complex_real_divide(value, divisor):
    if divisor:
        return value / divisor
    def divide_part(part):
        if part == 0 or math.isnan(part):
            return math.nan
        return math.copysign(math.inf, part * math.copysign(1, divisor))
    return complex(divide_part(value.real), divide_part(value.imag))


def numeric_exp(value, schema):
    """Apply exp to each saved numeric component, preserving cluster boundaries."""
    if isinstance(schema, (tuple, list)):
        if schema[0] == "array":
            _, rank, child = schema
            element = child if rank == 1 else ("array", rank - 1, child)
            return [numeric_exp(v, element) for v in value]
        names = [name for name, _ in schema[1]]
        return Cluster([numeric_exp(field(value, i, name), child)
                        for i, (name, child) in enumerate(schema[1])], names)
    if schema in ("NumFloat32", "NumFloat64"):
        return numeric_unary("exp", value, schema)
    import cmath
    from .numeric_semantics import sgl

    z = complex(value)
    try:
        result = cmath.exp(z)
    except OverflowError:
        # Compute the components separately: a small sine or cosine can
        # still yield a finite component after the real exponential overflows.
        def component(factor):
            if factor == 0:
                return factor
            magnitude = numeric_unary("exp", z.real + math.log(abs(factor)), "NumFloat64")
            return math.copysign(magnitude, factor)
        result = complex(component(math.cos(z.imag)), component(math.sin(z.imag)))
    except ValueError:
        result = complex(math.nan, math.nan)
    return complex(sgl(result.real), sgl(result.imag)) if schema == "NumComplex64" else result


def numeric_unary(operation, value, encoding):
    if isinstance(value, (list, tuple)):
        return [numeric_unary(operation, item, encoding) for item in value]
    if operation in ("square", "abs") and encoding.startswith(("NumInt", "NumUInt")):
        signed = encoding.startswith("NumInt")
        result = value * value if operation == "square" else abs(value)
        return integer_coerce(result, int(encoding[6 if signed else 7:]), signed)
    value = float(value)
    if operation == "negate":
        result = -value
    elif operation == "square":
        result = value * value
    elif operation == "sqrt":
        result = math.sqrt(value) if value >= 0 else float("nan")
    elif operation == "ceil":
        result = math.copysign(math.ceil(value), value) if math.isfinite(value) else value
    elif operation == "abs":
        result = abs(value)
    elif operation == "log2":
        result = math.log2(value) if value > 0 else -math.inf if value == 0 else math.nan
    elif operation == "log":
        result = math.log(value) if value > 0 else -math.inf if value == 0 else math.nan
    elif operation == "log1p":
        result = math.log1p(value) if value > -1 else -math.inf if value == -1 else math.nan
    elif operation in ("exp", "expm1", "pow10"):
        try:
            if operation == "exp":
                result = math.exp(value)
            elif operation == "expm1":
                result = math.expm1(value)
            else:
                result = math.pow(10.0, value)
        except OverflowError:
            result = math.inf
    elif operation == "to_double":
        return value
    elif operation == "reciprocal":
        result = 1.0 / value if value else math.copysign(float("inf"), value)
    else:
        raise ValueError("Unknown saved unary operation: " + operation)
    if encoding == "NumFloat32":
        from .numeric_semantics import sgl
        return sgl(result)
    return result


def search_array(value, element, start=0):
    return next((position for position in range(max(0, int(start)), len(value))
                 if value[position] == element), -1)


def coerce_shape(value, schema):
    kind, detail = schema
    if kind == "fields":
        return replace_fields(value, [([(i, name)], coerce_shape(field(value, i, name), child))
                                      for i, name, child in detail])
    if kind == "cluster":
        values = []
        for i, entry in enumerate(detail):
            target_name, child = entry[:2]
            source_name = entry[2] if len(entry) == 3 else target_name
            values.append(coerce_shape(field(value, i, source_name), child))
        return Cluster(values, [entry[0] for entry in detail])
    if kind == "array":
        return [coerce_shape(v, detail) for v in value]
    if detail and detail.startswith(("NumInt", "NumUInt")):
        signed = detail.startswith("NumInt")
        return integer_coerce(value, int(detail[6:] if signed else detail[7:]), signed)
    if detail == "NumFloat32":
        from .numeric_semantics import sgl
        return sgl(value)
    if detail == "NumFloat64":
        return float(value)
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


def flatten_string_array_json(value):
    if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) for item in value):
        raise TypeError("Flatten To JSON requires a one-dimensional string array")
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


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
