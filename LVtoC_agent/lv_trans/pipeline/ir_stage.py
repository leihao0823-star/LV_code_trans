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
    facts_access=None,
) -> IrModule:
    from ..ir.source_ledger import active_profile, check_frontend
    if active_profile() is not None:
        check_frontend(pseudo)
        return _producer_native_build_module_from_pseudo(vi_path, pseudo, subvi_info, sdk,
                                                        scc_strategy=scc_strategy, facts_access=facts_access)
    from ..application.materials import _producer_call, _producer_locator
    return _producer_call('batch.ir',
        lambda: _producer_native_build_module_from_pseudo(vi_path, pseudo, subvi_info, sdk, scc_strategy=scc_strategy, facts_access=facts_access),
        lambda: dict(vi_path=_producer_locator(vi_path), pseudo=pseudo, subvi_info=subvi_info, sdk=sdk, scc_strategy=scc_strategy),
        lambda value: dict(result=value, sdk_after=sdk),
    )


def _producer_native_build_module_from_pseudo(
    vi_path: Path,
    pseudo: str,
    subvi_info: str,
    sdk: SDKLibrary,
    *,
    scc_strategy: str = "none",
    facts_access=None,
) -> IrModule:
    """
    Shared IR stage: Parser → Semantic → IR → cluster/array enrich.

    1. PseudocodeParser → VI_AST
    2. SemanticAnalyzer verify/trace/enrich（参数对齐 + 变量语义）
    3. build_ir_from_enriched → Typed IrModule
    4. enrich_cluster_array_nodes — 补齐 cluster/array 节点细节供 codegen
    """
    from ..ir.source_ledger import check_frontend
    check_frontend(pseudo)
    parser = PseudocodeParser()
    semantic = SemanticAnalyzer()
    ast = (parser.parse(vi_path, pseudo) if facts_access is None
           else facts_access.parse(parser, vi_path, pseudo))
    fixes, vreport = semantic.verify_params(ast, sdk)
    var_sem = semantic.trace_variables(ast, sdk)
    enriched = semantic.enrich(ast, fixes, var_sem, sdk, report=vreport)
    return build_module_from_enriched(
        enriched, vi_path, subvi_info, sdk, pseudo=pseudo, scc_strategy=scc_strategy,
        **({'facts_access': facts_access}
           if build_module_from_enriched is _NATIVE_BUILD_FROM_ENRICHED else {}),
    )


def build_module_from_enriched(
    enriched: EnrichedVI_AST,
    vi_path: Path,
    subvi_info: str,
    sdk: SDKLibrary,
    *,
    pseudo: str = "",
    scc_strategy: str = "none",
    facts_access=None,
) -> IrModule:
    """Lower already prepared input; only the finite pure substage may reuse facts."""
    from ..ir.source_ledger import active_profile, bind_module, check_frontend
    check_frontend(pseudo)
    if facts_access is None:
        module = _lower_module(enriched, vi_path, subvi_info, sdk,
                               pseudo=pseudo, scc_strategy=scc_strategy)
    else:
        module = facts_access.lower_ir(_lower_module, enriched, vi_path, subvi_info, sdk,
                                      pseudo=pseudo, scc_strategy=scc_strategy)
    return bind_module(module, pseudo)


def _lower_module(enriched, vi_path, subvi_info, sdk, *, pseudo="", scc_strategy="none"):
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


_NATIVE_BUILD_MODULE = build_module_from_pseudo

_NATIVE_BUILD_FROM_ENRICHED = build_module_from_enriched
_NATIVE_LOWER_MODULE = _lower_module

from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
