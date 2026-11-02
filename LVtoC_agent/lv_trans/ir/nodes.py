"""Typed LV IR node definitions."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from collections.abc import Iterable, Iterator
from typing import Any

from .types import LvType, Terminal


class IrNodeKind(str, Enum):
    """IR operation taxonomy — drives codegen dispatch and structure passes."""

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
    INTRINSIC = "intrinsic"
    UNSUPPORTED_INTRINSIC = "unsupported_intrinsic"
    COMMENT = "comment"
    RAW = "raw"  # opaque passthrough until a pass lowers it


@dataclass
class TypedIrNode:
    """Single typed IR statement/expression with optional semantic overlay.

    Attributes:
        kind: Dispatch key for codegen / structure passes.
        attrs: Kind-specific payload (callee, targets, fields, …).
        children: Nested body for control-flow nodes.
        source_line: Original pseudo for debug / RAW fallback.
        result_type / operand_types: Type hints for backends.
        semantic_name / description / confidence / algorithm: AI/rule enrichments.
    """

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


def walk_ir_nodes(nodes: Iterable[TypedIrNode]) -> Iterator[TypedIrNode]:
    """Yield every IR node depth-first, including nested structure branches."""

    for node in nodes:
        yield node
        yield from walk_ir_nodes(node.children)


@dataclass
class IrModule:
    """Root typed IR unit for one VI (registry / codegen input).

    Attributes:
        vi_path / vi_name: Source identity.
        mode: Detected VI pattern (function, state_machine, …).
        terminals: Connector-pane I/O after merge.
        callees: SubVI paths (from AST / call graph, not pseudo scraping).
        body: Flattened or structured IR statements.
        scc_strategy: Cycle-handling tag from dependency layer.
        ir_version / semantic_version: Schema / enrichment epochs for stale checks.
        domain_terms / semantic_confidence / capability_strategy: Pipeline routing.
        pseudo_params / pseudo_source: Signature/debug aids; omitted from ir_hash payload.
        extraction_source: Provenance (e.g. vi_advisor).
        semantic_bindings: Optional overlay objects (not part of hash dict).
    """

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
    interface_status: str = "missing"
    interface_diagnostics: list[str] = field(default_factory=list)
    output_slots: dict[str, int] = field(default_factory=dict)
    panel_terminals: list[Terminal] = field(default_factory=list)
    control_bindings: dict[str, str] = field(default_factory=dict)
    dataflow_status: str = "not_verified"
    dataflow_diagnostics: list[dict[str, str]] = field(default_factory=list)
    execution_outputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    panel_defaults: dict[str, Any] = field(default_factory=dict)


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
