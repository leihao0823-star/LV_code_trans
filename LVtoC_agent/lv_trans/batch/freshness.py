"""Source-bound extraction and file evidence, independent of batch execution."""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Optional

from ..registry.hashing import canonical_path_key, sha256_text

EXTRACTION_SCHEMA_VERSION = 1
MANIFEST_SCHEMA_VERSION = 1


class ReuseDecision(str, Enum):
    VALIDATED_RESUME = "validated_resume"
    REGISTRY_REUSED = "registry_reused"
    REBUILT = "rebuilt"
    FORCED = "forced"
    NOT_ELIGIBLE = "not_eligible"


@dataclass(frozen=True)
class FreshnessResult:
    candidate: bool = False
    eligible: bool = False
    reasons: tuple = ()
    decision: str = "not_eligible"

    @property
    def fresh(self) -> bool:
        return self.eligible

    @property
    def is_fresh(self) -> bool:
        return self.eligible

    def to_dict(self) -> dict:
        return {"candidate": self.candidate, "eligible": self.eligible,
                "reasons": list(self.reasons), "decision": getattr(self.decision, "value", self.decision)}


@dataclass(frozen=True)
class SourceIdentity:
    path_key: str
    size: int
    mtime_ns: int
    sha256: str

    @classmethod
    def capture(cls, path: Path) -> "SourceIdentity":
        _, path_key, observed, digest = _capture_file(Path(path))
        return cls(path_key, observed.st_size, observed.st_mtime_ns, digest)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ManifestFile:
    path: str
    sha256: str
    size: int

    @classmethod
    def capture(cls, path: Path) -> "ManifestFile":
        resolved, _, observed, digest = _capture_file(Path(path))
        return cls(str(resolved), digest, observed.st_size)

    def to_dict(self) -> dict:
        return asdict(self)


class _FileChangedError(OSError):
    pass


def _file_state(observed: os.stat_result) -> tuple:
    if not observed.st_ino:
        raise OSError("File identity unavailable")
    return (observed.st_dev, observed.st_ino, stat.S_IFMT(observed.st_mode),
            observed.st_size, observed.st_mtime_ns, observed.st_ctime_ns)


def _resolve_file_path(path: Path) -> tuple[Path, str]:
    try:
        resolved = path.resolve()
        return resolved, canonical_path_key(resolved)
    except RuntimeError as exc:
        raise OSError("Source path could not be resolved") from exc


def _capture_file(path: Path, *, retain_bytes: bool = False) -> tuple:
    """Observe one regular file; optionally return the same hashed bytes.

    Default hashing remains streaming. Retained bytes are only a local snapshot,
    not a source receipt, lock or production qualification.
    """
    resolved, path_key = _resolve_file_path(path)
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise OSError("Source is not a regular file")
    initial = _file_state(before)
    digest = hashlib.sha256()
    size = 0
    chunks = [] if retain_bytes else None
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if _file_state(opened) != initial:
            raise _FileChangedError("Source changed while hashing")
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
            size += len(chunk)
            if chunks is not None:
                chunks.append(chunk)
        observed = os.fstat(stream.fileno())
        if _file_state(observed) != initial or size != observed.st_size:
            raise _FileChangedError("Source changed while hashing")
    current, current_key = _resolve_file_path(path)
    after = path.stat()
    if (current != resolved or current_key != path_key
            or _file_state(after) != initial):
        raise _FileChangedError("Source changed while hashing")
    result = (resolved, path_key, observed, digest.hexdigest())
    return result if chunks is None else result + (b"".join(chunks),)


def make_extraction_record(vi_path: Path, pseudo: str, subvi: str, *,
                           producer: str = "advisor", producer_version: str = "1",
                           source_identity: Optional[Any] = None) -> dict:
    identity = source_identity or SourceIdentity.capture(Path(vi_path))
    if isinstance(identity, SourceIdentity):
        identity = identity.to_dict()
    if identity.get("path_key") != canonical_path_key(vi_path):
        raise ValueError("Extraction source identity does not match VI path")
    return {"schema_version": EXTRACTION_SCHEMA_VERSION,
            "vi_path": str(Path(vi_path).resolve()), "source_identity": dict(identity),
            "pseudo_code": pseudo, "subvi_info": subvi,
            "pseudo_hash": sha256_text(pseudo), "subvi_hash": sha256_text(subvi),
            "producer": producer, "producer_version": producer_version}


def validate_extraction_record(record: Any, vi_path: Path) -> FreshnessResult:
    if not isinstance(record, Mapping):
        return FreshnessResult(reasons=("extract_record_invalid",))
    reasons = []
    if type(record.get("schema_version")) is not int or record.get("schema_version") != EXTRACTION_SCHEMA_VERSION:
        reasons.append("schema_unsupported")
    identity = record.get("source_identity")
    if not isinstance(identity, Mapping):
        reasons.append("source_identity_missing")
    else:
        try:
            current = SourceIdentity.capture(Path(vi_path)).to_dict()
            if any(identity.get(key) != value for key, value in current.items()):
                reasons.append("source_changed")
        except (OSError, ValueError, TypeError):
            reasons.append("source_unavailable")
    try:
        if not record.get("vi_path") or canonical_path_key(record["vi_path"]) != canonical_path_key(vi_path):
            reasons.append("source_path_mismatch")
    except (OSError, ValueError, TypeError):
        reasons.append("source_path_mismatch")
    for field, hash_field in (("pseudo_code", "pseudo_hash"), ("subvi_info", "subvi_hash")):
        value = record.get(field)
        if not isinstance(value, str) or record.get(hash_field) != sha256_text(value):
            reasons.append(hash_field + "_changed")
    if not record.get("pseudo_code"):
        reasons.append("extract_empty")
    if record.get("errors") or record.get("error") or record.get("ok") is False:
        reasons.append("extract_failed")
    if not record.get("producer") or not record.get("producer_version"):
        reasons.append("extract_provenance_missing")
    return FreshnessResult(True, not reasons, tuple(dict.fromkeys(reasons)),
                           "validated_resume" if not reasons else "not_eligible")


def build_manifest(target: str, source_file: Path, header_file: Optional[Path] = None,
                   **extra_files: Path) -> dict:
    target = str(getattr(target, "value", target)).lower()
    if target not in ("python", "c"):
        raise ValueError("Unknown manifest target: %r" % target)
    files = {"source": ManifestFile.capture(source_file).to_dict()}
    if target == "c" and header_file is None:
        raise ValueError("C manifest requires a header")
    if header_file is not None:
        files["header"] = ManifestFile.capture(header_file).to_dict()
    files.update({role: ManifestFile.capture(path).to_dict() for role, path in extra_files.items()})
    return files


def validate_manifest(files: Any, target: str) -> FreshnessResult:
    target = str(getattr(target, "value", target)).lower()
    if target not in ("python", "c"):
        return FreshnessResult(reasons=("artifact_target_mismatch",))
    if not isinstance(files, Mapping) or not files:
        return FreshnessResult(reasons=("manifest_missing",))
    reasons = []
    for role in (("source", "header") if target == "c" else ("source",)):
        if role not in files:
            reasons.append("artifact_%s_missing" % role)
    for role, ref in sorted(files.items()):
        if not isinstance(ref, Mapping) or not ref.get("path") or not ref.get("sha256"):
            reasons.append("manifest_file_invalid")
            continue
        try:
            path = Path(ref["path"])
            if not path.is_file():
                reasons.append("artifact_%s_missing" % role)
            else:
                identity = SourceIdentity.capture(path)
                if identity.sha256 != ref["sha256"] or identity.size != ref.get("size"):
                    reasons.append("artifact_hash_changed")
        except _FileChangedError:
            reasons.append("artifact_hash_changed")
        except (OSError, TypeError, ValueError):
            reasons.append("artifact_%s_missing" % role)
    return FreshnessResult(True, not reasons, tuple(dict.fromkeys(reasons)),
                           "validated_resume" if not reasons else "not_eligible")


def resolve_source_dependencies(references, project_paths) -> tuple:
    """Resolve current calls without an absolute-path-to-stem fallback."""
    paths = [Path(path).resolve() for path in project_paths]
    resolved, unresolved = {}, []
    for raw in sorted(set(references)):
        candidate = Path(raw)
        if candidate.is_absolute():
            # Retain absent/external identities: callers require current proof.
            resolved[canonical_path_key(candidate)] = candidate.resolve()
            continue
        suffix = str(candidate).replace("\\", "/").lower()
        matches = [path for path in paths if canonical_path_key(path).endswith("/" + suffix)]
        if len(matches) == 1:
            resolved[canonical_path_key(matches[0])] = matches[0]
        else:
            unresolved.append(raw)
    return list(resolved.values()), unresolved


def ai_policy_identity(runtime, *, quality_gate=None) -> dict:
    """Only output-affecting nonsecret policy; never serialize credentials/endpoints."""
    from ..registry.hashing import stable_json_hash
    from ..pipeline.code_quality_gate import CodeQualityGateConfig

    config = getattr(runtime.client, 'execution_config', runtime.client.config)
    gate = quality_gate if quality_gate is not None else CodeQualityGateConfig.from_env()
    return {
        "policy_schema": "conversion-ai-policy-v2",
        "requested": getattr(runtime, 'requested', None),
        "available": bool(getattr(runtime, 'available', runtime.effective)),
        "effective": bool(runtime.effective),
        "model": config.model if runtime.effective else "",
        "provider": config.provider_hint if runtime.effective else "",
        "protocol": config.api_protocol if runtime.effective else "",
        "endpoint_hash": stable_json_hash(config.base_url) if runtime.effective else "",
        "timeout_seconds": config.timeout_seconds if runtime.effective else None,
        "quality_gate": asdict(gate),
    }


def member_facts(*, source_identity, pseudo_hash, subvi_hash, ir_hash,
                 interface_hash, semantic_hash, semantic_state, capability_strategy,
                 vi_mode, ai_identity) -> dict:
    """Shared intrinsic facts for Single/Topology and Batch SCC identities."""
    from ..registry.hashing import GENERATOR_VERSION
    return {"source": source_identity, "pseudo": pseudo_hash, "subvi": subvi_hash,
            "ir": ir_hash, "interface": interface_hash, "semantic": semantic_hash,
            "semantic_state": semantic_state, "capability": capability_strategy,
            "vi_mode": vi_mode, "ai_policy": ai_identity, "generator": GENERATOR_VERSION}


def component_identity(members, internal_edges, external_exports, *, target,
                       generation_policy, mode, ai_identity) -> dict:
    """Nonrecursive SCC → external exports → target identity, shared by producers."""
    from ..registry import hashing
    intrinsic = {canonical_path_key(key): hashing.member_intrinsic_fingerprint(value)
                 for key, value in members.items()}
    edges = [(canonical_path_key(source), canonical_path_key(target)) for source, target in internal_edges]
    component = hashing.component_fingerprint(intrinsic, edges)
    exported = hashing.exported_dependency_fingerprint(
        component, {canonical_path_key(key): value for key, value in external_exports.items()},
    )
    return {
        "component_fingerprint": component,
        "exported_dependency_fingerprint": exported,
        "target_entry_hash": hashing.target_entry_hash(exported, getattr(target, "value", target),
            generator=hashing.GENERATOR_VERSION, policy=generation_policy,
            mode=getattr(mode, "value", mode), ai_policy=ai_identity, proof_schema=1),
    }


def load_extraction_record(path: Path, vi_path: Path) -> tuple:
    """Retain diagnostics without returning stale material as usable input."""
    import json

    try:
        record = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        return None, FreshnessResult(reasons=("extract_load_failed",))
    result = validate_extraction_record(record, vi_path)
    return (record if result.eligible else None), result
