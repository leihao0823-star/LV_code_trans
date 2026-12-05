"""Bounded, request-owned readers for one saved-graph closure."""

from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from ..common.output import write_output_bytes
from ..extraction.models import ExtractionRequest
from ..workbench.errors import WorkbenchError


def _key(path):
    return str(Path(path).resolve()).lower()


def _relocate(value, aliases):
    if isinstance(value, str):
        path, separator, suffix = value.partition("::")
        return aliases.get(path.lower(), path) + separator + suffix
    if isinstance(value, dict):
        return {_relocate(k, aliases): _relocate(v, aliases) for k, v in value.items()}
    if isinstance(value, list):
        return [_relocate(v, aliases) for v in value]
    return value


def _relocate_ir(ir, aliases):
    from .saved_graph_ir import _digest

    relocated = _relocate(ir, aliases)
    if aliases and isinstance(ir, dict):
        for original, moved in zip(ir.get("body", []), relocated.get("body", [])):
            before = original.get("attrs", {})
            after = moved.get("attrs", {})
            graph = before.get("saved_graph")
            if graph is not None and graph != after["saved_graph"]:
                if before.get("graph_sha256") != _digest(graph):
                    raise ValueError("Saved graph digest mismatch before archive member relocation")
                after["graph_sha256"] = _digest(after["saved_graph"])
    return relocated


def _admit(session, provider, artifact):
    if not artifact.ok:
        return artifact
    aliases = {}
    origins = {}
    try:
        for raw, origin in artifact.diagnostics["derived_members"].items():
            member = Path(raw).resolve(strict=True)
            relative = member.relative_to(provider.workspace.path)
            kind = "vins" if Path(origin["archive"]).suffix.lower() == ".vi" else "llb"
            if relative.parts[:2] != ("cache", kind):
                raise ValueError("Invalid derived member location")
            archive = Path(origin["archive"]).resolve(strict=True)
            if sha256(archive.read_bytes()).hexdigest() != origin["archive_sha256"]:
                raise ValueError("Derived archive changed before coordinator acceptance")
            content = member.read_bytes()
            if sha256(content).hexdigest() != origin["sha256"]:
                raise ValueError("Derived member changed before coordinator acceptance")
            destination = session.workspace.path / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                if sha256(destination.read_bytes()).hexdigest() != origin["sha256"]:
                    raise ValueError("Conflicting derived archive member")
            else:
                write_output_bytes(destination, content)
            aliases[str(member).lower()] = str(destination)
            origins[_key(destination)] = origin
        updated = replace(artifact, vi_path=_relocate(artifact.vi_path, aliases), ir=_relocate_ir(artifact.ir, aliases),
                          diagnostics=_relocate(artifact.diagnostics, aliases))
        for path, digest in updated.diagnostics["sources"].items():
            if sha256(Path(path).read_bytes()).hexdigest() != digest:
                return session._failure(path, "SOURCE_CHANGED", "Saved source changed before closure acceptance", "accept")
        session._derived_members.update(origins)
        return updated
    except WorkbenchError as error:
        return session._failure(artifact.vi_path, "GRAPH_STORAGE_FAILED", str(error), "accept")
    except (OSError, ValueError, KeyError) as error:
        return session._failure(artifact.vi_path, "GRAPH_INVALID_REPLY", str(error), "accept")


def preload_closure(session, roots, authorize, cache, on_read=None, on_node=None):
    """Observe and authorize paths once before dispatch; coordinator alone admits IR."""
    owners = []
    storage = session.workspace.storage
    observed = {}
    try:
        try:
            for slot in range(session.parse_workers):
                workspace = storage.begin("{}-graph-reader-{}".format(session.workspace.unit_id, slot))
                try:
                    owner = session.provider.fork(workspace)
                    owner.open_reader()
                except BaseException:
                    storage.finish(workspace.unit_id, discard=True)
                    raise
                owners.append(owner)
                session._register_reader(owner)
        except WorkbenchError:
            # Optional scratch admission can fall back to the already admitted main owner.
            return observed
        available = deque(owners)
        active = {}
        scheduled = set()
        pending = deque(roots)

        def accept(path, artifact):
            observed[_key(path)] = artifact
            if on_node is not None:
                on_node(path, artifact.ok, len(observed))
            if artifact.ok:
                pending.extend(Path(p).resolve() for p in artifact.ir["callees"])
            if on_read is not None:
                on_read(len(observed))

        with ThreadPoolExecutor(max_workers=len(owners)) as pool:
            try:
                while (pending or active) and not session.cancelled:
                    while pending and available and len(scheduled) < session.max_nodes and not session.cancelled:
                        path = pending.popleft()
                        key = _key(path)
                        if key in scheduled:
                            continue
                        authorize(path)
                        scheduled.add(key)
                        if key in session._cache:
                            accept(path, session.extract(ExtractionRequest(path)))
                            continue
                        cached = cache.get(path) if cache is not None else None
                        if cached is not None:
                            accept(path, cached)
                            continue
                        if session.derived_origin(path) is not None:
                            accept(path, session.extract(ExtractionRequest(path)))
                            continue
                        owner = available.popleft()
                        owner.allowed_roots = tuple(dict.fromkeys(owner.allowed_roots + session.provider.allowed_roots))
                        session.worker_requests += 1
                        active[pool.submit(owner.extract, ExtractionRequest(path))] = (path, owner)
                    if not active:
                        break
                    ready, _ = wait(active, return_when=FIRST_COMPLETED)
                    # For identical completions, keep the dispatch order.
                    for future in [f for f in active if f in ready]:
                        path, owner = active.pop(future)
                        artifact = _admit(session, owner, future.result())
                        accept(path, artifact)
                        if not owner.can_read():
                            session.request_cancel()
                            break
                        available.append(owner)
            finally:
                # Authorization or coordinator failure can unwind while peers run.
                for _, owner in active.values():
                    owner.request_cancel()
    finally:
        for owner in owners:
            owner.close_reader()
            storage.finish(owner.workspace.unit_id, discard=True,
                           released=lambda owner=owner: not owner.resource_observation().pending)
        session._prune_readers()
    return observed
