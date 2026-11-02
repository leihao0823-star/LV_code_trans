"""Pure candidate dependency plans; no discovery, execution or qualification."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple

from .dependency import DependencyGraph, classify_scc_partition, find_scc_partition
from .discovery import ViIndex
from .project_scanner import GuideDependencyGraph, VINode
from .scc_strategy import ClassifiedScc
from ..registry.hashing import stable_json_hash


class PlanInputError(ValueError):
    """Invalid declared plan input, independent of legacy error projections."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)



@dataclass(frozen=True)
class DependencyPlanLimits:
    """Explicit input limits; absence preserves legacy accepted graph sizes.

    Counts cover all supplied nodes/edges before closure selection or deduplication.
    Unknown legacy callees count as edges too. Exceeding a limit rejects the whole
    plan; no truncated closure is returned as if it were complete.
    """

    max_nodes: int
    max_edges: int

    def __post_init__(self):
        for value in (self.max_nodes, self.max_edges):
            if type(value) is not int or value < 0:
                raise PlanInputError("invalid_plan_limits")


def _check_plan_limits(limits, node_count, edge_count):
    if limits is None:
        return
    if type(limits) is not DependencyPlanLimits:
        raise PlanInputError("invalid_plan_limits")
    # Revalidate exact stored values at each boundary, including forged records.
    DependencyPlanLimits(limits.max_nodes, limits.max_edges)
    if node_count > limits.max_nodes:
        raise PlanInputError("plan_node_budget")
    if edge_count > limits.max_edges:
        raise PlanInputError("plan_edge_budget")


def _check_legacy_limits(limits, keys, adjacency):
    if limits is None:
        return
    _check_plan_limits(limits, len(keys), 0)
    if type(adjacency) is not dict:
        raise PlanInputError("invalid_legacy")
    count = 0
    for children in adjacency.values():
        if type(children) is not list and type(children) is not tuple:
            raise PlanInputError("invalid_sequence")
        count += len(children)
        _check_plan_limits(limits, len(keys), count)

def _text(value, *, empty=False):
    if type(value) is not str or (not empty and not value):
        raise PlanInputError("invalid_text")
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise PlanInputError("invalid_text") from error


@dataclass(frozen=True, order=True)
class NodeKey:
    """Caller-declared locator and resolution context, never a source proof."""

    locator: str
    context: str

    def __post_init__(self):
        _text(self.locator)
        _text(self.context)


def _node(value):
    if type(value) is not NodeKey:
        raise PlanInputError("invalid_node")
    _text(getattr(value, "locator", None))
    _text(getattr(value, "context", None))


@dataclass(frozen=True, order=True)
class PlanEdge:
    caller: NodeKey
    callee: NodeKey
    callsite_id: str = ""

    def __post_init__(self):
        _node(self.caller)
        _node(self.callee)
        _text(self.callsite_id, empty=True)


@dataclass(frozen=True, order=True)
class PlanIssue:
    node: NodeKey
    reference: str
    reason: str

    def __post_init__(self):
        _node(self.node)
        _text(self.reference, empty=True)
        _text(self.reason)


@dataclass(frozen=True)
class PlanComponent:
    members: Tuple[NodeKey, ...]
    cyclic: bool


def _sequence(value, expected):
    if type(value) is not list and type(value) is not tuple:
        raise PlanInputError("invalid_sequence")
    result = []
    for item in tuple(value):
        if type(item) is not expected:
            raise PlanInputError("invalid_" + {
                NodeKey: "node", PlanEdge: "edge", PlanIssue: "issue"}[expected])
        if expected is NodeKey:
            _node(item)
            result.append(NodeKey(item.locator, item.context))
        elif expected is PlanEdge:
            _node(getattr(item, "caller", None))
            _node(getattr(item, "callee", None))
            _text(getattr(item, "callsite_id", None), empty=True)
            result.append(PlanEdge(NodeKey(item.caller.locator, item.caller.context),
                                   NodeKey(item.callee.locator, item.callee.context), item.callsite_id))
        else:
            _node(getattr(item, "node", None))
            _text(getattr(item, "reference", None), empty=True)
            _text(getattr(item, "reason", None))
            result.append(PlanIssue(NodeKey(item.node.locator, item.node.context),
                                    item.reference, item.reason))
    return tuple(result)


def _wire(node):
    return [node.locator, node.context]


@dataclass(frozen=True)
class DependencyPlan:
    """Immutable recorded closure, not a supported or executable conversion."""

    roots: Tuple[NodeKey, ...]
    nodes: Tuple[NodeKey, ...]
    edges: Tuple[PlanEdge, ...]
    frontier: Tuple[PlanIssue, ...]
    components: Tuple[PlanComponent, ...]
    layers: Tuple[Tuple[NodeKey, ...], ...]
    origin: str

    @property
    def is_closed(self) -> bool:
        """Only the supplied recorded graph has no known frontier."""
        return not self.frontier

    @property
    def is_acyclic(self) -> bool:
        return not any(component.cyclic for component in self.components)

    @property
    def callsite_complete(self) -> bool:
        return self.origin == "declared" and all(edge.callsite_id for edge in self.edges)

    @property
    def plan_hash(self) -> str:
        """Topology descriptor only; never a stage cache or qualification key."""
        return stable_json_hash({
            "plan_schema": 1, "origin": self.origin,
            "roots": [_wire(node) for node in self.roots],
            "nodes": [_wire(node) for node in self.nodes],
            "edges": [[_wire(edge.caller), _wire(edge.callee), edge.callsite_id]
                      for edge in self.edges],
            "frontier": [[_wire(issue.node), issue.reference, issue.reason]
                         for issue in self.frontier],
        })

    def affected_by(self, changed) -> Tuple[NodeKey, ...]:
        """Recorded reverse reachability, without executing cache invalidation."""
        changed = _sequence(changed, NodeKey)
        reverse = {}
        for edge in self.edges:
            reverse.setdefault(edge.callee, set()).add(edge.caller)
        seen = set(changed)
        pending = list(changed)
        while pending:
            for parent in reverse.get(pending.pop(), ()):
                if parent not in seen:
                    seen.add(parent)
                    pending.append(parent)
        return tuple(node for node in self.nodes if node in seen)


def _components_and_layers(nodes, edges, partition=None):
    adjacency = {node: set() for node in nodes}
    for edge in edges:
        if edge.callee in adjacency:
            adjacency[edge.caller].add(edge.callee)
    if partition is None:
        # Reuse the iterative raw partition without legacy strategy projection.
        tokens = {"n{:08d}.vi".format(i): node for i, node in enumerate(nodes)}
        token_of = {node: token for token, node in tokens.items()}
        index = ViIndex(Path("."), by_path={token: Path(token) for token in tokens})
        graph = DependencyGraph({
            token_of[node]: [token_of[child] for child in sorted(children)]
            for node, children in adjacency.items()})
        partition = tuple(tuple(tokens[key] for key in group)
                          for group in find_scc_partition(graph, index))
    members = sorted(tuple(sorted(group)) for group in partition)
    if (any(not group for group in members) or
            sum(map(len, members)) != len(nodes) or
            {node for group in members for node in group} != set(nodes)):
        raise PlanInputError("partition_identity")
    components = tuple(PlanComponent(group, len(group) > 1 or group[0] in adjacency[group[0]])
                       for group in members)
    owner = {node: i for i, group in enumerate(members) for node in group}
    parents = {i: set() for i in range(len(members))}
    indegree = {i: 0 for i in parents}
    for caller, children in adjacency.items():
        for child in children:
            c, d = owner[caller], owner[child]
            if c != d and c not in parents[d]:
                parents[d].add(c)
                indegree[c] += 1
    ready = sorted(i for i, count in indegree.items() if count == 0)
    layers = []
    visited = 0
    while ready:
        layers.append(tuple(node for i in ready for node in members[i]))
        visited += len(ready)
        following = []
        for i in ready:
            for parent in sorted(parents[i]):
                indegree[parent] -= 1
                if indegree[parent] == 0:
                    following.append(parent)
        ready = sorted(following)
    if visited != len(components):
        raise PlanInputError("component_cycle")
    return components, tuple(layers)


def _build(nodes, edges, roots, frontier, origin, partition=None, limits=None):
    if (type(nodes) is not list and type(nodes) is not tuple
            or type(edges) is not list and type(edges) is not tuple):
        raise PlanInputError("invalid_sequence")
    _check_plan_limits(limits, len(nodes), len(edges))
    universe = set(_sequence(nodes, NodeKey))
    edges = _sequence(edges, PlanEdge)
    roots = tuple(sorted(set(_sequence(roots, NodeKey))))
    root_set = set(roots)
    frontier = _sequence(frontier, PlanIssue)
    if any(issue.node not in universe and issue.node not in root_set for issue in frontier):
        raise PlanInputError("unknown_issue_node")
    adjacency = {node: [] for node in universe}
    callsites = set()
    for edge in edges:
        if edge.caller not in universe:
            raise PlanInputError("unknown_caller")
        if edge.callsite_id:
            identity = (edge.caller, edge.callsite_id)
            if identity in callsites:
                raise PlanInputError("duplicate_callsite")
            callsites.add(identity)
        adjacency[edge.caller].append(edge)
    selected = set()
    pending = [node for node in roots if node in universe]
    while pending:
        node = pending.pop()
        if node in selected:
            continue
        selected.add(node)
        pending.extend(edge.callee for edge in adjacency[node] if edge.callee in universe)
    selected_edges = tuple(sorted(edge for edge in edges if edge.caller in selected))
    issues = [issue for issue in frontier if issue.node in selected or issue.node in root_set]
    issues.extend(PlanIssue(root, "", "missing_root") for root in roots if root not in universe)
    issues.extend(PlanIssue(edge.caller, edge.callee.locator, "unknown_dependency")
                  for edge in selected_edges if edge.callee not in universe)
    ordered = tuple(sorted(selected))
    components, layers = _components_and_layers(ordered, selected_edges, partition)
    return DependencyPlan(roots, ordered, selected_edges, tuple(sorted(set(issues))),
                          components, layers, origin)


def build_dependency_plan(nodes, edges, *, roots, frontier=(), limits=None) -> DependencyPlan:
    """Select a declared closure. Inputs must be finite builtin lists/tuples.

    Canonicalizing locators and snapshotting mutable caller state are caller
    responsibilities. No alias, source, completeness or permission proof is made.
    """
    return _build(nodes, edges, roots, frontier, "declared", limits=limits)


def _legacy_mapping(keys, node_keys):
    if type(node_keys) is not dict:
        raise PlanInputError("identity_map")
    for key in keys:
        _text(key)
    for key, node in node_keys.items():
        _text(key)
        _node(node)
    if set(node_keys) != set(keys):
        raise PlanInputError("identity_map")
    return dict(node_keys)


def _adapt(keys, adjacency, node_keys, roots, frontier, origin, extra=(), partition=None, limits=None):
    _check_legacy_limits(limits, keys, adjacency)
    mapping = _legacy_mapping(keys, node_keys)
    if type(adjacency) is not dict:
        raise PlanInputError("invalid_legacy")
    edges = []
    issues = list(_sequence(frontier, PlanIssue)) + list(extra)
    for caller, children in adjacency.items():
        _text(caller)
        if caller not in mapping:
            raise PlanInputError("unknown_caller")
        if type(children) is not list and type(children) is not tuple:
            raise PlanInputError("invalid_sequence")
        for child in tuple(children):
            _text(child)
            if child in mapping:
                edges.append(PlanEdge(mapping[caller], mapping[child]))
            else:
                issues.append(PlanIssue(mapping[caller], child, "unresolved_dependency"))
    issues.extend(PlanIssue(mapping[key], key, "legacy_adjacency_missing")
                  for key in keys if key not in adjacency)
    return _build(list(mapping.values()), edges, roots, issues, origin, partition, limits)


def adapt_dependency_graph(graph, index, node_keys, *, roots, frontier=(), limits=None) -> DependencyPlan:
    """Copy exact legacy keys; never use name fallback or filesystem resolution."""
    if type(graph) is not DependencyGraph or type(index) is not ViIndex:
        raise PlanInputError("invalid_legacy")
    if type(index.by_path) is not dict:
        raise PlanInputError("invalid_legacy")
    return _adapt(tuple(index.by_path), graph.edges, node_keys, roots, frontier,
                  "legacy_dependency", limits=limits)



def plan_and_classify_dependency_graph(
    graph, index, node_keys, *, roots, frontier=(), pseudo_by_path=None, limits=None,
) -> Tuple[DependencyPlan, List[ClassifiedScc]]:
    """Snapshot a full legacy project once for plan layers and legacy classification.

    This restricted consumer keeps exact lowercased path keys and one declared
    resolution context. No external partition, discovery or source proof enters.
    The returned legacy groups retain their old mutable public shape; the plan
    contains detached immutable topology facts and never becomes a cache key.
    """
    if (type(graph) is not DependencyGraph or type(index) is not ViIndex or
            type(index.by_path) is not dict or type(graph.edges) is not dict):
        raise PlanInputError("invalid_legacy")
    _check_legacy_limits(limits, index.by_path, graph.edges)
    paths = dict(index.by_path)
    mapping = _legacy_mapping(tuple(paths), node_keys)
    mapping = {key: NodeKey(node.locator, node.context) for key, node in mapping.items()}
    if (any(not isinstance(path, Path) or key != str(path).lower()
            for key, path in paths.items()) or
            any(key != node.locator for key, node in mapping.items())):
        raise PlanInputError("index_identity")
    if len(set(mapping.values())) != len(mapping):
        raise PlanInputError("identity_map")
    if len({node.context for node in mapping.values()}) > 1:
        raise PlanInputError("resolution_context")
    roots = _sequence(roots, NodeKey)
    if set(roots) != set(mapping.values()):
        raise PlanInputError("full_roots_required")
    frontier = _sequence(frontier, PlanIssue)
    adjacency = {}
    for caller, children in graph.edges.items():
        _text(caller)
        if caller not in mapping:
            raise PlanInputError("unknown_caller")
        if type(children) is not list and type(children) is not tuple:
            raise PlanInputError("invalid_sequence")
        copied = []
        for child in tuple(children):
            _text(child)
            copied.append(child)
        adjacency[caller] = copied
    if pseudo_by_path is not None and type(pseudo_by_path) is not dict:
        raise PlanInputError("invalid_legacy")
    pseudo = None if pseudo_by_path is None else dict(pseudo_by_path)
    snapshot_index = ViIndex(index.root, by_path=paths)
    snapshot_graph = DependencyGraph(adjacency)
    raw_partition = find_scc_partition(snapshot_graph, snapshot_index)
    partition = tuple(tuple(mapping[key] for key in group) for group in raw_partition)
    plan = _adapt(tuple(paths), adjacency, mapping, roots, frontier,
                  "legacy_dependency", partition=partition, limits=limits)
    groups = classify_scc_partition(raw_partition, snapshot_index, pseudo)
    return plan, groups


def adapt_guide_graph(graph, node_keys, *, roots, frontier=(), limits=None) -> DependencyPlan:
    """Read only nodes/callees/project flags; ignore old guessed order/levels."""
    if type(graph) is not GuideDependencyGraph or type(graph.nodes) is not dict:
        raise PlanInputError("invalid_legacy")
    _check_plan_limits(limits, len(graph.nodes), 0)
    mapping = _legacy_mapping(tuple(graph.nodes), node_keys)
    adjacency = {}
    issues = []
    for key, node in graph.nodes.items():
        if type(node) is not VINode or type(node.is_project_vi) is not bool:
            raise PlanInputError("invalid_legacy")
        adjacency[key] = node.callees
        if not node.is_project_vi:
            issues.append(PlanIssue(mapping[key], key, "legacy_library_dependencies_unknown"))
    return _adapt(tuple(graph.nodes), adjacency, mapping, roots, frontier,
                  "legacy_guide", issues, limits=limits)
