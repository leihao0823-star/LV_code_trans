"""Target-local artifact evidence; producer and mode policy are separate facts."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Mapping


class ArtifactStatus(str, Enum):
    SUCCEEDED = "succeeded"
    DEGRADED = "degraded"
    NOT_VERIFIED = "not_verified"
    FAILED = "failed"


class ProducerOutcome(str, Enum):
    GENERATED = "generated"
    REUSED = "reused"
    SKIPPED = "skipped"
    PARTIAL = "partial"
    FAILED = "failed"


def _state(value: Any) -> str:
    if isinstance(value, Mapping):
        value = value.get("status", "not_verified")
    if isinstance(value, Enum):
        value = value.value
    if value is True:
        return "passed"
    if value is False:
        return "failed"
    return str(value or "not_verified").strip().lower()


def review_state(value: Any) -> str:
    if isinstance(value, Mapping):
        if value.get("blocked") is True:
            return "failed"
        if value.get("degraded") is True:
            return "degraded"
    return _state(value)


@dataclass(frozen=True)
class ArtifactProof:
    target: str
    status: ArtifactStatus = ArtifactStatus.NOT_VERIFIED
    reasons: tuple = ()
    evidence: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, target: str, artifact: Mapping[str, Any], *,
                  check_files: bool = True) -> "ArtifactProof":
        target = str(getattr(target, "value", target)).lower()
        if target not in ("python", "c"):
            raise ValueError("Unknown artifact target: %r" % target)
        data = deepcopy(dict(artifact or {}))
        failures, degraded, unknown = [], [], []
        if data.get("target") not in (None, target):
            failures.append("artifact_target_mismatch")
        if data.get("generated") is not True:
            failures.append("artifact_not_generated")
        for role in (("source", "header") if target == "c" else ("source",)):
            path = data.get(role + "_file")
            if not path:
                failures.append("artifact_%s_missing" % role)
            elif check_files:
                try:
                    if not Path(path).is_file():
                        failures.append("artifact_%s_missing" % role)
                except (OSError, TypeError, ValueError):
                    failures.append("artifact_%s_missing" % role)
        for stage in ("contract", "code_review", "syntax", "lowering", "compile", "runtime", "behavior"):
            state = review_state(data.get(stage)) if stage == "code_review" else _state(data.get(stage))
            if state in ("failed", "error", "invalid", "failure"):
                failures.append(stage + "_failed")
        if _state(data.get("lowering")) in ("degraded", "partial", "unsupported"):
            degraded.append("lowering_degraded")
        required = ["contract", "lowering", "syntax" if target == "python" else "compile"]
        required.extend(stage for stage in ("runtime", "behavior") if data.get("require_" + stage) is True)
        for stage in required:
            if _state(data.get(stage)) not in ("passed", "success", "succeeded", "ok", "complete", "degraded"):
                unknown.append(stage + "_not_verified")
        status = (ArtifactStatus.FAILED if failures else ArtifactStatus.DEGRADED if degraded
                  else ArtifactStatus.NOT_VERIFIED if unknown else ArtifactStatus.SUCCEEDED)
        return cls(target, status, tuple(dict.fromkeys(failures + degraded + unknown)), data)

    def to_dict(self) -> dict:
        data = deepcopy(self.evidence)
        data.update(target=self.target, status=self.status.value, reasons=list(self.reasons))
        readability = data.get("readability")
        if isinstance(readability, dict):
            states = readability.get("states")
            if not isinstance(states, dict):
                states = {}
                readability["states"] = states
            states.update({key: deepcopy(data[key]) for key in
                           ("code_review", "syntax", "lowering", "compile", "runtime", "behavior") if key in data})
            states["status"] = self.status.value
        return data


def reduce_artifact(target: str, artifact: Mapping[str, Any], *, check_files: bool = True) -> dict:
    return ArtifactProof.from_dict(target, artifact, check_files=check_files).to_dict()


def claim_artifact_paths(output_dir, vi_path, paths) -> None:
    """Single-writer collision guard, before any public source is overwritten."""
    import json
    from .common.atomic import atomic_write_text
    from .registry.hashing import canonical_path_key
    root = Path(output_dir) / "reports" / "artifact_owners.json"
    owners = {}
    if root.exists():
        owners = json.loads(root.read_text(encoding="utf-8"))
        if not isinstance(owners, dict):
            raise ValueError("artifact_ownership_invalid")
    # Migrate known registry ownership before overwriting legacy public files.
    # A malformed registry is not evidence permitting a destructive overwrite.
    registry_paths = list((Path(output_dir) / "reports").glob("conversion_registry*.json"))
    registry_paths.extend(Path(output_dir).glob("conversion_registry*.json"))
    for registry_path in registry_paths:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        if not isinstance(registry, dict) or not isinstance(registry.get("entries"), list):
            raise ValueError("artifact_ownership_invalid")
        for entry in registry["entries"]:
            if not isinstance(entry, dict) or not entry.get("vi_path"):
                raise ValueError("artifact_ownership_invalid")
            owner = canonical_path_key(entry["vi_path"])
            for field in ("source_file", "header_file"):
                if entry.get(field):
                    key = canonical_path_key(entry[field])
                    if key in owners and owners[key] != owner:
                        raise ValueError("artifact_path_collision")
                    owners[key] = owner
    vi_key = canonical_path_key(vi_path)
    keys = [canonical_path_key(path) for path in paths]
    for key in keys:
        if key in owners and owners[key] != vi_key:
            raise ValueError("artifact_path_collision")
    owners.update({key: vi_key for key in keys})
    atomic_write_text(root, json.dumps(owners, ensure_ascii=False, sort_keys=True, indent=2))


def artifact_accepted(status: Any, mode: Any = "dev") -> bool:
    """Accept complete development artifacts without upgrading their evidence."""
    if isinstance(status, ArtifactProof):
        status = status.status
    mode = str(getattr(mode, "value", mode)).lower()
    if mode not in ("dev", "ci", "release"):
        raise ValueError("Unknown conversion mode: %r" % mode)
    state = _state(status)
    return state == "succeeded" or (mode == "dev" and state in ("degraded", "not_verified"))
