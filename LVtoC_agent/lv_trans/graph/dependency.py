"""Call graph from subvi_info + SCC detect/classify (no module merging)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Tuple

from .call_graph import parse_call_graph, resolve_callees
from .discovery import ViIndex
from .scc_strategy import ClassifiedScc, classify_scc_group


@dataclass
class DependencyGraph:
    """Caller → resolved callee path keys (lowercased), project-scoped only."""

    edges: dict[str, list[str]] = field(default_factory=dict)

    def callees_of(self, caller_key: str) -> list[str]:
        return self.edges.get(caller_key, [])


def build_dependency_graph_from_subvi(
    index: ViIndex,
    subvi_by_path: dict[str, str],
) -> DependencyGraph:
    """
    从各 VI 的 subvi_info 建依赖图（禁止从 pseudo 抽依赖）。

    仅保留 index 内可解析的 callee，避免外部/系统 VI 干扰拓扑排序。
    """
    graph = DependencyGraph()
    for path_key, vi_path in index.by_path.items():
        cg = parse_call_graph(subvi_by_path.get(path_key, ""))
        deps = resolve_callees(cg, index, vi_path)
        graph.edges[path_key] = [str(d).lower() for d in deps if str(d).lower() in index.by_path]
    return graph


def find_scc_partition(
    graph: DependencyGraph,
    index: ViIndex,
) -> Tuple[Tuple[str, ...], ...]:
    """Iterative Tarjan keys in legacy completion/pop order, without classification."""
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
        frames: list[tuple[str, Iterator[str]]] = [(v, iter(adj[v]))]
        while frames:
            v, children = frames[-1]
            for w in children:
                if w not in index.by_path:
                    continue
                if w not in num:
                    num[w] = index_num
                    low[w] = index_num
                    index_num += 1
                    stack.append(w)
                    on_stack.add(w)
                    frames.append((w, iter(adj[w])))
                    break
                if w in on_stack:
                    low[v] = min(low[v], num[w])
            else:
                frames.pop()
                if low[v] == num[v]:
                    comp: list[str] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    sccs.append(comp)
                if frames:
                    parent = frames[-1][0]
                    low[parent] = min(low[parent], low[v])

    for n in sorted(nodes):
        if n not in num:
            strongconnect(n)

    return tuple(tuple(component) for component in sccs)


def classify_scc_partition(
    partition: Tuple[Tuple[str, ...], ...],
    index: ViIndex,
    pseudo_by_path: dict[str, str] | None = None,
) -> list[ClassifiedScc]:
    """Project an already computed partition using the legacy ids and strategy."""
    pseudo_by_stem: dict[str, str] = {}
    if pseudo_by_path:
        for k, text in pseudo_by_path.items():
            if k in index.by_path:
                pseudo_by_stem[index.by_path[k].stem] = text

    groups: list[ClassifiedScc] = []
    for i, comp in enumerate(partition):
        paths = [index.by_path[k] for k in comp if k in index.by_path]
        if not paths:
            continue
        gid = f"scc_{i}_{paths[0].stem}"
        groups.append(classify_scc_group(gid, paths, pseudo_by_stem))
    return groups


def find_scc_groups(
    graph: DependencyGraph,
    index: ViIndex,
    pseudo_by_path: dict[str, str] | None = None,
) -> list[ClassifiedScc]:
    """Iterative Tarjan SCC + classify strategy；组内 VI 仍分开转换。"""
    return classify_scc_partition(find_scc_partition(graph, index), index, pseudo_by_path)


def topological_layers(
    graph: DependencyGraph,
    index: ViIndex,
    classified_sccs: list[ClassifiedScc],
) -> list[list[Path]]:
    """
    Leaf-first 分层：先转被调用方，保证 SDK 里已有 callee。

    以 SCC group 为节点缩环；环内策略由 classify 决定，文件不合并。
    """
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


def dependency_layers(paths: list[Path], edges: dict[str, list[str]]) -> list[list[Path]]:
    """Order an explicit closure; never discover files or add guessed callees."""
    index = ViIndex(root=paths[0].parent if paths else Path("."))
    index.by_path = {str(path).lower(): path for path in paths}
    graph = DependencyGraph({
        str(path).lower(): [
            str(child).lower() for child in edges.get(str(path).lower(), [])
            if str(child).lower() in index.by_path
        ]
        for path in paths
    })
    # Delay the plan import because plan.py also imports the SCC primitives.
    from .plan import NodeKey, PlanInputError, plan_and_classify_dependency_graph

    try:
        context = "dependency-layers:" + str(index.root).lower()
        node_keys = {key: NodeKey(key, context) for key in index.by_path}
    except PlanInputError as error:
        if error.code != "invalid_text":
            raise
        # Preserve legacy pure-Path behavior outside the plan's UTF-8 domain.
        return topological_layers(graph, index, find_scc_groups(graph, index))
    plan, groups = plan_and_classify_dependency_graph(
        graph, index, node_keys, roots=list(node_keys.values()))
    group_by_id = {group.group_id: group for group in groups}
    group_by_path = {str(path).lower(): group.group_id
                     for group in groups for path in group.vi_paths}
    return [[path for group_id in sorted({group_by_path[node.locator] for node in layer})
             for path in group_by_id[group_id].vi_paths]
            for layer in plan.layers]


def flatten_layers(layers: list[list[Path]]) -> list[Path]:
    """Batch convert order: concat leaf-first layers."""
    return [p for layer in layers for p in layer]


def scc_strategy_for_vi(path_key: str, groups: list[ClassifiedScc]) -> str:
    """Lookup SCC strategy tag for one VI (or ``none`` if not in a cycle group)."""
    for g in groups:
        if any(str(p).lower() == path_key for p in g.vi_paths):
            return g.strategy.value
    return "none"
