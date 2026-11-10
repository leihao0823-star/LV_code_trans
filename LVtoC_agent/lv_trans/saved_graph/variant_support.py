"""Decode the verified LabVIEW 2020 native numeric, array and cluster Variants."""

from dataclasses import dataclass
from struct import Struct
from typing import NamedTuple, Optional, Tuple


class NativeVariant(NamedTuple):
    type_name: str
    value: object
    version: int
    type_descriptors: Tuple[bytes, ...]
    remainder: bytes
    schema: tuple


_U8 = Struct(">B")
_U16 = Struct(">H")
_U32 = Struct(">I")
_I32 = Struct(">i")
_LABVIEW_2020 = 0x20008000
_TD_ARRAY = 0x40
_TD_CLUSTER = 0x50
_TD_TYPEDEF = 0xF1
_HAS_LABEL = 0x40
_DYNAMIC_EXTENT = 0xFFFFFFFF
_MAX_DEPTH = 64
_PRIMITIVES = {
    0x02: ("NumInt16", "I16", Struct(">h")),
    0x03: ("NumInt32", "I32", _I32),
    0x05: ("NumUInt8", "U8", _U8),
    0x06: ("NumUInt16", "U16", _U16),
    0x07: ("NumUInt32", "U32", _U32),
    0x09: ("NumFloat32", "SGL", Struct(">f")),
    0x21: ("Boolean", "Boolean", _U8),
}


class _Reader:
    def __init__(self, data: bytes):
        self.data = data
        self.position = 0

    @property
    def remaining(self):
        return len(self.data) - self.position

    def take(self, size: int) -> bytes:
        if size < 0 or size > self.remaining:
            raise ValueError("truncated LabVIEW Variant")
        start = self.position
        self.position += size
        return self.data[start:self.position]

    def number(self, format_: Struct):
        return format_.unpack(self.take(format_.size))[0]

    def compact_u32(self) -> int:
        high = self.number(_U16)
        if high & 0x8000:
            return ((high & 0x7FFF) << 16) | self.number(_U16)
        return high

    def descriptor(self, *, typedef_inner=False) -> bytes:
        start = self.position
        size = self.compact_u32()
        # A native typedef child counts four enclosing bytes in its stored size.
        envelope_size = 4 if typedef_inner else 0
        body = self.take(size - (self.position - start) - envelope_size)
        if len(body) < 2:
            raise ValueError("invalid LabVIEW Variant descriptor")
        return body


@dataclass(frozen=True)
class _Layout:
    code: int
    label: Optional[str]
    minimum_size: int
    children: tuple = ()
    extent: int = _DYNAMIC_EXTENT

    def schema(self):
        if self.code == _TD_ARRAY:
            return "array", self.label, 1, self.children[0].schema()
        if self.code == _TD_CLUSTER:
            return "cluster", self.label, tuple(child.schema() for child in self.children)
        return "primitive", self.label, _PRIMITIVES[self.code][0]

    def type_name(self):
        if self.code == _TD_ARRAY:
            return self.children[0].type_name() + "[]"
        if self.code == _TD_CLUSTER:
            return "Cluster"
        return _PRIMITIVES[self.code][1]

    def read(self, reader):
        if self.code == _TD_ARRAY:
            length = reader.number(_I32)
            if length < 0 or self.extent not in (_DYNAMIC_EXTENT, length):
                raise ValueError("invalid LabVIEW Variant array length")
            element, = self.children
            if length > reader.remaining // element.minimum_size:
                raise ValueError("truncated LabVIEW Variant array")
            return [element.read(reader) for _ in range(length)]
        if self.code == _TD_CLUSTER:
            return [child.read(reader) for child in self.children]
        value = reader.number(_PRIMITIVES[self.code][2])
        if self.code == 0x21:
            if value not in (0, 1):
                raise ValueError("invalid LabVIEW Boolean")
            return bool(value)
        return value


def _label(reader, flags):
    if flags not in (0, _HAS_LABEL):
        raise NotImplementedError(f"unsupported LabVIEW descriptor flags 0x{flags:02x}")
    label = None
    if flags & _HAS_LABEL:
        label = reader.take(reader.number(_U8)).decode("ascii")
    if reader.take(reader.remaining) not in (b"", b"\x00"):
        raise ValueError("invalid LabVIEW Variant descriptor tail")
    return label


def _resolve_layout(bodies, root):
    resolved = {}
    active = set()

    def by_index(index, depth):
        if index >= len(bodies) or index in active:
            raise ValueError("invalid or cyclic LabVIEW Variant descriptor reference")
        if depth > _MAX_DEPTH:
            raise ValueError("LabVIEW Variant descriptor nesting is too deep")
        if index in resolved:
            return resolved[index]
        active.add(index)
        try:
            result = parse(bodies[index], depth)
            resolved[index] = result
            return result
        finally:
            active.remove(index)

    def parse(body, depth):
        if depth > _MAX_DEPTH:
            raise ValueError("LabVIEW Variant descriptor nesting is too deep")
        flags, code = body[:2]
        reader = _Reader(body[2:])
        if code == _TD_TYPEDEF:
            if flags:
                raise NotImplementedError("unsupported LabVIEW typedef flags")
            reader.number(_U32)
            components = reader.number(_U32)
            if components > reader.remaining:
                raise ValueError("invalid LabVIEW Variant typedef path")
            for _ in range(components):
                reader.take(reader.number(_U8))
            layout = parse(reader.descriptor(typedef_inner=True), depth + 1)
            if reader.take(reader.remaining) not in (b"", b"\x00"):
                raise ValueError("invalid LabVIEW Variant typedef descriptor tail")
            return layout
        if code == _TD_ARRAY:
            if reader.number(_U16) != 1:
                raise NotImplementedError("only one-dimensional LabVIEW Variant array descriptors are supported")
            extent = reader.number(_U32)
            element = by_index(reader.compact_u32(), depth + 1)
            return _Layout(code, _label(reader, flags), 4, (element,), extent)
        if code == _TD_CLUSTER:
            count = reader.compact_u32()
            if not 1 <= count <= reader.remaining // _U16.size:
                raise ValueError("invalid LabVIEW Variant cluster field count")
            children = tuple(by_index(reader.compact_u32(), depth + 1) for _ in range(count))
            return _Layout(code, _label(reader, flags), sum(x.minimum_size for x in children), children)
        if code in _PRIMITIVES:
            if code != 0x21 and reader.number(_U8) != 0:
                raise NotImplementedError("unsupported LabVIEW numeric descriptor options")
            return _Layout(code, _label(reader, flags), _PRIMITIVES[code][2].size)
        raise NotImplementedError(f"unsupported LabVIEW Variant descriptor 0x{code:02x}")

    return by_index(root, 0)


def unflatten_native_variant(serialized) -> Optional[NativeVariant]:
    data = bytes(serialized)
    if not data:
        return None
    reader = _Reader(data)
    version = reader.number(_U32)
    if version != _LABVIEW_2020:
        raise NotImplementedError(f"unsupported LabVIEW Variant version 0x{version:08x}")
    count = reader.number(_U32)
    if not 1 <= count <= (len(data) - 8) // 4:
        raise ValueError("invalid LabVIEW Variant descriptor count")
    descriptors = []
    bodies = []
    for _ in range(count):
        start = reader.position
        bodies.append(reader.descriptor())
        descriptors.append(data[start:reader.position])

    if reader.compact_u32() != 1:
        raise NotImplementedError("unsupported LabVIEW Variant value marker")
    layout = _resolve_layout(bodies, reader.compact_u32())
    value = layout.read(reader)
    if reader.number(_U32) != 0:
        raise NotImplementedError("LabVIEW Variant attributes are unsupported")
    return NativeVariant(layout.type_name(), value, version, tuple(descriptors),
                         data[reader.position:], layout.schema())
