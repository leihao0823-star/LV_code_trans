"""Layer 1: ProjectScanner（指南 §3.5 / §5.2）。

项目 VI（扫描树内）需要完整转换；库 VI（伪代码引用但不在树内）
只取连线板签名。拓扑只对项目 VI 建边，被依赖者 level 更低、先转换。
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from .call_graph import _extract_vi_paths
from .discovery import discover_vis

_SUBVI_PATTERN = re.compile(r'r"([^"]+\.vi)"')


def _norm_key(path: str) -> str:
    return str(Path(path)).replace("\\", "/").lower()


@dataclass
class VINode:
    vi_path: str
    is_project_vi: bool = True
    callees: list[str] = field(default_factory=list)
    callers: list[str] = field(default_factory=list)
    level: int = -1


@dataclass
class GuideDependencyGraph:
    """Guide §3.5 — project/library VI classification + topological order."""

    nodes: dict[str, VINode] = field(default_factory=dict)
    project_vi_paths: list[str] = field(default_factory=list)
    library_vi_paths: list[str] = field(default_factory=list)
    levels: dict[int, list[str]] = field(default_factory=dict)
    conversion_order: list[str] = field(default_factory=list)

    def project_set(self) -> set[str]:
        return {_norm_key(p) for p in self.project_vi_paths}


class ProjectScanner:
    """Layer 1: recursive VI scan + dependency extraction + Kahn sort."""

    def scan(
        self,
        root_dir: str | Path,
        pseudocode_cache: dict[str, str] | None = None,
    ) -> GuideDependencyGraph:
        root = Path(root_dir).resolve()
        graph = GuideDependencyGraph()
        cache = pseudocode_cache or {}

        index = discover_vis(root, recursive=True)
        graph.project_vi_paths = [str(p) for p in index.all_paths()]
        project_keys = {_norm_key(p) for p in graph.project_vi_paths}
        key_to_canonical = {_norm_key(p): p for p in graph.project_vi_paths}

        cache_by_key = {_norm_key(k): v for k, v in cache.items()}

        for vi_path in graph.project_vi_paths:
            node = VINode(vi_path=vi_path, is_project_vi=True)
            pseudo = cache.get(vi_path) or cache_by_key.get(_norm_key(vi_path), "")
            if pseudo:
                node.callees = self._extract_dependencies(pseudo)
            graph.nodes[vi_path] = node

        all_callees: set[str] = set()
        for node in graph.nodes.values():
            all_callees.update(node.callees)

        library_vis: list[str] = []
        for callee in sorted(all_callees):
            if _norm_key(callee) not in project_keys:
                library_vis.append(callee)
        graph.library_vi_paths = list(dict.fromkeys(library_vis))

        for lib_path in graph.library_vi_paths:
            if lib_path not in graph.nodes:
                graph.nodes[lib_path] = VINode(vi_path=lib_path, is_project_vi=False)

        for vi_path in graph.project_vi_paths:
            node = graph.nodes[vi_path]
            for callee in node.callees:
                callee_path = _match_project_node(callee, key_to_canonical)
                if callee_path is None:
                    continue
                callee_node = graph.nodes[callee_path]
                if vi_path not in callee_node.callers:
                    callee_node.callers.append(vi_path)

        self._topological_sort(graph, key_to_canonical)
        return graph

    @staticmethod
    def _extract_dependencies(pseudocode: str) -> list[str]:
        deps = _SUBVI_PATTERN.findall(pseudocode)
        for p in _extract_vi_paths(pseudocode):
            if p not in deps:
                deps.append(p)
        return list(dict.fromkeys(deps))

    @staticmethod
    def _topological_sort(graph: GuideDependencyGraph, key_to_canonical: dict[str, str]) -> None:
        in_degree = {path: 0 for path in graph.project_vi_paths}
        adj: dict[str, list[str]] = {path: [] for path in graph.project_vi_paths}

        for vi_path in graph.project_vi_paths:
            node = graph.nodes[vi_path]
            for callee in node.callees:
                callee_path = _match_project_node(callee, key_to_canonical)
                if callee_path is None:
                    continue
                adj[callee_path].append(vi_path)
                in_degree[vi_path] += 1

        queue = deque(sorted(p for p, d in in_degree.items() if d == 0))
        order: list[str] = []
        level = 0

        while queue:
            level_size = len(queue)
            graph.levels[level] = []
            for _ in range(level_size):
                vi_path = queue.popleft()
                order.append(vi_path)
                graph.levels[level].append(vi_path)
                graph.nodes[vi_path].level = level
                for neighbor in adj[vi_path]:
                    in_degree[neighbor] -= 1
                    if in_degree[neighbor] == 0:
                        queue.append(neighbor)
            level += 1

        if len(order) != len(graph.project_vi_paths):
            remaining = set(graph.project_vi_paths) - set(order)
            graph.conversion_order = order + sorted(remaining)
            if remaining:
                graph.levels.setdefault(level, []).extend(sorted(remaining))
        else:
            graph.conversion_order = order


def _match_project_node(callee: str, key_to_canonical: dict[str, str]) -> str | None:
    key = _norm_key(callee)
    if key in key_to_canonical:
        return key_to_canonical[key]
    stem = Path(callee).stem.lower()
    name = Path(callee).name.lower()
    for norm_key, canonical in key_to_canonical.items():
        if Path(norm_key).stem.lower() == stem:
            return canonical
        if norm_key.endswith(name):
            return canonical
    return None
