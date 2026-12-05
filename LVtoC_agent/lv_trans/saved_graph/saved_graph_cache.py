"""Sealed Workbench cache materials; every consumer retains its normal admission gates."""

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

from ..common.output import write_output_bytes
from ..application.context import AdmissionRejected
from ..lowering.report import LoweringReport
from ..workbench.errors import WorkbenchError
from .parallel_walk import _admit, _key
from .saved_graph_provider import SavedGraphArtifact
from .saved_graph_sdk import _digest, _fingerprint, _identity, _implementation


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


class SavedSources:
    def __init__(self, session):
        self.session = session
        self.hits = 0
        from .._vendor.lvkit.text_encoding import labview_text_encoding
        from .saved_graph_reader import extra_vilib_roots

        provider = session.provider
        if session._parser_implementation is None:
            session._parser_implementation = _digest([_implementation(), provider.parser_environment()])
        self.key = _digest([session._parser_implementation, provider.name, provider.vilib_root,
                            provider.external_calls, labview_text_encoding(),
                            [str(root) for root in extra_vilib_roots(provider.allowed_roots)]])

    def _name(self, identity):
        return "reports/vi-{}.json".format(_digest([self.key, identity]))

    def get(self, path):
        current = self.session
        if current.cancelled:
            return None
        path = Path(path)
        identity = _identity(path, current._derived_members)
        name = self._name(identity)
        workspace = current.workspace
        local = workspace.path / name
        if local.is_file():
            with workspace.storage.lease(workspace.unit_id):
                return self._read(local, identity, path)
        with workspace.storage.borrow_latest(name, sealed=True) as pointer:
            if pointer is not None:
                return self._read(pointer, identity, path)
        return None

    def _read(self, pointer, identity, path):
        current = self.session
        old_root = pointer.parent.parent
        try:
            doc = json.loads(current.workspace.storage.read_sealed_material(pointer, limit=_LIMIT))
            if (doc["schema"], doc["key"], doc["identity"]) != (2, self.key, identity):
                return None
            artifact = SavedGraphArtifact(**doc["graph"])
            archived = {}
            for source, digest in artifact.diagnostics["sources"].items():
                origin = doc["origins"].get(_key(source))
                real = Path(origin["archive"] if origin else source).resolve(strict=True)
                if not any(real == root or root in real.parents for root in current.provider.allowed_roots):
                    return None
                if origin:
                    # Never follow a member outside the leased unit.
                    Path(source).resolve(strict=True).relative_to(old_root)
                    archived[source] = origin
                if hashlib.sha256(Path(source).read_bytes()).hexdigest() != digest:
                    return None
            artifact = replace(artifact, diagnostics=dict(artifact.diagnostics, derived_members=archived))
            admitted = _admit(current, SimpleNamespace(workspace=SimpleNamespace(path=old_root)), artifact)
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
        for path, artifact in artifacts.items():
            identity = _identity(path, origins)
            name = self._name(identity)
            if artifact.diagnostics.get("cache") == "source_verified" and (session.workspace.path / name).is_file():
                continue
            relevant = {}
            for source in artifact.diagnostics["sources"]:
                key = _key(source)
                if key in origins:
                    relevant[key] = origins[key]
            _publish(session.workspace, name, {"schema": 2, "key": self.key, "identity": identity,
                "origins": relevant, "graph": asdict(artifact)})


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
    yield cache


def saved_logic_view(session, path, raw):
    """Cache the complete verified model view, before question-specific excerpts."""
    from ..agent.report_pages import analysis_logic

    # The parser implementation includes generator code and the frozen backend.
    # Version the projection separately when its representation changes.
    # A sealed source hit may reorder JSON object keys. Array and instruction
    # order remain significant, including connector slots and case arms.
    try:
        key = _digest(["analysis-logic-v6", session._parser_implementation, sys.version_info[:3],
                       str(path), json.loads(raw)])
    except (ValueError, TypeError):
        return analysis_logic(str(path), raw)
    name = "reports/logic-{}.json".format(key)
    workspace = session.workspace
    storage = workspace.storage
    try:
        with storage.borrow_latest(name, sealed=True) as pointer:
            if pointer is not None:
                doc = json.loads(storage.read_sealed_material(pointer, limit=_LIMIT))
                if doc["key"] == key and all(isinstance(doc[k], str) and doc[k] for k in ("label", "logic")):
                    return doc["label"], doc["logic"]
    except (OSError, ValueError, KeyError, TypeError, WorkbenchError):
        pass
    label, logic = analysis_logic(str(path), raw)
    if logic and logic != raw and not session.cancelled:
        try:
            _publish(workspace, name, {"key": key, "label": label, "logic": logic})
        except (OSError, ValueError, WorkbenchError):
            pass  # Optional cache. The validated view still serves this request.
    return label, logic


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
