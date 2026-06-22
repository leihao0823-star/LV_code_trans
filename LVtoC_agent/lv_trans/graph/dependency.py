"""Call graph from subvi_info + SCC detect/classify (no module merging)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from .call_graph import parse_call_graph, resolve_callees
from .discovery import ViIndex
from .scc_strategy import ClassifiedScc, classify_scc_group


@dataclass
class DependencyGraph:
    edges: dict[str, list[str]] = field(default_factory=dict)

    def callees_of(self, caller_key: str) -> list[str]:
        return self.edges.get(caller_key, [])


def build_dependency_graph_from_subvi(
    index: ViIndex,
    subvi_by_path: dict[str, str],
) -> DependencyGraph:
    graph = DependencyGraph()
    for path_key, vi_path in index.by_path.items():
        cg = parse_call_graph(subvi_by_path.get(path_key, ""))
        deps = resolve_callees(cg, index, vi_path)
        graph.edges[path_key] = [str(d).lower() for d in deps if str(d).lower() in index.by_path]
    return graph


def find_scc_groups(
    graph: DependencyGraph,
    index: ViIndex,
    pseudo_by_path: dict[str, str] | None = None,
) -> list[ClassifiedScc]:
    """Tarjan SCC + classify_scc strategy (each VI stays separate)."""
    nodes = list(index.by_path.keys())
    adj: dict[str, list[str]] = {n: graph.callees_of(n) for n in nodes}
    stack: list[str] = []
    on_stack: set[str] = set()
    index_num = 0
    num: dict[str, int] = {}
    low: dict[str, int] = {}
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index_num
        num[v] = index_num
        low[v] = index_num
        index_num += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, []):
            if w not in index.by_path:
                continue
            if w not in num:
                strongconnect(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], num[w])
        if low[v] == num[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(comp)

    for n in sorted(nodes):
        if n not in num:
            strongconnect(n)

    pseudo_by_stem: dict[str, str] = {}
    if pseudo_by_path:
        for k, text in pseudo_by_path.items():
            if k in index.by_path:
                pseudo_by_stem[index.by_path[k].stem] = text

    groups: list[ClassifiedScc] = []
    for i, comp in enumerate(sccs):
        paths = [index.by_path[k] for k in comp if k in index.by_path]
        if not paths:
            continue
        gid = f"scc_{i}_{paths[0].stem}"
        groups.append(classify_scc_group(gid, paths, pseudo_by_stem))
    return groups


def topological_layers(
    graph: DependencyGraph,
    index: ViIndex,
    classified_sccs: list[ClassifiedScc],
) -> list[list[Path]]:
    """Order VIs leaf-first; SCCs inform strategy but do NOT merge files."""
    scc_key: dict[str, str] = {}
    for g in classified_sccs:
        for p in g.vi_paths:
            scc_key[str(p).lower()] = g.group_id

    in_deg: dict[str, int] = {g.group_id: 0 for g in classified_sccs}
    adj: dict[str, set[str]] = {g.group_id: set() for g in classified_sccs}

    for caller_key, callee_keys in graph.edges.items():
        cg = scc_key.get(caller_key)
        if not cg:
            continue
        for ck in callee_keys:
            dg = scc_key.get(ck)
            if not dg or dg == cg:
                continue
            if cg not in adj[dg]:
                adj[dg].add(cg)
                in_deg[cg] += 1

    queue = deque(sorted([g for g, d in in_deg.items() if d == 0]))
    layer_ids: list[list[str]] = []
    while queue:
        layer = sorted(queue)
        layer_ids.append(layer)
        queue.clear()
        for gid in layer:
            for nxt in sorted(adj.get(gid, [])):
                in_deg[nxt] -= 1
                if in_deg[nxt] == 0:
                    queue.append(nxt)

    if sum(len(x) for x in layer_ids) != len(classified_sccs):
        seen = {g for layer in layer_ids for g in layer}
        rest = [g.group_id for g in classified_sccs if g.group_id not in seen]
        if rest:
            layer_ids.append(sorted(rest))

    scc_by_id = {g.group_id: g for g in classified_sccs}
    return [[p for gid in layer for p in scc_by_id[gid].vi_paths] for layer in layer_ids]


def flatten_layers(layers: list[list[Path]]) -> list[Path]:
    return [p for layer in layers for p in layer]


def scc_strategy_for_vi(path_key: str, groups: list[ClassifiedScc]) -> str:
    for g in groups:
        if any(str(p).lower() == path_key for p in g.vi_paths):
            return g.strategy.value
    return "none"
