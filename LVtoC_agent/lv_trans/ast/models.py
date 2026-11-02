"""VI_AST — Parser 输出（落地实施指南 §3.2）。

伪代码解析结果；语义层 / IR 构建以此为输入，而非直接吃原文行。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class OpKind(str, Enum):
    """框图操作分类；RAW/SCAFFOLD 表示尚未结构化的残余。"""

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
    CONNECT_TO = "connect_to"  # 接线到控件端子，驱动输出绑定
    FOR_LOOP = "for_loop"
    WHILE_LOOP = "while_loop"
    CASE = "case"
    ADVISOR_GRAPH_CYCLE = "advisor_graph_cycle"
    ASSIGN = "assign"
    SCAFFOLD = "scaffold"  # viscript 脚手架行，通常 codegen 跳过
    RAW = "raw"  # 未识别行，保留原文便于排错


@dataclass
class ControlNode:
    """前面板控件；is_indicator 区分输入/输出端子。"""

    ctl_name: str  # ctl_* 标识
    label: str = ""  # 人类可读标签 → 生成参数名
    control_type: str = "Numeric"  # Numeric|String|Boolean|Cluster|Ring|Array
    is_indicator: bool = False  # True=输出指示器
    dtype: str = ""  # 伪代码 dtype= 提示
    attrs: dict[str, Any] = field(default_factory=dict)


@dataclass
class OpNode:
    """单条（或一块结构）操作；嵌套结构用 body_ops / case_branches。"""

    op_kind: OpKind
    source_line: str = ""  # 原始伪代码行，便于追溯
    result_vars: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
    attrs: dict[str, Any] = field(default_factory=dict)
    body_ops: list["OpNode"] = field(default_factory=list)  # For/While 等循环体
    case_branches: dict[str, list["OpNode"]] = field(default_factory=dict)  # Case 分支


@dataclass
class VI_AST:
    """单 VI 的控件 + 操作图；connector_pane_order 决定签名参数序。"""

    vi_path: str
    vi_name: str
    input_controls: list[ControlNode] = field(default_factory=list)
    output_controls: list[ControlNode] = field(default_factory=list)
    operations: list[OpNode] = field(default_factory=list)
    subvi_dependencies: list[str] = field(default_factory=list)
    connector_pane_order: list[str] = field(default_factory=list)

    def all_controls(self) -> list[ControlNode]:
        return self.input_controls + self.output_controls


_PURE_FACT_TYPES = (ControlNode, OpKind, OpNode, VI_AST)


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
