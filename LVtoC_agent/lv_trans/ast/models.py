"""VI_AST — Parser output per LabVIEW转换工具落地实施指南 §3.2."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class OpKind(str, Enum):
    SUBVI_CALL = "subvi_call"
    POLYMORPHIC_SUBVI_CALL = "polymorphic_subvi_call"
    NAMED_UNBUNDLE = "named_unbundle"
    NAMED_BUNDLE = "named_bundle"
    BUNDLE = "bundle"
    INDEX_ARRAY = "index_array"
    BUILD_ARRAY = "build_array"
    REPLACE_SUBSET = "replace_subset"
    INIT_ARRAY = "init_array"
    SCAN_VALUE = "scan_value"
    MERGE_ERRORS = "merge_errors"
    SELECT = "select"
    TYPE_CAST = "type_cast"
    ARITHMETIC = "arithmetic"
    COMPARISON = "comparison"
    CONSTANT = "constant"
    CONNECT_TO = "connect_to"
    FOR_LOOP = "for_loop"
    CASE = "case"
    ASSIGN = "assign"
    SCAFFOLD = "scaffold"
    RAW = "raw"


@dataclass
class ControlNode:
    ctl_name: str
    label: str = ""
    control_type: str = "Numeric"
    is_indicator: bool = False
    dtype: str = ""
    attrs: dict[str, Any] = field(default_factory=dict)


@dataclass
class OpNode:
    op_kind: OpKind
    source_line: str = ""
    result_vars: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
    attrs: dict[str, Any] = field(default_factory=dict)
    body_ops: list["OpNode"] = field(default_factory=list)
    case_branches: dict[str, list["OpNode"]] = field(default_factory=dict)


@dataclass
class VI_AST:
    vi_path: str
    vi_name: str
    input_controls: list[ControlNode] = field(default_factory=list)
    output_controls: list[ControlNode] = field(default_factory=list)
    operations: list[OpNode] = field(default_factory=list)
    subvi_dependencies: list[str] = field(default_factory=list)
    connector_pane_order: list[str] = field(default_factory=list)

    def all_controls(self) -> list[ControlNode]:
        return self.input_controls + self.output_controls
