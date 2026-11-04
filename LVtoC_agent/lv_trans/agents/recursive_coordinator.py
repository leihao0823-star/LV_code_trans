"""Recursive main-VI/sub-VI parsing with artifact-backed compact results."""

from __future__ import annotations

import hashlib
import json
import os
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..concurrency.worker_pools import WorkerPoolConfig
from ..graph.call_graph import parse_call_graph, resolve_callees
from ..graph.dependency import (
    DependencyGraph,
    build_dependency_graph_from_subvi,
    find_scc_groups,
    scc_strategy_for_vi,
)
from ..graph.discovery import ViIndex, discover_vis
from ..output_layout import logic_tree_markdown_path, logic_tree_path
from ..types.naming import bounded_path_component
from .aggregation import aggregate_subvi_results
from .contracts import (
    AgentStatus,
    ArtifactRef,
    AgentTaskContext,
    SubVIParseRequest,
    ViCallNode,
    ViLogicTree,
)
from .coordinator import AgentCoordinator

from ..common.output import write_output_text

DEFAULT_TOTAL_VI_CAP = 32
ExtractFn = Callable[[Path], Any]
ProgressFn = Callable[[int, int, ViCallNode], None]


@dataclass
class RecursiveParseRequest:
    """Inputs for recursively parsing a root VI and its reachable callees."""

    main_vi_path: str
    project_root: Path
    run_id: str
    pseudo_by_path: dict[str, str] = field(default_factory=dict)
    subvi_by_path: dict[str, str] = field(default_factory=dict)
    extract_fn: ExtractFn | None = None
    sdk_snapshot_path: str = ""
    total_vi_cap: int = DEFAULT_TOTAL_VI_CAP
    execution_mode: str = "sync"
    max_workers: int | None = None
    record_by_path: dict[str, str] = field(default_factory=dict)


@dataclass
class _PendingNode:
    path: Path
    depth: int
    parent_task_id: str = ""


def _path_key(value: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(value)))


def _stopped(stop_event: object) -> bool:
    return bool(
        stop_event is not None
        and getattr(stop_event, "is_set", lambda: False)()
    )


class RecursiveParseCoordinator:
    """Build a compact recursive VI logic tree through per-VI parse agents.

    The coordinator owns traversal in the parent process. It uses the existing
    ``AgentCoordinator`` only to run a single breadth layer, preventing worker
    processes from creating nested process pools. Per-VI parse artifacts remain
    on disk; only concise summaries are retained in ``ViLogicTree``.
    """

    def __init__(
        self,
        output_root: str | Path,
        *,
        pool_config: WorkerPoolConfig | None = None,
    ):
        self.output_root = Path(output_root).resolve()
        self._coordinator = AgentCoordinator(
            self.output_root,
            pool_config=pool_config,
        )

    def parse_recursively(
        self,
        request: RecursiveParseRequest,
        *,
        stop_event: object = None,
        on_progress: ProgressFn | None = None,
    ) -> ViLogicTree:
        """Parse a root VI and all reachable project-local sub-VIs.

        ``pseudo_by_path`` and ``subvi_by_path`` are preferred as a cache. When
        a discovered node is absent, the optional ``extract_fn`` is called once
        and its result is memoized in those maps. The traversal has no depth cap;
        ``total_vi_cap`` is the bounded runaway safeguard.
        """

        main_path = Path(request.main_vi_path).resolve()
        index = discover_vis(Path(request.project_root), recursive=True)
        main_key = _path_key(main_path)
        if main_key not in index.by_path and main_path.is_file():
            index.by_path[main_key] = main_path
            index.by_name_key[main_path.stem.lower()] = main_path

        pseudo_by_path = {
            _path_key(path): text
            for path, text in request.pseudo_by_path.items()
        }
        subvi_by_path = {
            _path_key(path): text
            for path, text in request.subvi_by_path.items()
        }
        tree = ViLogicTree(root_path=str(main_path), run_id=request.run_id)
        queue: deque[_PendingNode] = deque([_PendingNode(main_path, 0)])
        visited: set[str] = set()
        task_to_node_key: dict[str, str] = {}
        parsed_results = []
        extraction_diagnostics_by_path = {}
        task_count = 0
        progress_count = 0
        previous_snapshot = None
        strategy_by_path: dict[str, str] = {}

        while queue:
            if _stopped(stop_event):
                tree.truncated_reason = "stopped"
                break

            frontier: list[_PendingNode] = []
            depth = queue[0].depth
            while queue and queue[0].depth == depth:
                frontier.append(queue.popleft())

            parse_requests: list[SubVIParseRequest] = []
            pending_by_task: dict[str, tuple[_PendingNode, ViCallNode, str]] = {}
            # Resolution still observes the name index and current file state.
            graph = build_dependency_graph_from_subvi(index, subvi_by_path)
            snapshot = self._scc_snapshot(graph, index, pseudo_by_path)
            if snapshot is None or snapshot != previous_snapshot:
                plan, scc_groups = self._plan_scc_groups(graph, index, pseudo_by_path)
                if plan is not None:
                    strategies = {}
                    for group in scc_groups:
                        for path in group.vi_paths:
                            strategies.setdefault(str(path).lower(), group.strategy.value)
                    strategy_by_path = {
                        node.locator: strategies.get(node.locator, "none")
                        for node in plan.nodes
                    }
                previous_snapshot = snapshot if plan is not None else None

            for pending in frontier:
                path_key = _path_key(pending.path)
                parent_key = task_to_node_key.get(pending.parent_task_id)
                parent = tree.nodes_by_path.get(parent_key) if parent_key else None

                if parent is not None:
                    children = tree.edges.setdefault(str(parent.vi_path).lower(), [])
                    if str(pending.path) not in children:
                        children.append(str(pending.path))
                tree.edges.setdefault(str(pending.path).lower(), [])

                if path_key in visited:
                    if parent is not None and str(pending.path) not in parent.resolved_children:
                        parent.resolved_children.append(str(pending.path))
                    existing = tree.nodes_by_path.get(path_key)
                    if existing is not None:
                        existing.cycle_truncated = True
                    continue

                if len(visited) >= max(1, request.total_vi_cap):
                    node = ViCallNode(
                        vi_path=str(pending.path),
                        vi_name=pending.path.stem,
                        depth=pending.depth,
                        parent_task_id=pending.parent_task_id,
                        status=AgentStatus.SKIPPED.value,
                        skipped_reason="total_vi_cap_reached",
                    )
                    tree.nodes_by_path.setdefault(path_key, node)
                    if parent is not None and str(pending.path) not in parent.resolved_children:
                        parent.resolved_children.append(str(pending.path))
                    tree.truncated_reason = "total_vi_cap"
                    continue

                visited.add(path_key)
                pseudo, subvi_info, extraction_error = self._resolve_extraction(
                    pending.path,
                    pseudo_by_path,
                    subvi_by_path,
                    request.extract_fn,
                    extraction_diagnostics_by_path,
                )
                task_count += 1
                task_id = "{:02d}-{}-{:03d}".format(
                    pending.depth,
                    bounded_path_component(pending.path.stem, 32, hash_source=str(pending.path)),
                    task_count,
                )
                strategy = (scc_strategy_for_vi(path_key, scc_groups) if plan is None
                            else strategy_by_path.get(path_key, "none"))
                node = ViCallNode(
                    vi_path=str(pending.path),
                    vi_name=pending.path.stem,
                    task_id=task_id,
                    parent_task_id=pending.parent_task_id,
                    depth=pending.depth,
                    status=AgentStatus.PENDING.value,
                    scc_strategy=strategy,
                )
                tree.nodes_by_path[path_key] = node
                task_to_node_key[task_id] = path_key
                if parent is not None and str(pending.path) not in parent.resolved_children:
                    parent.resolved_children.append(str(pending.path))

                node.extraction_status = "failed" if extraction_error else "succeeded"
                node.extraction_diagnostics = extraction_diagnostics_by_path.get(path_key, [])
                try:
                    stat = pending.path.stat()
                    node.source_fingerprint = {
                        "path": str(pending.path), "mtime_ns": stat.st_mtime_ns, "size": stat.st_size,
                        "pseudo_sha256": hashlib.sha256(pseudo.encode("utf-8")).hexdigest(),
                        "subvi_sha256": hashlib.sha256(subvi_info.encode("utf-8")).hexdigest(),
                    }
                    record_path = request.record_by_path.get(path_key)
                    if record_path:
                        node.extraction_record = ArtifactRef.from_path(record_path, schema="vi-extraction")
                except OSError as exc:
                    node.diagnostics.append("extraction record unavailable: {}".format(exc))

                if extraction_error:
                    session_unhealthy = any(
                        row.get("code") == "LV_SESSION_UNHEALTHY"
                        for row in node.extraction_diagnostics
                        if isinstance(row, dict)
                    )
                    if session_unhealthy:
                        node.status = AgentStatus.SKIPPED.value
                        node.skipped_reason = "session_unhealthy"
                    elif node.extraction_diagnostics:
                        node.status = AgentStatus.FAILED.value
                        node.skipped_reason = "extraction_failed"
                    else:
                        node.status = AgentStatus.SKIPPED.value
                        node.skipped_reason = "missing_extraction"
                    node.diagnostics.append(extraction_error)
                    continue

                context = AgentTaskContext(
                    run_id=request.run_id,
                    task_id=task_id,
                    parent_task_id=pending.parent_task_id,
                    output_root=str(self.output_root),
                    execution_mode=request.execution_mode,
                )
                parse_requests.append(
                    SubVIParseRequest(
                        context=context,
                        vi_path=str(pending.path),
                        pseudo_code=pseudo,
                        subvi_info=subvi_info,
                        sdk_snapshot_path=request.sdk_snapshot_path,
                        scc_strategy=strategy,
                    )
                )
                pending_by_task[task_id] = (pending, node, subvi_info)

            if not parse_requests:
                continue

            results, _aggregate = self._coordinator.parse_subvis(
                parse_requests,
                stop_event=stop_event,
                execution_mode=request.execution_mode,
                max_workers=request.max_workers,
            )
            parsed_results.extend(results)

            for result in results:
                pending, node, subvi_info = pending_by_task[result.context.task_id]
                node.status = result.status.value
                node.semantic_summary = result.semantic_summary
                node.interface = result.interface
                node.dependencies = list(result.dependencies)
                node.ir_artifact = result.ir_artifact
                node.summary_artifact = result.summary_artifact
                node.diagnostics = [item.message for item in result.diagnostics]
                progress_count += 1
                if on_progress is not None:
                    on_progress(progress_count, request.total_vi_cap, node)
                if result.status not in {AgentStatus.SUCCEEDED, AgentStatus.DEGRADED}:
                    continue

                child_paths = self._resolve_callees(
                    subvi_info,
                    index,
                    pending.path,
                    dependencies=result.dependencies,
                )
                for child in child_paths:
                    queue.append(
                        _PendingNode(
                            path=child,
                            depth=pending.depth + 1,
                            parent_task_id=node.task_id,
                        )
                    )

        exact_index = ViIndex(root=main_path.parent)
        exact_index.by_path = {str(n.vi_path).lower(): Path(n.vi_path) for n in tree.nodes_by_path.values()}
        exact_graph = DependencyGraph({key: [p.lower() for p in children] for key, children in tree.edges.items()})
        # The exact visited tree has its own partition, independent of the frontier.
        _plan, groups = self._plan_scc_groups(exact_graph, exact_index, pseudo_by_path)
        group_by_path = {}
        for group in groups:
            for path in group.vi_paths:
                group_by_path.setdefault(path, group)
        for node in tree.nodes_by_path.values():
            node.parse_status = node.status
            group = group_by_path.get(Path(node.vi_path))
            if group is not None:
                node.scc_group_id = group.group_id
                node.scc_strategy = group.strategy.value
        self._finalize_tree(tree, parsed_results)
        self._persist(tree, main_path)
        return tree

    @staticmethod
    def _resolve_extraction(
        path: Path,
        pseudo_by_path: dict[str, str],
        subvi_by_path: dict[str, str],
        extract_fn: ExtractFn | None,
        diagnostics_by_path: dict | None = None,
    ) -> tuple[str, str, str]:
        path_key = _path_key(path)
        pseudo = pseudo_by_path.get(path_key)
        subvi_info = subvi_by_path.get(path_key)
        if pseudo is not None and not pseudo.strip():
            return "", "", "cached extraction contains no pseudo code for {}".format(path)
        if pseudo is not None and subvi_info is not None:
            return pseudo, subvi_info, ""
        if extract_fn is None:
            return "", "", "no cached extraction or extract_fn for {}".format(path)
        try:
            artifact = extract_fn(path)
        except Exception as exc:
            return "", "", "extraction failed for {}: {}".format(path, exc)
        if diagnostics_by_path is not None and artifact is not None:
            diagnostics_by_path[path_key] = list(getattr(artifact, "diagnostics", []) or [])
        if artifact is None or not bool(getattr(artifact, "ok", True)):
            return "", "", "extraction failed for {}".format(path)
        pseudo = str(getattr(artifact, "pseudo_code", "") or "")
        subvi_info = str(getattr(artifact, "subvi_info", "") or "")
        if not pseudo.strip():
            return "", "", "extraction contains no pseudo code for {}".format(path)
        pseudo_by_path[path_key] = pseudo
        subvi_by_path[path_key] = subvi_info
        return pseudo, subvi_info, ""

    @staticmethod
    def _resolve_callees(
        subvi_info: str,
        index: ViIndex,
        parent_path: Path,
        dependencies: list[str] | None = None,
    ) -> list[Path]:
        """Resolve indexed callees and register direct absolute/relative file hits.

        ``dependencies`` are the AST-extracted callee paths from the parse
        result. They are merged ahead of the regex candidates: paths in
        ``subvi_info`` text break on embedded spaces, and callees outside
        ``project_root`` are absent from the index, so the AST dependencies
        are often the only reliable source.
        """

        graph = parse_call_graph(subvi_info)
        resolved = {
            _path_key(path): path
            for path in resolve_callees(graph, index, parent_path)
        }
        raw_candidates: list[str] = []
        for dep in dependencies or []:
            text = str(dep or "").strip()
            if text and text not in raw_candidates:
                raw_candidates.append(text)
        for raw in graph.callee_paths:
            if raw not in raw_candidates:
                raw_candidates.append(raw)
        for raw in raw_candidates:
            candidate = Path(raw)
            candidates = [candidate]
            if not candidate.is_absolute():
                candidates = [
                    parent_path.parent / candidate,
                    parent_path.parent / candidate.name,
                ]
            hit = next((item for item in candidates if item.is_file()), None)
            if hit is None or hit.suffix.lower() != ".vi":
                continue
            hit = hit.resolve()
            key = _path_key(hit)
            if key == _path_key(parent_path):
                continue
            index.by_path.setdefault(key, hit)
            index.by_name_key.setdefault(hit.stem.lower(), hit)
            resolved[key] = hit
        return list(resolved.values())

    @staticmethod
    def _scc_snapshot(graph, index, pseudo_by_path):
        """Cache only ordinary immutable graph materials, after live resolution."""
        if (type(index) is not ViIndex or type(index.by_path) is not dict
                or type(index.root) is not type(Path())
                or type(graph) is not DependencyGraph or type(graph.edges) is not dict
                or type(pseudo_by_path) is not dict):
            return None
        if (any(type(key) is not str or type(path) is not type(Path())
                or key != str(path).lower() for key, path in index.by_path.items())
                or any(type(key) is not str or type(text) is not str
                       for key, text in pseudo_by_path.items())
                or any(type(key) is not str or type(children) not in (list, tuple)
                       or any(type(child) is not str for child in children)
                       for key, children in graph.edges.items())):
            return None
        return (
            str(index.root),
            tuple((key, str(path)) for key, path in index.by_path.items()),
            tuple((key, tuple(children)) for key, children in graph.edges.items()),
            tuple(pseudo_by_path.items()),
        )

    @staticmethod
    def _plan_scc_groups(graph, index, pseudo_by_path):
        from ..graph.plan import NodeKey, PlanInputError, plan_and_classify_dependency_graph

        # Keep legacy non-canonical and non-UTF-8 path inputs outside plan validation.
        if RecursiveParseCoordinator._scc_snapshot(graph, index, pseudo_by_path) is None:
            return None, find_scc_groups(graph, index, pseudo_by_path)
        try:
            context = "recursive-parse:" + str(index.root).lower()
            node_keys = {key: NodeKey(key, context) for key in index.by_path}
        except PlanInputError as error:
            if error.code != "invalid_text":
                raise
            return None, find_scc_groups(graph, index, pseudo_by_path)
        return plan_and_classify_dependency_graph(
            graph, index, node_keys, roots=list(node_keys.values()),
            pseudo_by_path=pseudo_by_path)

    @staticmethod
    def _scc_groups(
        index: ViIndex,
        pseudo_by_path: dict[str, str],
        subvi_by_path: dict[str, str],
    ):
        graph = build_dependency_graph_from_subvi(index, subvi_by_path)
        return find_scc_groups(graph, index, pseudo_by_path)

    @staticmethod
    def _finalize_tree(tree: ViLogicTree, parsed_results: list) -> None:
        aggregate = aggregate_subvi_results(parsed_results)
        tree.total = len(tree.nodes_by_path)
        tree.succeeded = aggregate.succeeded
        tree.degraded = aggregate.degraded
        tree.failed = sum(
            1
            for node in tree.nodes_by_path.values()
            if node.status == AgentStatus.FAILED.value
        )
        tree.skipped = sum(
            1
            for node in tree.nodes_by_path.values()
            if node.status in {AgentStatus.SKIPPED.value, AgentStatus.CANCELED.value}
        )
        tree.max_depth_reached = max(
            (node.depth for node in tree.nodes_by_path.values()),
            default=0,
        )

    def _persist(self, tree: ViLogicTree, main_path: Path) -> None:
        identity = hashlib.sha256(str(main_path).lower().encode("utf-8")).hexdigest()[:10]
        artifact_stem = "{}_{}".format(main_path.stem, identity)
        json_path = logic_tree_path(self.output_root, artifact_stem)
        markdown_path = logic_tree_markdown_path(self.output_root, artifact_stem)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        tree.artifact_path = str(json_path)
        write_output_text(json_path,
            json.dumps(tree.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        write_output_text(markdown_path, tree.compact_text() + "\n", encoding="utf-8")
