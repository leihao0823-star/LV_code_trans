"""Saved VI parsing with a request-owned thread in the application process."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
from importlib.metadata import PackageNotFoundError, distribution
import json
import sys
import threading
import time
import uuid

from ..workbench.errors import WorkbenchError
from .saved_graph_provider import WorkerObservation, _SavedGraphProvider
from .saved_graph_reader import read_saved_graph


class InProcessSavedGraphProvider(_SavedGraphProvider):
    # Graph builds share process-wide rule hooks. Queue sibling VIs before
    # starting their individual read deadlines.
    max_parallel_readers = 1

    def __init__(self, **options):
        super().__init__(**options)
        self._thread = None
        self.authorize_dependency = None
        self.reset_read_cache()

    def reset_read_cache(self):
        from .._vendor.lvkit.cache_paths import ConnectorXmlCache

        self._connectors = OrderedDict()
        self._connector_xml = ConnectorXmlCache()

    def fork(self, workspace):
        reader = type(self)(workspace=workspace, allowed_roots=self.allowed_roots,
                            vilib_root=self.vilib_root, external_calls=self.external_calls,
                            timeout_seconds=self.timeout_seconds, max_response_bytes=self.max_response_bytes)
        reader.authorize_dependency = self.authorize_dependency
        return reader

    def parser_environment(self):
        runtime = {"transport": "host", "python": sys.version, "packages": {}}
        if getattr(sys, "frozen", False):
            # The executable and bundled resource hashes already bind the parser.
            return runtime
        for name in ("networkx", "Pillow", "pydantic", "pydantic-core", "eval-type-backport", "importlib-resources"):
            try:
                metadata = distribution(name).read_text("METADATA")
            except PackageNotFoundError:
                metadata = None
            runtime["packages"][name] = hashlib.sha256(metadata.encode("utf-8")).hexdigest() if metadata else None
        return runtime

    def open_reader(self):
        """The lane already owns its connector cache."""

    def close_reader(self):
        self.request_cancel()

    def can_read(self):
        return not self.resource_observation().pending

    def resource_observation(self):
        with self._state_lock:
            pending = self._active or (self._thread is not None and self._thread.is_alive())
        return WorkerObservation(True, pending)

    def _extract(self, path):
        from .direct_graph_frontend import GraphFrontendError

        deadline = time.monotonic() + self.timeout_seconds
        request_id = uuid.uuid4().hex
        original = hashlib.sha256(path.read_bytes()).hexdigest()
        cache = self.workspace.path / "cache"
        cache.mkdir(exist_ok=True)
        payload = {"protocol": 1, "request_id": request_id, "vi_path": str(path),
                   "cache": str(cache), "allowed_roots": [str(root) for root in self.allowed_roots],
                   "vilib_root": self.vilib_root, "external_calls": self.external_calls}

        def interrupted():
            if self.cancelled:
                return "CANCELED", "Saved graph request canceled"
            if time.monotonic() >= deadline:
                return "GRAPH_TIMEOUT", "Saved graph read exceeded its deadline"
            return None

        def checkpoint():
            issue = interrupted()
            if issue is not None:
                code, detail = issue
                raise GraphFrontendError(code, path, None, detail)

        response = []

        def execute():
            try:
                from .._vendor.lvkit import staging
                from .._vendor.lvkit.cache_paths import temporary_xml_slots

                with self.workspace.storage.temporary_outputs(self.workspace.unit_id) as cleanup:
                    cleanup.callback(staging.release_cache, cache)
                    cleanup.enter_context(temporary_xml_slots(cache, self._connector_xml, path))
                    options = {}
                    authorize_read = self.authorize_dependency
                    if authorize_read is not None:
                        def authorize(dependency):
                            checkpoint()
                            if not authorize_read(dependency):
                                return False
                            if dependency not in self.allowed_roots:
                                self.allowed_roots += (dependency,)
                            return True
                        options["authorize_dependency"] = authorize
                    result = read_saved_graph(payload, self._connectors, checkpoint=checkpoint, **options)
                    checkpoint()
                    raw = json.dumps(result, ensure_ascii=True, allow_nan=False,
                                     separators=(",", ":")).encode("ascii")
                response.append(raw)
            except WorkbenchError as error:
                response.append(("GRAPH_STORAGE_FAILED", str(error), "storage"))
            except GraphFrontendError as error:
                detail = error.diagnostic
                result = {"protocol": 1, "request_id": request_id, "ok": False, "diagnostic": detail}
                response.append(json.dumps(result, ensure_ascii=True).encode("ascii"))
            except Exception as error:
                response.append(("GRAPH_WORKER_FAILED", "{}: {}".format(type(error).__name__, error), "graph"))

        self.workspace.checkpoint()
        issue = interrupted()
        if issue is not None:
            return self._failure(path, *issue, "admission")
        with self._state_lock:
            thread = threading.Thread(target=execute, name="saved-vi-parser", daemon=False)
            self._thread = thread
            thread.start()
        while thread.is_alive():
            issue = interrupted()
            if issue is not None:
                return self._failure(path, *issue, "parse")
            thread.join(min(0.02, max(0, deadline - time.monotonic())))

        issue = interrupted()
        if issue is not None:
            return self._failure(path, *issue, "parse")
        if not response:
            return self._failure(path, "GRAPH_WORKER_FAILED", "Saved graph reader returned no result", "graph")
        raw = response[0]
        if isinstance(raw, tuple):
            return self._failure(path, *raw)
        if len(raw) > self.max_response_bytes:
            return self._failure(path, "GRAPH_RESPONSE_LIMIT", "Saved graph result exceeded the response limit", "accept")
        self.workspace.checkpoint()
        result = self._accept(path, original, request_id, raw)
        issue = interrupted()
        return self._failure(path, *issue, "accept") if issue is not None else result
