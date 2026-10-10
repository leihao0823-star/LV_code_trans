"""Shared IR build stage: Parser → Semantic → VI_AST IR (指南 §4 步骤1.2–1.8)."""

from __future__ import annotations

from pathlib import Path

from ..ir import build_ir_from_enriched
from ..ir.control_flow_pass import canonicalize_module_control_flow
from ..ir.dataflow import lower_module_dataflow
from ..ir.extensions.cluster_array import enrich_cluster_array_nodes
from ..parser import PseudocodeParser
from ..sdk import SDKLibrary
from ..semantic import SemanticAnalyzer
from ..semantic.enrich import EnrichedVI_AST
from ..ir.nodes import IrModule


def build_module_from_pseudo(
    vi_path: Path,
    pseudo: str,
    subvi_info: str,
    sdk: SDKLibrary,
    *,
    scc_strategy: str = "none",
) -> IrModule:
    """
    Shared IR stage: Parser → Semantic → IR → cluster/array enrich.

    1. PseudocodeParser → VI_AST
    2. SemanticAnalyzer verify/trace/enrich（参数对齐 + 变量语义）
    3. build_ir_from_enriched → Typed IrModule
    4. enrich_cluster_array_nodes — 补齐 cluster/array 节点细节供 codegen
    """
    parser = PseudocodeParser()
    semantic = SemanticAnalyzer()
    ast = parser.parse(vi_path, pseudo)
    fixes, vreport = semantic.verify_params(ast, sdk)
    var_sem = semantic.trace_variables(ast, sdk)
    enriched = semantic.enrich(ast, fixes, var_sem, sdk, report=vreport)
    return build_module_from_enriched(
        enriched, vi_path, subvi_info, sdk, pseudo=pseudo, scc_strategy=scc_strategy,
    )


def build_module_from_enriched(
    enriched: EnrichedVI_AST,
    vi_path: Path,
    subvi_info: str,
    sdk: SDKLibrary,
    *,
    pseudo: str = "",
    scc_strategy: str = "none",
) -> IrModule:
    """Lower an already prepared AST without repeating frontend side effects."""
    module = build_ir_from_enriched(
        enriched,
        vi_path,
        subvi_info,
        sdk,
        pseudo=pseudo,
        scc_strategy=scc_strategy,
    )
    module = enrich_cluster_array_nodes(module)
    module = canonicalize_module_control_flow(module)
    if module.interface_status == "declared":
        module = lower_module_dataflow(module, sdk)
    return module
