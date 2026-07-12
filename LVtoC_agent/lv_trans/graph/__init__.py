"""graph 包公开 API：发现、调用图、依赖/SCC、接口与工程扫描。"""

from .call_graph import CallGraph, parse_call_graph, resolve_callees
from .dependency import (
    build_dependency_graph_from_subvi,
    find_scc_groups,
    flatten_layers,
    scc_strategy_for_vi,
    topological_layers,
)
from .discovery import ViIndex, discover_vis
from .interface_parser import ViInterface, parse_interface
from .project_scanner import GuideDependencyGraph, ProjectScanner, VINode
from .scc_strategy import ClassifiedScc, SccStrategy, classify_scc_group
from .subvi_parser import ParsedSubvi, parse_subvi_info

__all__ = [
    "CallGraph",
    "ClassifiedScc",
    "GuideDependencyGraph",
    "ParsedSubvi",
    "ProjectScanner",
    "SccStrategy",
    "ViIndex",
    "ViInterface",
    "VINode",
    "build_dependency_graph_from_subvi",
    "classify_scc_group",
    "discover_vis",
    "find_scc_groups",
    "flatten_layers",
    "parse_call_graph",
    "parse_interface",
    "parse_subvi_info",
    "resolve_callees",
    "scc_strategy_for_vi",
    "topological_layers",
]
