"""Managed persistent SDK candidates, revalidated before request-local consumption."""

import hashlib
import json
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
import uuid

from ..common.atomic import atomic_write_text
from ..common.output import write_output_bytes
from ..application.context import AdmissionRejected
from ..sdk.library import SDKLibrary
from ..types.naming import vi_to_function_name
from ..bridge.agent import TargetLanguage
from ..registry.hashing import GENERATOR_VERSION


POINTER = "reports/saved_graph_sdk.json"
MAX_CODE_BYTES = 64 * 1024 * 1024


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                     allow_nan=False).encode("utf-8")).hexdigest()


def _implementation():
    import sys
    root = Path(__file__).resolve().parents[1]
    files = sorted({p for folder in ("saved_graph", "codegen", "ir", "types", "sdk")
                    for p in (root / folder).glob("*") if p.suffix in (".py", ".h", ".lvkit")})
    identity = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    if getattr(sys, "frozen", False):
        # The backend executable contains PyInstaller's compiled parser modules.
        identity["backend"] = hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest()
    vendor = root / "_vendor"
    for p in vendor.rglob("*"):
        if p.is_file() and (p.suffix in (".py", ".json") or p.name.startswith(("LICENSE", "NOTICE"))):
            identity[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return _digest(identity)


def _identity(path, origins):
    key = str(Path(path).resolve()).lower()
    origin = origins.get(key)
    if origin:
        return "llb:" + str(Path(origin["archive"]).resolve()).lower() + "::" + origin["member"]
    return key


def _fingerprint(artifact, origins):
    ir = deepcopy(artifact.ir)
    identities = {key: _identity(key, origins) for key in origins}

    def metadata(value):
        if isinstance(value, list):
            return [metadata(v) for v in value]
        if isinstance(value, dict):
            return {metadata(k): metadata(v) for k, v in value.items()}
        if isinstance(value, str):
            for path, identity in identities.items():
                if value.lower() == path:
                    return identity
                if value.lower().startswith(path + "::"):
                    return identity + value[len(path):]
        return value

    ir["vi_path"] = _identity(ir["vi_path"], origins)
    ir["callees"] = [_identity(p, origins) for p in ir["callees"]]
    attrs = metadata(ir["body"][0]["attrs"])
    # This hash includes temporary member paths; canonical metadata remains bound.
    attrs.pop("graph_sha256", None)
    ir["body"][0]["attrs"] = attrs
    sources = {_identity(p, origins): sha for p, sha in artifact.diagnostics["sources"].items()}
    return _digest({"ir": ir, "sources": sources})


class SavedGraphSharedSDK:
    def __init__(self, session, context):
        self.session = session
        self.workspace = session.workspace
        self.context = context
        self.sdk = SDKLibrary()
        self.origins = {}
        self.artifacts = {}
        self.used = set()
        self.diagnostics = []
        self.status = "not_saved"
        self._leases = ExitStack()
        self._implementation = _implementation()

    def close(self):
        self._leases.close()

    @staticmethod
    def _member(root, relative):
        member = Path(relative)
        if member.is_absolute() or ".." in member.parts or not member.parts:
            raise ValueError("GRAPH_SHARED_SDK_PATH")
        path = root / member
        current = path
        while current != root:
            if current.is_symlink() or getattr(current.lstat(), "st_file_attributes", 0) & 1024:
                raise ValueError("GRAPH_SHARED_SDK_REPARSE")
            current = current.parent
        path.resolve().relative_to(root.resolve())
        return path

    def _validate(self, artifact, path, code):
        self.context.scope.epoch()
        if self.session.cancelled or path.read_bytes() != code.encode("utf-8"):
            raise ValueError("GRAPH_SHARED_SDK_CHANGED")
        for source, expected in artifact.diagnostics["sources"].items():
            if hashlib.sha256(Path(source).read_bytes()).hexdigest() != expected:
                raise ValueError("SOURCE_CHANGED")

    def load(self, artifacts):
        self.artifacts = artifacts
        for key, artifact in artifacts.items():
            origin = self.session.derived_origin(Path(artifact.vi_path))
            if origin:
                self.origins[key] = origin
        pointer = self._leases.enter_context(self.workspace.storage.borrow_latest(POINTER))
        if pointer is None:
            return
        try:
            if pointer.stat().st_size > 4 * 1024 * 1024:
                raise ValueError("GRAPH_SHARED_SDK_LIMIT")
            manifest = json.loads(pointer.read_text(encoding="utf-8"))
            if (manifest["schema"] != 2 or manifest["generator"] != GENERATOR_VERSION
                    or manifest["implementation"] != self._implementation):
                raise ValueError("GRAPH_SHARED_SDK_VERSION")
            old_root = pointer.parent.parent
            root = self._member(old_root, manifest["directory"])
            files = manifest["files"]
            if type(files) is not dict or len(files) > 2048:
                raise ValueError("GRAPH_SHARED_SDK_LIMIT")
            total = 0
            for name, expected in files.items():
                path = self._member(root, name)
                total += path.stat().st_size
                if total > MAX_CODE_BYTES or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                    raise ValueError("GRAPH_SHARED_SDK_BYTES")
            actual = {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}
            if actual != set(files):
                raise ValueError("GRAPH_SHARED_SDK_MANIFEST")
            for key, artifact in artifacts.items():
                if not artifact.ok:
                    continue
                record = manifest["entries"].get(_identity(key, self.origins))
                if record is None or record["fingerprint"] != _fingerprint(artifact, self.origins):
                    continue
                relative = record["code"]
                if relative not in files:
                    raise ValueError("GRAPH_SHARED_SDK_MANIFEST")
                path = self._member(root, relative)
                code = path.read_bytes().decode("utf-8")
                metadata = dict(artifact.ir, source_file=str(path),
                                function_name=vi_to_function_name(Path(artifact.vi_path), TargetLanguage.PYTHON))
                self.sdk.prepare_converted_vi(artifact.vi_path, metadata, code,
                    validate=lambda a=artifact, p=path, c=code: self._validate(a, p, c),
                    context=self.context).commit()
            # Reject mutations between manifest verification and SDK decoding.
            for name, expected in files.items():
                if hashlib.sha256(self._member(root, name).read_bytes()).hexdigest() != expected:
                    raise ValueError("GRAPH_SHARED_SDK_CHANGED")
        except AdmissionRejected:
            raise
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            self.sdk = SDKLibrary()
            self.diagnostics.append({"code": "GRAPH_SHARED_SDK_REJECTED", "detail": str(error)})

    def dependency_code(self, key, current_code):
        code = self.sdk.converted_python.get(key)
        if code is None or code != current_code:
            return current_code
        path = Path(self.sdk.converted_functions[key]["source_file"])
        self._validate(self.artifacts[key], path, code)
        self.used.add(key)
        return code

    def save(self, sdk):
        self.context.scope.epoch()
        if self.session.cancelled:
            raise ValueError("GRAPH_SHARED_SDK_CANCELED")
        relative = Path("sdk") / uuid.uuid4().hex
        directory = self.workspace.path / relative
        (directory / "converted_python").mkdir(parents=True)
        # The current accepted IR supplies the interface at load time. The
        # private snapshot only needs code and its source/dependency identity.
        files = {}
        entries = {}
        total = 0
        for index, (key, code) in enumerate(sorted(sdk.converted_python.items())):
            artifact = self.artifacts[key]
            self._validate(artifact, Path(sdk.converted_functions[key]["source_file"]), code)
            data = code.encode("utf-8")
            total += len(data)
            if total > MAX_CODE_BYTES:
                raise ValueError("GRAPH_SHARED_SDK_LIMIT")
            member = str(Path("converted_python") / "{:03d}.py".format(index))
            write_output_bytes(directory / member, data)
            files[member] = hashlib.sha256(data).hexdigest()
            entries[_identity(key, self.origins)] = {
                "code": member, "fingerprint": _fingerprint(artifact, self.origins)}
        manifest = {"schema": 2, "generator": GENERATOR_VERSION,
                    "implementation": self._implementation, "directory": str(relative),
                    "entries": entries, "files": files, "qualification": "candidate_only"}
        self.context.scope.epoch()
        @contextmanager
        def guard():
            with self.context.ledger._lock:
                self.context.scope.epoch()
                if self.session.cancelled:
                    raise ValueError("GRAPH_SHARED_SDK_CANCELED")
                yield

        atomic_write_text(self.workspace.path / POINTER, json.dumps(manifest, ensure_ascii=True),
                          commit_guard=guard)
        self.status = "saved"

    def receipt(self):
        return {"status": self.status, "loaded": len(self.sdk.converted_python),
                "used": len(self.used), "diagnostics": self.diagnostics,
                "qualification": "fresh_generation_and_quality_required"}
