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
    """Layer 1: VI scan, dependency extraction and compatible plan ordering."""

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
                access = self.__dict__.get('_facts_access')
                node.callees = (self._extract_dependencies(pseudo) if access is None
                                else access.scanner_dependencies(
                                    vi_path, pseudo, self._extract_dependencies))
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
        layers = ProjectScanner._plan_layers(graph, key_to_canonical)
        if layers is None:
            ProjectScanner._legacy_topological_sort(graph, key_to_canonical)
            return
        order = []
        for level, paths in enumerate(layers):
            graph.levels[level] = paths
            for path in paths:
                graph.nodes[path].level = level
                order.append(path)
        graph.conversion_order = order


    @staticmethod
    def _plan_layers(
        graph: GuideDependencyGraph,
        key_to_canonical: dict[str, str],
    ) -> list[list[str]] | None:
        """Use plan layers for ordinary DAGs, retaining the legacy ready order."""
        if (type(graph) is not GuideDependencyGraph
                or type(graph.project_vi_paths) is not list
                or type(graph.nodes) is not dict or type(graph.levels) is not dict
                or type(key_to_canonical) is not dict):
            return None
        paths = graph.project_vi_paths
        if not paths:
            return []
        if (any(type(path) is not str or not path for path in paths)
                or any(type(key) is not str or type(path) is not str
                       for key, path in key_to_canonical.items())):
            return None
        normalized = {_norm_key(path): path for path in paths}
        if len(normalized) != len(paths) or normalized != key_to_canonical:
            return None
        for path in paths:
            node = graph.nodes.get(path)
            if (type(node) is not VINode or type(node.callees) is not list
                    or any(type(callee) is not str or not callee for callee in node.callees)):
                return None
        try:
            for path in paths:
                path.encode("utf-8")
                for callee in graph.nodes[path].callees:
                    callee.encode("utf-8")
        except UnicodeEncodeError:
            return None

        # plan.py imports this module; import only after scanner initialization.
        from .plan import NodeKey, adapt_guide_graph

        snapshot = GuideDependencyGraph()
        for path in paths:
            callees = [
                _match_project_node(callee, key_to_canonical) or callee
                for callee in graph.nodes[path].callees
            ]
            snapshot.nodes[path] = VINode(path, callees=callees)
        mapping = {path: NodeKey(path, "project-scanner") for path in paths}
        plan = adapt_guide_graph(snapshot, mapping, roots=list(mapping.values()))
        if not plan.is_acyclic:
            # Old Kahn puts cycles and all blocked successors in one final layer.
            return None

        positions = {path: position for position, path in enumerate(paths)}
        previous_positions: dict[str, int] = {}
        layers = []
        for level, members in enumerate(plan.layers):
            current = [node.locator for node in members]
            if level == 0:
                current.sort()
            else:
                # A caller entered the old queue when its last highest-layer callee ran.
                current.sort(key=lambda path: (
                    max(previous_positions[callee]
                        for callee in snapshot.nodes[path].callees
                        if callee in previous_positions),
                    positions[path],
                ))
            layers.append(current)
            previous_positions = {path: position for position, path in enumerate(current)}
        # Private, run-local scheduling candidate; public dataclass fields stay unchanged.
        graph._plan_execution_snapshot = (
            plan, tuple(paths),
            tuple((path, tuple(graph.nodes[path].callees)) for path in paths),
            tuple(tuple(layer) for layer in layers),
        )
        return layers

    @staticmethod
    def _execution_plan(graph):
        """Reuse only an unchanged scanner DAG and its complete legacy visit order."""
        if type(graph) is not GuideDependencyGraph:
            return None
        snapshot = graph.__dict__.get("_plan_execution_snapshot")
        if type(snapshot) is not tuple or len(snapshot) != 4:
            return None
        plan, paths, edges, layers = snapshot
        from .plan import DependencyPlan
        if (type(plan) is not DependencyPlan or not plan.is_acyclic
                or type(graph.project_vi_paths) is not list
                or any(type(path) is not str for path in graph.project_vi_paths)
                or tuple(graph.project_vi_paths) != paths or type(graph.nodes) is not dict
                or type(graph.levels) is not dict or type(graph.conversion_order) is not list
                or any(type(path) is not str for path in graph.conversion_order)):
            return None
        for path, callees in edges:
            node = graph.nodes.get(path)
            if (type(node) is not VINode or type(node.callees) is not list
                    or any(type(callee) is not str for callee in node.callees)
                    or tuple(node.callees) != callees):
                return None
        if (any(type(level) is not int for level in graph.levels)
                or set(graph.levels) != set(range(len(layers)))):
            return None
        for level, paths_in_layer in enumerate(layers):
            values = graph.levels[level]
            if (type(values) is not list or any(type(path) is not str for path in values)
                    or tuple(values) != paths_in_layer):
                return None
        if tuple(graph.conversion_order) != tuple(path for layer in layers for path in layer):
            return None
        return plan

    @staticmethod
    def _legacy_topological_sort(graph: GuideDependencyGraph, key_to_canonical: dict[str, str]) -> None:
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


_PURE_SCANNER_DEPENDENCIES = ProjectScanner._extract_dependencies
_PURE_SCANNER_PATHS = _extract_vi_paths
_PURE_SCANNER_PATTERN = _SUBVI_PATTERN

from ..common.native_snapshot import capture_native_namespace as _capture_fact_native

_PURE_FACT_NATIVE = _capture_fact_native({
    '__name__': __name__, '_extract_vi_paths': _extract_vi_paths,
    '_SUBVI_PATTERN': _SUBVI_PATTERN, '_PURE_SCANNER_DEPENDENCIES': _PURE_SCANNER_DEPENDENCIES,
})
_PURE_FACT_NATIVE = (globals(),) + _PURE_FACT_NATIVE[1:]
