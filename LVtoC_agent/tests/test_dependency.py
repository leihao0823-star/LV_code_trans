"""Unit tests for dependency graph + SCC strategy."""

from __future__ import annotations

from pathlib import Path

from lv_trans.graph import (
    build_dependency_graph_from_subvi,
    find_scc_groups,
    flatten_layers,
    parse_call_graph,
    resolve_callees,
    topological_layers,
    ViIndex,
)
from lv_trans.graph.scc_strategy import SccStrategy
from lv_trans.types import normalize_key


def _index(root: Path, names: list[str]) -> ViIndex:
    idx = ViIndex(root=root)
    for name in names:
        p = (root / name).resolve()
        key = str(p).lower()
        idx.by_path[key] = p
        idx.by_name_key[normalize_key(p.stem)] = p
    return idx


def test_subvi_info_deps_leaf_first(tmp_path):
    root = tmp_path
    idx = _index(root, ["leaf.vi", "caller.vi"])
    leaf_key = str((root / "leaf.vi").resolve()).lower()
    caller_key = str((root / "caller.vi").resolve()).lower()
    subvi = {
        leaf_key: "Input: x (DBL)",
        caller_key: f"SubVI: {root / 'leaf.vi'}",
    }
    graph = build_dependency_graph_from_subvi(idx, subvi)
    groups = find_scc_groups(graph, idx)
    order = flatten_layers(topological_layers(graph, idx, groups))
    assert order[0].name == "leaf.vi"
    assert order[1].name == "caller.vi"


def test_scc_cycle_classified_not_merged(tmp_path):
    root = tmp_path
    idx = _index(root, ["A.vi", "B.vi"])
    a_key = str((root / "A.vi").resolve()).lower()
    b_key = str((root / "B.vi").resolve()).lower()
    subvi = {a_key: f"SubVI: {root / 'B.vi'}", b_key: f"SubVI: {root / 'A.vi'}"}
    graph = build_dependency_graph_from_subvi(idx, subvi)
    groups = find_scc_groups(graph, idx)
    assert len(groups) == 1
    assert len(groups[0].vi_paths) == 2
    assert groups[0].strategy in (SccStrategy.FORWARD_DECL, SccStrategy.CLASS)


def test_call_graph_resolve(tmp_path):
    root = tmp_path
    idx = _index(root, ["leaf.vi"])
    cg = parse_call_graph(f"SubVI: {root / 'leaf.vi'}")
    deps = resolve_callees(cg, idx, root / "caller.vi")
    assert len(deps) == 1
