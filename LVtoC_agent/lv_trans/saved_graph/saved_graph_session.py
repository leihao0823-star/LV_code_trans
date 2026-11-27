"""Request-scoped, source-checked saved IR and enabled-call closure."""

from __future__ import annotations

from collections import OrderedDict, deque
from copy import deepcopy
import hashlib
import json
import threading
from pathlib import Path

from ..agents.contracts import ViCallNode, ViLogicTree
from ..application.ports import ResourceOwner
from ..extraction.models import ExtractionRequest
from ..ir.serialize import module_from_dict


class SavedGraphSession(ResourceOwner):
    name = "lvkit_saved_graph"

    def __init__(self, provider, *, max_cache_bytes=64 * 1024 * 1024, max_nodes=512, parse_workers=1, persistent_sources=False):
        if max_cache_bytes <= 0 or max_nodes <= 0:
            raise ValueError("Positive cache and closure limits required")
        self.provider = provider
        self.select_library = None
        self.workspace = provider.workspace
        self.max_cache_bytes = max_cache_bytes
        self.max_nodes = max_nodes
        self._cache = OrderedDict()
        self._cache_bytes = 0
        self.worker_requests = 0
        self.cache_hits = 0
        self._derived_members = {}
        self.persistent_sources = persistent_sources
        self.persisted_hits = 0
        self._parser_implementation = None
        self.parse_workers = max(1, min(4, int(parse_workers), getattr(provider, "max_parallel_readers", 4)))
        self._readers = []
        self._reader_lock = threading.Lock()

    def _register_reader(self, owner):
        with self._reader_lock:
            self._readers.append(owner)
            if self.cancelled:
                owner.request_cancel()

    def _prune_readers(self):
        with self._reader_lock:
            self._readers = [owner for owner in self._readers if owner.resource_observation().pending]

    def refresh_sources(self):
        """Honor an explicit reread without deleting other requests' material."""
        self.persistent_sources = False
        reset = getattr(self.provider, "reset_read_cache", None)
        if reset is not None:
            reset()
        self._cache.clear()
        self._cache_bytes = 0

    def derived_origin(self, path):
        """Only worker-bound members of an unchanged archive may inherit access."""
        origin = self._derived_members.get(str(Path(path).resolve()).lower())
        if origin is None:
            return None
        with self.workspace.storage.lease(self.workspace.unit_id):
            if (hashlib.sha256(Path(path).read_bytes()).hexdigest() != origin["sha256"]
                    or hashlib.sha256(Path(origin["archive"]).read_bytes()).hexdigest() != origin["archive_sha256"]):
                raise ValueError("SOURCE_CHANGED: derived archive member")
        return deepcopy(origin)

    @property
    def cancelled(self):
        return self.provider.cancelled

    def resource_ledger(self):
        return self.provider.resource_ledger()

    def resource_observation(self):
        observed = self.provider.resource_observation()
        with self._reader_lock:
            pending = any(owner.resource_observation().pending for owner in self._readers)
        if not pending:
            return observed
        from .saved_graph_provider import WorkerObservation
        return WorkerObservation(observed.supported, True)

    def capture_resource_cancel(self):
        return self.request_cancel

    def request_cancel(self):
        self.provider.request_cancel()
        with self._reader_lock:
            for owner in self._readers:
                owner.request_cancel()

    def _failure(self, *args, **kwargs):
        return self.provider._failure(*args, **kwargs)

    def extract(self, request):
        activity = self.workspace.storage.begin_activity()
        try:
            with self.workspace.storage.lease(self.workspace.unit_id):
                return self._extract(request)
        finally:
            activity.finish(released=lambda: not self.resource_observation().pending)

    def _extract(self, request):
        path = request.resolved_vi_path
        if self.cancelled:
            return self._failure(path, "CANCELED", "Canceled cache read", "cache")
        if request.need_pic or request.options:
            return self.provider.extract(request)
        try:
            origin = self.derived_origin(path)
        except (OSError, ValueError) as error:
            return self._failure(path, "SOURCE_CHANGED", str(error), "derived_member")
        key = str(path).lower()
        cached = self._cache.pop(key, None)
        if cached:
            artifact, size = cached
            self._cache_bytes -= size
            try:
                fresh = all(hashlib.sha256(Path(p).read_bytes()).hexdigest() == digest
                            for p, digest in artifact.diagnostics["sources"].items())
            except OSError:
                fresh = False
            if not fresh:
                return self._failure(path, "SOURCE_CHANGED", "Request-scoped saved source changed", "cache")
            if fresh and not self.cancelled:
                self._cache[key] = cached
                self._cache_bytes += size
                self.cache_hits += 1
                result = deepcopy(artifact)
                result.diagnostics["cache"] = "source_verified"
                return result
        self.worker_requests += 1
        result = self.provider.extract(request)
        if result.ok and not self.cancelled:
            if origin is not None:
                try:
                    self.derived_origin(path)
                except (OSError, ValueError) as error:
                    return self._failure(path, "SOURCE_CHANGED", str(error), "derived_member")
                result.diagnostics["sources"][origin["archive"]] = origin["archive_sha256"]
            self._derived_members.update({str(Path(p).resolve()).lower(): deepcopy(origin)
                for p, origin in result.diagnostics.get("derived_members", {}).items()})
            self._remember(key, result)
        return result

    def _remember(self, key, result):
        existing = self._cache.pop(key, None)
        if existing:
            self._cache_bytes -= existing[1]
        size = len(json.dumps(result.ir).encode("utf-8"))
        while self._cache and self._cache_bytes + size > self.max_cache_bytes:
            _, (_, evicted_size) = self._cache.popitem(last=False)
            self._cache_bytes -= evicted_size
        if size <= self.max_cache_bytes:
            self._cache[key] = (deepcopy(result), size)
            self._cache_bytes += size

    def walk(self, roots, *, authorize=lambda p: p, on_read=None, on_node=None):
        """Return artifacts and a schema-v2 tree; never guess a callee by name."""
        roots = [Path(p).resolve() for p in roots]
        result = self._walk(roots, authorize, on_read, on_node)
        if self.select_library is None or self.cancelled:
            return result
        missing = [issue for artifact in result[0].values() for issue in artifact.errors
                   if issue.get("code") in ("VILIB_ROOT_UNCONFIGURED", "VILIB_DEPENDENCY_MISSING")]
        if not missing:
            return result
        select = self.select_library
        self.select_library = None  # One prompt per request, including cancellation or invalid input.
        selected = select()
        if not selected or self.cancelled:
            return result
        folder = Path(selected)
        library = folder if folder.name.casefold() == "vi.lib" else folder / "vi.lib"
        if not library.is_absolute() or not library.is_dir():
            for issue in missing:
                issue["message"] = "所选目录未找到 vi.lib：" + str(library) + "。" + issue.get("message", "")
            return result
        library = library.resolve()
        if self.provider.vilib_root and Path(self.provider.vilib_root) == library:
            return result
        self.provider.vilib_root = str(library)
        if library not in self.provider.allowed_roots:
            self.provider.allowed_roots += (library,)
        self.refresh_sources()
        return self._walk(roots, authorize, on_read, on_node)

    def _walk(self, roots, authorize, on_read, on_node):
        tree = ViLogicTree(str(roots[0]) if roots else "", self.workspace.unit_id)
        pending = deque((p, 0) for p in roots)
        artifacts, names, external = {}, {}, []
        activity = self.workspace.storage.begin_activity()
        try:
            from .saved_graph_cache import borrow_saved_sources
            with borrow_saved_sources(self) as cache:
                observed = {}
                if self.parse_workers > 1 and callable(getattr(self.provider, "fork", None)):
                    from .parallel_walk import preload_closure
                    observed = preload_closure(self, roots, authorize, cache, on_read, on_node)
                read_count = len(observed)
                while pending:
                    path, depth = pending.popleft()
                    key = str(path).lower()
                    if key in artifacts:
                        continue
                    if len(artifacts) >= self.max_nodes:
                        tree.truncated_reason = "GRAPH_NODE_LIMIT"
                        break
                    artifact = observed.get(key)
                    if artifact is None:
                        authorize(path)
                        artifact = cache.get(path) if cache is not None and key not in self._cache else None
                        if artifact is None:
                            artifact = self.extract(ExtractionRequest(path))
                        read_count += 1
                        if on_read is not None:
                            on_read(read_count)
                    if artifact.ok and not self.cancelled and (key in observed or key not in self._cache):
                        self._remember(key, artifact)
                    if artifact.ok:
                        module = module_from_dict(artifact.ir)
                        entry = module.body[0].attrs["entry"]
                        if entry in names and names[entry] != key:
                            artifact = self._failure(path, "GRAPH_MODULE_COLLISION", entry, "closure")
                        else:
                            names[entry] = key
                    artifacts[key] = artifact
                    if on_node is not None and key not in observed:
                        on_node(path, artifact.ok, read_count)
                    node = ViCallNode(str(path), path.name, depth=depth)
                    node.extraction_diagnostics = artifact.errors
                    node.status = "succeeded" if artifact.ok else "failed"
                    node.extraction_status = node.parse_status = node.status
                    if artifact.ok:
                        node.dependencies = list(module.callees)
                        node.resolved_children = list(module.callees)
                        node.interface = {"terminals": artifact.ir["terminals"],
                                          "connector_bindings": module.body[0].attrs["connector_bindings"]}
                        saved_graph = module.body[0].attrs["saved_graph"]
                        if saved_graph.get("runtime_requirements"):
                            node.interface["runtime_requirements"] = saved_graph["runtime_requirements"]
                        stat = path.stat()
                        node.source_fingerprint = {"sha256": module.body[0].attrs["source_sha256"],
                                                   "mtime_ns": stat.st_mtime_ns, "size": stat.st_size}
                        node.semantic_summary = "Saved graph IR; enabled diagrams only"
                        external.extend(saved_graph.get("external_calls", []))
                        pending.extend((Path(p).resolve(), depth + 1) for p in module.callees)
                    else:
                        codes = [e["code"] for e in artifact.errors]
                        node.diagnostics = codes
                        if "GRAPH_TIMEOUT" in codes:
                            node.status = "timed_out"
                        if "CANCELED" in codes:
                            node.status = "canceled"
                    tree.nodes_by_path[key] = node
                    tree.edges[key] = [str(Path(p).resolve()).lower() for p in node.dependencies]
                    tree.max_depth_reached = max(tree.max_depth_reached, depth)
                    if self.cancelled or self.resource_observation().pending:
                        tree.truncated_reason = "CANCELED" if self.cancelled else "GRAPH_OWNER_PENDING"
                        break
                tree.total = len(artifacts)
                tree.succeeded = sum(a.ok for a in artifacts.values())
                tree.failed = tree.total - tree.succeeded
                if cache is not None:
                    self.persisted_hits += cache.hits
                    if not self.cancelled and not tree.failed and not tree.truncated_reason:
                        from ..workbench.errors import WorkbenchError
                        try:
                            cache.save(artifacts)
                        except (ValueError, OSError, TypeError, WorkbenchError):
                            # Cache admission is optional; the already verified closure remains usable.
                            pass
                return artifacts, tree, external
        finally:
            activity.finish(released=lambda: not self.resource_observation().pending)
