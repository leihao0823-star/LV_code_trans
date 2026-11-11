"""Sealed Workbench cache materials; every consumer retains its normal admission gates."""

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from ..common.output import write_output_bytes
from ..application.context import AdmissionRejected
from ..lowering.report import LoweringReport
from ..workbench.errors import WorkbenchError
from .parallel_walk import _admit, _key
from .saved_graph_provider import SavedGraphArtifact
from .saved_graph_sdk import _digest, _fingerprint, _identity, _implementation


GRAPH_POINTER = "reports/saved_graph_sources.json"
_LIMIT = 64 * 1024 * 1024


def _publish(workspace, name, content, context=None):
    data = json.dumps(content, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()
    if len(data) > _LIMIT:
        return False
    if context is not None:
        context.scope.epoch()
    path = workspace.path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    write_output_bytes(path, data)
    if context is not None:
        context.scope.epoch()
    workspace.storage.seal_material(workspace.unit_id, path, data)
    return True


def _parser_key(provider):
    packages = sorted(provider.dependency_path.glob("*.dist-info"))
    pinned = {p.name: hashlib.sha256((p / "METADATA").read_bytes()).hexdigest()
              for p in packages if p.name.lower().startswith(("networkx-", "pillow-", "pydantic-", "pydantic_core-"))}
    return _digest({"implementation": _implementation(), "provider": provider.name,
                    "worker": str(provider.python_executable), "dependencies": str(provider.dependency_path),
                    "packages": pinned, "vilib": provider.vilib_root, "external_calls": provider.external_calls})


class SavedSources:
    def __init__(self, session):
        self.session = session
        self.old = {}
        self.origins = {}
        self.hits = 0
        self.old_root = None
        self.key = _parser_key(session.provider)

    def load(self, pointer):
        if pointer is None:
            return
        try:
            doc = json.loads(self.session.workspace.storage.read_sealed_material(pointer, limit=_LIMIT))
            if doc["schema"] != 1 or doc["key"] != self.key or len(doc["graphs"]) > self.session.max_nodes:
                return
            self.old_root = pointer.parent.parent
            self.origins = doc["origins"]
            self.old = doc["graphs"]
        except (ValueError, KeyError, OSError, TypeError, WorkbenchError):
            self.old = {}

    def get(self, path):
        current = self.session
        path = Path(path)
        identity = _identity(path, current._derived_members)
        raw = self.old.get(identity)
        if raw is None or current.cancelled:
            return None
        try:
            artifact = SavedGraphArtifact(**raw)
            archived = {}
            for source, digest in artifact.diagnostics["sources"].items():
                origin = self.origins.get(_key(source))
                real = Path(origin["archive"] if origin else source).resolve(strict=True)
                if not any(real == root or root in real.parents for root in current.provider.allowed_roots):
                    return None
                if origin:
                    # Never follow a member outside the leased unit.
                    Path(source).resolve(strict=True).relative_to(self.old_root)
                    archived[source] = origin
                if hashlib.sha256(Path(source).read_bytes()).hexdigest() != digest:
                    return None
            artifact = replace(artifact, diagnostics=dict(artifact.diagnostics, derived_members=archived))
            admitted = _admit(current, SimpleNamespace(workspace=SimpleNamespace(path=self.old_root)), artifact)
            if not admitted.ok or _key(admitted.vi_path) != _key(path):
                return None
            self.hits += 1
            admitted.diagnostics["cache"] = "persistent_source_verified"
            admitted.diagnostics.pop("worker", None)
            return admitted
        except (ValueError, OSError, KeyError, TypeError, WorkbenchError):
            return None

    def save(self, artifacts):
        session = self.session
        origins = session._derived_members
        return _publish(session.workspace, GRAPH_POINTER, {"schema": 1, "key": self.key,
            "origins": origins, "graphs": {_identity(key, origins): asdict(a) for key, a in artifacts.items()}})


@contextmanager
def borrow_saved_sources(session):
    if not session.persistent_sources:
        yield None
        return
    try:
        cache = SavedSources(session)
    except (OSError, ValueError):
        yield None
        return
    with session.workspace.storage.borrow_latest(GRAPH_POINTER, sealed=True) as pointer:
        cache.load(pointer)
        yield cache


class SavedEmissionCache:
    """Reuse only the generator value. Review, file writes and SDK admission still run."""

    def __init__(self, session, target, context, enabled):
        self.session = session
        self.context = context
        self.enabled = enabled
        self.name = "reports/saved_graph_emission_{}.json".format(target.value)
        self.target = target.value
        self.key = _implementation() if enabled else ""
        self._leases = ExitStack()
        self.previous = {}
        self.current = {}
        self.diagnostics = []

    def load(self):
        if not self.enabled:
            return
        storage = self.session.workspace.storage
        pointer = self._leases.enter_context(storage.borrow_latest(self.name, sealed=True))
        if pointer is None:
            return
        try:
            doc = json.loads(storage.read_sealed_material(pointer, limit=_LIMIT))
            if (doc["schema"], doc["target"], doc["implementation"]) != (1, self.target, self.key):
                return
            if len(doc["entries"]) > self.session.max_nodes:
                raise ValueError("Too many emission entries")
            self.previous = doc["entries"]
        except (ValueError, OSError, TypeError, KeyError, WorkbenchError):
            self.diagnostics.append("GRAPH_EMISSION_CACHE_REJECTED")

    def close(self):
        self._leases.close()

    def fingerprint(self, artifact, children):
        return _digest([self.target, _fingerprint(artifact, self.session._derived_members), children])

    def get(self, key, module):
        record = self.previous.get(key)
        if record is None:
            return None
        source, header, quality = record
        return source, header, deepcopy(quality), LoweringReport(module.vi_name, module.vi_path)

    def record(self, key, value):
        if self.enabled and value is not None:
            source, header, quality, lowering = value
            if lowering is not None and lowering.status == "SUCCESS" and not lowering.unsupported:
                self.current[key] = (source, header, deepcopy(quality))

    def save(self):
        if not self.current:
            return
        try:
            _publish(self.session.workspace, self.name, {"schema": 1, "target": self.target,
                "implementation": self.key, "entries": self.current}, self.context)
        except AdmissionRejected:
            raise
        except (OSError, ValueError, TypeError, WorkbenchError):
            self.diagnostics.append("GRAPH_EMISSION_CACHE_NOT_SAVED")
