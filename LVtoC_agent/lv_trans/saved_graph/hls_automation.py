"""Windows x64 Automation adapter for the isolated IOExpansion packed HLS call."""

import ctypes as C
import re
from contextlib import contextmanager
from itertools import product
from struct import pack

import pythoncom as pc

from .variant_support import NativeVariant


class Variant(C.Structure):
    _fields_ = [("vt", C.c_ushort), ("_reserved", C.c_ushort * 3),
                ("data", C.c_void_p), ("_record", C.c_void_p)]


if C.sizeof(Variant) != 24:
    raise RuntimeError("Packed HLS Automation requires a Windows x64 process")
ole = C.WinDLL("oleaut32")
ole.SafeArrayCreateVector.argtypes = (C.c_ushort, C.c_long, C.c_ulong)
ole.SafeArrayCreateVector.restype = C.c_void_p
ole.SafeArrayPutElement.argtypes = (C.c_void_p, C.POINTER(C.c_long), C.c_void_p)
ole.SafeArrayGetElement.argtypes = (C.c_void_p, C.POINTER(C.c_long), C.c_void_p)
ole.SafeArrayGetLBound.argtypes = (C.c_void_p, C.c_uint, C.POINTER(C.c_long))
ole.SafeArrayGetUBound.argtypes = ole.SafeArrayGetLBound.argtypes
ole.SafeArrayGetDim.argtypes = (C.c_void_p,)
ole.SafeArrayGetDim.restype = C.c_uint
ole.VariantClear.argtypes = (C.POINTER(Variant),)
ole.SysFreeString.argtypes = (C.c_void_p,)
ole.SysFreeString.restype = None


class Params(C.Structure):
    _fields_ = [
        ("args", C.POINTER(Variant)), ("ids", C.POINTER(C.c_long)),
        ("count", C.c_uint), ("named_count", C.c_uint),
    ]


class ExcepInfo(C.Structure):
    _fields_ = [
        ("code", C.c_ushort), ("reserved", C.c_ushort),
        ("source", C.c_void_p), ("description", C.c_void_p), ("help_file", C.c_void_p),
        ("help_context", C.c_ulong), ("reserved_ptr", C.c_void_p),
        ("deferred_fill_in", C.c_void_p), ("scode", C.c_long),
    ]


def invoke_dispatch(vi, name, params):
    dispatch = vi._oleobj_
    pointer = re.search(r"with obj at (0x[0-9A-Fa-f]+)", repr(dispatch))
    if pointer is None:
        raise RuntimeError("unsupported pywin32 IDispatch representation")
    address = int(pointer[1], 16)
    table = C.cast(address, C.POINTER(C.POINTER(C.c_void_p))).contents
    invoke = C.WINFUNCTYPE(
        C.c_long, C.c_void_p, C.c_long, C.c_void_p, C.c_ulong, C.c_ushort,
        C.POINTER(Params), C.POINTER(Variant), C.POINTER(ExcepInfo), C.POINTER(C.c_uint)
    )(table[6])
    ordered = (Variant * len(params))(*reversed(params))
    info = Params(ordered, None, len(params), 0)
    returned = Variant()
    exception = ExcepInfo()
    argument_error = C.c_uint()
    hr = invoke(address, dispatch.GetIDsOfNames(name), (C.c_ubyte * 16)(), 0x409, 1,
                C.byref(info), C.byref(returned), C.byref(exception), C.byref(argument_error))
    try:
        if hr < 0:
            detail = C.wstring_at(exception.description) if exception.description else ""
            ole.VariantClear(C.byref(returned))
            raise OSError(f"IDispatch.{name} failed with 0x{hr & 0xffffffff:08x}: {detail}")
        return returned
    finally:
        for string in (exception.source, exception.description, exception.help_file):
            if string:
                ole.SysFreeString(string)


def child(value, index):
    if value.vt != pc.VT_ARRAY | pc.VT_VARIANT:
        raise ValueError("expected an array of Automation VARIANTs")
    item = Variant()
    hr = ole.SafeArrayGetElement(value.data, C.byref(C.c_long(index)), C.byref(item))
    _checked(hr, "SafeArrayGetElement")
    return item


def bounds(value, dimension):
    low = C.c_long()
    high = C.c_long()
    _checked(ole.SafeArrayGetLBound(value.data, dimension, C.byref(low)), "SafeArrayGetLBound")
    _checked(ole.SafeArrayGetUBound(value.data, dimension, C.byref(high)), "SafeArrayGetUBound")
    return range(low.value, high.value + 1)


class SafeArrayBound(C.Structure):
    _fields_ = [("size", C.c_ulong), ("lower", C.c_long)]


ole.SafeArrayCreate.argtypes = (C.c_ushort, C.c_uint, C.POINTER(SafeArrayBound))
ole.SafeArrayCreate.restype = C.c_void_p
ole.SysAllocStringLen.argtypes = (C.c_wchar_p, C.c_uint)
ole.SysAllocStringLen.restype = C.c_void_p
ole.SysStringLen.argtypes = (C.c_void_p,)
ole.SysStringLen.restype = C.c_uint

SCALARS = {
    "NumInt16": (pc.VT_I2, C.c_int16, "h"),
    "NumInt32": (pc.VT_I4, C.c_int32, "i"),
    "NumUInt8": (pc.VT_UI1, C.c_uint8, "B"),
    "NumUInt16": (pc.VT_UI2, C.c_uint16, "H"),
    "NumUInt32": (pc.VT_UI4, C.c_uint32, "I"),
    "NumFloat32": (pc.VT_R4, C.c_float, "f"),
    "NumFloat64": (pc.VT_R8, C.c_double, "d"),
    "Boolean": (pc.VT_BOOL, C.c_short, "h"),
    "String": (pc.VT_BSTR, C.c_void_p, None),
}
BY_VT = {vt: (ctype, format_) for vt, ctype, format_ in SCALARS.values()}


def _checked(hr, operation):
    if hr != 0:
        raise OSError(f"{operation} failed with 0x{hr & 0xffffffff:08x}")


def _bstr(text):
    ptr = ole.SysAllocStringLen(text, len(text.encode("utf-16-le", "surrogatepass")) // 2)
    if not ptr:
        raise MemoryError("SysAllocStringLen")
    return ptr


def _make_scalar(name, value):
    vt, _, format_ = SCALARS[name]
    if vt == pc.VT_BSTR:
        return Variant(vt, data=_bstr(value))
    if vt == pc.VT_BOOL:
        if type(value) is not bool:
            raise TypeError("LabVIEW Boolean requires a Boolean value")
        value = -1 if value else 0
    bits = int.from_bytes(pack("<" + format_, value), "little")
    return Variant(vt, data=bits)


def _make_array(vt, lengths, entries):
    if len(lengths) == 1:
        pointer = ole.SafeArrayCreateVector(vt, 0, lengths[0])
    else:
        spec = (SafeArrayBound * len(lengths))(*(SafeArrayBound(n, 0) for n in lengths))
        pointer = ole.SafeArrayCreate(vt, len(lengths), spec)
    if not pointer:
        raise MemoryError("SafeArray allocation failed")
    result = Variant(pc.VT_ARRAY | vt, data=pointer)
    try:
        actual = tuple(len(bounds(result, dim)) for dim in range(1, len(lengths) + 1))
        if actual != lengths:
            raise ValueError(("SAFEARRAY bounds", lengths, actual))
        for index, entry in entries:
            indices = (C.c_long * len(index))(*index)
            try:
                if vt == pc.VT_VARIANT:
                    pointer_to_entry = C.byref(entry)
                elif vt == pc.VT_BSTR:
                    pointer_to_entry = entry.data
                else:
                    # VARIANT's scalar union starts at the data field.
                    pointer_to_entry = C.byref(entry, Variant.data.offset)
                _checked(ole.SafeArrayPutElement(pointer, indices, pointer_to_entry), "SafeArrayPutElement")
            finally:
                ole.VariantClear(C.byref(entry))
        return result
    except BaseException:
        ole.VariantClear(C.byref(result))
        raise


def _variant_layout(schema):
    kind, _, *details = schema
    if kind == "cluster":
        return kind, [(field[1], _variant_layout(field)) for field in details[0]]
    if kind == "array":
        rank, element = details
        return kind, rank, _variant_layout(element)
    return kind, details[0]


def _cluster_values(value, fields, field_key):
    if isinstance(value, (tuple, list)):
        return value
    if isinstance(value, dict):
        return [value[name] for name, _ in fields]
    return [getattr(value, field_key(name)) for name, _ in fields]


def _encode(value, layout, field_key):
    kind = layout[0]
    if kind == "cluster":
        fields = layout[1]
        values = _cluster_values(value, fields, field_key)
        if len(values) != len(fields):
            raise ValueError("Automation cluster field count")
        entries = (((i,), _encode(x, shape, field_key))
                   for i, (x, (_, shape)) in enumerate(zip(values, fields)))
        return _make_array(pc.VT_VARIANT, (len(fields),), entries)
    if kind == "array":
        rank, element = layout[1:]
        scalar = SCALARS.get(element[1]) if element[0] == "primitive" else None
        vt = scalar[0] if scalar is not None else pc.VT_VARIANT
        if rank == 1:
            entries = (((i,), _encode(x, element, field_key)) for i, x in enumerate(value))
            return _make_array(vt, (len(value),), entries)
        if rank == 2:
            columns = len(value[0]) if value else 0
            if any(len(row) != columns for row in value):
                raise ValueError("Automation matrix is ragged")
            entries = (((i, j), _encode(x, element, field_key))
                       for i, row in enumerate(value) for j, x in enumerate(row))
            return _make_array(vt, (len(value), columns), entries)
        raise NotImplementedError(f"Automation rank {rank}")
    name = layout[1]
    if name == "LVVariant":
        if value is None:
            return Variant(pc.VT_EMPTY)
        if not isinstance(value, NativeVariant):
            raise TypeError("Automation requires the decoded NativeVariant schema")
        return _encode(value.value, _variant_layout(value.schema), field_key)
    return _make_scalar(name, value)


@contextmanager
def encoded_system_info(value, layout, field_key):
    encoded = _encode(value, layout, field_key)
    try:
        yield encoded
    finally:
        ole.VariantClear(C.byref(encoded))


def automation_tree(value):
    """Read a typed Automation tree for diagnostics before and after marshalling."""
    vt = value.vt
    if vt == pc.VT_EMPTY:
        return [vt, None]
    if not vt & pc.VT_ARRAY:
        return [vt, _read_scalar(vt, C.addressof(value) + Variant.data.offset)]
    base = vt & ~pc.VT_ARRAY
    rank = ole.SafeArrayGetDim(value.data)
    dimensions = [bounds(value, d) for d in range(1, rank + 1)]
    result = []
    for index in product(*dimensions):
        indices = (C.c_long * rank)(*index)
        if base == pc.VT_VARIANT:
            cell = Variant()
            _checked(ole.SafeArrayGetElement(value.data, indices, C.byref(cell)), "SafeArrayGetElement")
            try:
                result.append(automation_tree(cell))
            finally:
                ole.VariantClear(C.byref(cell))
        else:
            ctype, _ = BY_VT[base]
            cell = ctype()
            _checked(ole.SafeArrayGetElement(value.data, indices, C.byref(cell)), "SafeArrayGetElement")
            try:
                result.append(_read_scalar(base, C.addressof(cell)))
            finally:
                if base == pc.VT_BSTR:
                    ole.SysFreeString(cell)
    return [vt, [[d.start, len(d)] for d in dimensions], result]


def _read_scalar(vt, address):
    ctype, format_ = BY_VT[vt]
    value = ctype.from_address(address).value
    if vt == pc.VT_BSTR:
        return C.wstring_at(value, ole.SysStringLen(value)) if value else ""
    if vt in (pc.VT_R4, pc.VT_R8):
        return pack("<" + format_, value).hex()
    return value


def call_hls_with_parameter(vi, parameter):
    """Run the real packed VI through its connector pane using this parameter."""
    labels = ("System Info", "Ameter idx", "Vmeter idx")
    names = _make_array(pc.VT_BSTR, (len(labels),),
                        (((i,), _make_scalar("String", label)) for i, label in enumerate(labels)))
    try:
        params = _make_array(pc.VT_VARIANT, (len(labels),), ())
        try:
            _checked(ole.SafeArrayPutElement(params.data, C.byref(C.c_long(0)), C.byref(parameter)),
                     "binding candidate System Info")
            args = [Variant(pc.VT_BYREF | pc.VT_VARIANT, data=C.addressof(x)) for x in (names, params)]
            returned = invoke_dispatch(vi, "Call", args)
            ole.VariantClear(C.byref(returned))
            return {slot: _output_indices(params, i) for i, slot in enumerate((1, 3), start=1)}
        finally:
            ole.VariantClear(C.byref(params))
    finally:
        ole.VariantClear(C.byref(names))


def _output_indices(params, index):
    cell = child(params, index)
    try:
        tree = automation_tree(cell)
        if tree[0] != pc.VT_ARRAY | pc.VT_VARIANT or len(tree[1]) != 1:
            raise ValueError("packed HLS returned an unexpected index array type")
        indices = []
        for cluster in tree[2]:
            if (cluster[0] != pc.VT_ARRAY | pc.VT_VARIANT or cluster[1] != [[0, 2]] or
                    any(item[0] != pc.VT_I4 for item in cluster[2])):
                raise ValueError("packed HLS returned an unexpected index element type")
            indices.append([item[1] for item in cluster[2]])
        return indices
    finally:
        ole.VariantClear(C.byref(cell))
