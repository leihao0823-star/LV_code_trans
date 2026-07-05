"""Typed LV IR node definitions."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .types import LvType, Terminal


class IrNodeKind(str, Enum):
    MODULE = "module"
    FUNCTION = "function"
    CLASS = "class"
    ASSIGN = "assign"
    CALL = "call"
    RETURN = "return"
    IF = "if"
    WHILE = "while"
    FOR = "for"
    CASE = "case"
    SHIFT_REGISTER = "shift_register"
    FEEDBACK = "feedback"
    DELAY = "delay"
    CLUSTER_BUILD = "cluster_build"
    CLUSTER_UNBUNDLE = "cluster_unbundle"
    ARRAY_BUILD = "array_build"
    ARRAY_INDEX = "array_index"
    UNSUPPORTED_INTRINSIC = "unsupported_intrinsic"
    COMMENT = "comment"
    RAW = "raw"


@dataclass
class TypedIrNode:
    kind: IrNodeKind
    attrs: dict[str, Any] = field(default_factory=dict)
    children: list[TypedIrNode] = field(default_factory=list)
    source_line: str | None = None
    result_type: LvType | None = None
    operand_types: dict[str, LvType] = field(default_factory=dict)
    semantic_name: str | None = None
    description: str | None = None
    confidence: float = 0.0
    algorithm: str | None = None  # PID, Park, Clarke, LookupTable, StateTransition, ...


# Alias for backward compatibility
IrNode = TypedIrNode


@dataclass
class IrModule:
    """Root typed IR unit for one VI."""
    vi_path: str
    vi_name: str
    mode: str
    terminals: list[Terminal] = field(default_factory=list)
    callees: list[str] = field(default_factory=list)
    body: list[TypedIrNode] = field(default_factory=list)
    scc_strategy: str = "none"
    ir_version: int = 2
    semantic_version: int = 0
    domain_terms: list[str] = field(default_factory=list)
    semantic_confidence: float = 0.0
    capability_strategy: str = "standard"
    pseudo_params: list[str] = field(default_factory=list)
    pseudo_source: str = ""
    extraction_source: str = "vi_advisor"
    semantic_bindings: list[Any] = field(default_factory=list)
