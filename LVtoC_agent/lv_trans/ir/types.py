"""LabVIEW type system mapped to IR."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class LvTypeKind(str, Enum):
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
    UNKNOWN = "Unknown"


class TerminalDirection(str, Enum):
    INPUT = "input"
    OUTPUT = "output"
    INPUT_OUTPUT = "input_output"


@dataclass
class LvType:
    kind: LvTypeKind = LvTypeKind.UNKNOWN
    element_type: LvType | None = None
    fields: list[tuple[str, LvType]] = field(default_factory=list)


@dataclass
class Terminal:
    name: str
    direction: TerminalDirection
    lv_type: LvType
    required: bool = True
    default: str | None = None
