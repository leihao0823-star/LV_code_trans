"""Shared IR build stage: Parser → Semantic → VI_AST IR (指南 §4 步骤1.2–1.8)."""

from __future__ import annotations

from pathlib import Path

from ..ir import build_ir_from_enriched
from ..ir.extensions.cluster_array import enrich_cluster_array_nodes
from ..parser import PseudocodeParser
from ..sdk import SDKLibrary
from ..semantic import SemanticAnalyzer
from ..ir.nodes import IrModule


def build_module_from_pseudo(
    vi_path: Path,
    pseudo: str,
    subvi_info: str,
    sdk: SDKLibrary,
    *,
    scc_strategy: str = "none",
) -> IrModule:
    parser = PseudocodeParser()
    semantic = SemanticAnalyzer()
    ast = parser.parse(vi_path, pseudo)
    fixes, vreport = semantic.verify_params(ast, sdk)
    var_sem = semantic.trace_variables(ast, sdk)
    enriched = semantic.enrich(ast, fixes, var_sem, sdk, report=vreport)
    module = build_ir_from_enriched(
        enriched,
        vi_path,
        subvi_info,
        sdk,
        pseudo=pseudo,
        scc_strategy=scc_strategy,
    )
    return enrich_cluster_array_nodes(module)
