"""LabVIEW type system mapped to IR."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

C_VALUE_ABI = "lv-typed-values-v1"


class LvTypeKind(str, Enum):
    """LabVIEW scalar / aggregate kinds used across interface, IR, and codegen."""

    DBL = "DBL"
    I32 = "I32"
    I64 = "I64"
    U32 = "U32"
    BOOLEAN = "Boolean"
    STRING = "String"
    ARRAY = "Array"
    CLUSTER = "Cluster"
    VARIANT = "Variant"
    PATH = "Path"
    ENUM = "Enum"
    TIMESTAMP = "Timestamp"
    WAVEFORM = "Waveform"
    UNKNOWN = "Unknown"


class TerminalDirection(str, Enum):
    """Connector-pane direction; INPUT_OUTPUT kept for true bidirectional pins."""

    INPUT = "input"
    OUTPUT = "output"
    INPUT_OUTPUT = "input_output"


@dataclass
class LvType:
    """Recursive LV type: ARRAY nests ``element_type``; CLUSTER uses ``fields``."""

    kind: LvTypeKind = LvTypeKind.UNKNOWN
    element_type: LvType | None = None
    fields: list[tuple[str, LvType]] = field(default_factory=list)
    rank: int | None = None
    shape: list[int | None] = field(default_factory=list)
    numeric_format: dict = field(default_factory=dict)


@dataclass
class Terminal:
    """One connector-pane pin (name + direction + type) for signatures and merge."""

    name: str
    direction: TerminalDirection
    lv_type: LvType
    required: bool = True
    default: str | None = None


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
