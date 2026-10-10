"""Immutable delivery data, not trusted receipts or publication capabilities.

Loading a contract only validates its shape. Provenance, actual file bytes,
source binding and current authorization require trusted host services.
"""
from __future__ import annotations

import math
import re
from dataclasses import MISSING, dataclass, fields
from datetime import datetime
from enum import Enum
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Any, Optional, Tuple, Union, get_args, get_origin, get_type_hints

from ..registry.hashing import stable_json_hash


class ContractError(ValueError):
    """A delivery contract has an unknown or invalid exact representation."""


class Target(str, Enum):
    PYTHON = "python"
    C = "c"


class DeliveryScope(str, Enum):
    VI = "vi"
    COMPONENT = "component"
    PROJECT = "project"


class DeliveryStatus(str, Enum):
    NOT_REQUESTED = "not_requested"
    CANDIDATE = "candidate"
    CHECKING = "checking"
    TESTING = "testing"
    ALLOWED = "allowed"
    PUBLISHED = "published"
    BLOCKED = "blocked"
    FAILED = "failed"
    CANCELED = "canceled"


class StageStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    REUSED = "reused"
    BLOCKED = "blocked"
    FAILED = "failed"
    CANCELED = "canceled"
    NOT_REQUESTED = "not_requested"


class CheckStatus(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    NOT_RUN = "not_run"
    NOT_VERIFIED = "not_verified"
    SKIPPED = "skipped"
    NOT_APPLICABLE = "not_applicable"


class BindingStatus(str, Enum):
    VERIFIED = "verified"
    DIRTY = "dirty"
    CHANGED = "changed"
    UNPROVEN = "unproven"


class FileRole(str, Enum):
    SOURCE = "source"
    HEADER = "header"
    HELPER = "helper"
    DEPENDENCY = "dependency"


class OracleKind(str, Enum):
    REVIEWED_REFERENCE = "reviewed_reference"
    CONFIRMED_PROJECT_SUITE = "confirmed_project_suite"
    AUTHORIZED_VI_RECORD = "authorized_vi_record"
    MODEL_GENERATED = "model_generated"
    BASELINE_GENERATED = "baseline_generated"
    CROSS_TARGET_AGREEMENT = "cross_target_agreement"


@lru_cache(maxsize=None)
def _hints(cls):
    return get_type_hints(cls)


def _validate_type(value: Any, annotation: Any, label: str) -> None:
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Union:
        for member in args:
            try:
                _validate_type(value, member, label)
                return
            except ContractError:
                pass
    elif origin is tuple:
        if type(value) is tuple and len(args) == 2 and args[1] is Ellipsis:
            for item in value:
                _validate_type(item, args[0], label)
            return
    elif annotation is type(None):
        if value is None:
            return
    elif annotation is float:
        if type(value) in (int, float):
            try:
                if math.isfinite(value):
                    return
            except OverflowError:
                pass
    elif type(value) is annotation:
        return
    raise ContractError("{} has an invalid type or nonfinite value".format(label))


def _decode(value: Any, annotation: Any) -> Any:
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Union:
        for member in args:
            try:
                decoded = _decode(value, member)
                _validate_type(decoded, member, "value")
                return decoded
            except (ContractError, TypeError, ValueError):
                pass
        raise ContractError("Invalid optional value")
    if origin is tuple:
        if type(value) is not list:
            raise ContractError("Wire collections must be JSON arrays")
        return tuple(_decode(item, args[0]) for item in value)
    if isinstance(annotation, type) and issubclass(annotation, Contract):
        return annotation.from_dict(value)
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        if type(value) is not str:
            raise ContractError("Wire enums must be exact strings")
        try:
            return annotation(value)
        except ValueError as exc:
            raise ContractError("Unknown enum value") from exc
    _validate_type(value, annotation, "value")
    return value


def _encode(value: Any) -> Any:
    if isinstance(value, Contract):
        return value.to_dict()
    if isinstance(value, Enum):
        return value.value
    if type(value) is tuple:
        return [_encode(item) for item in value]
    return value


def _identifier(value, label):
    if (not value or value.strip() != value or len(value) > 512
            or any(ord(char) < 32 for char in value)):
        raise ContractError("{} must be a nonempty bounded identifier".format(label))


def _hash(value, label):
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ContractError("{} must be a lowercase SHA-256 digest".format(label))


def _unique(values, label):
    if len(set(values)) != len(values):
        raise ContractError("{} contains duplicates".format(label))
    for value in values:
        _identifier(value, label)


def _timestamp(value: str) -> datetime:
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ContractError("Audit timestamp must be ISO-8601") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ContractError("Audit timestamp must include timezone")
    return parsed


class Contract:
    def __post_init__(self):
        hints = _hints(type(self))
        for item in fields(self):
            _validate_type(getattr(self, item.name), hints[item.name], item.name)
        if self.schema_version != 1:
            raise ContractError("Unsupported delivery schema version")
        self._validate()

    def _validate(self) -> None:
        pass

    def to_dict(self) -> dict:
        return {item.name: _encode(getattr(self, item.name)) for item in fields(self)}

    @classmethod
    def from_dict(cls, payload):
        if type(payload) is not dict:
            raise ContractError("Contract must be a JSON object")
        known = {item.name for item in fields(cls)}
        if set(payload) - known:
            raise ContractError("Unknown contract fields")
        if "schema_version" not in payload:
            raise ContractError("Contract schema version is required")
        for item in fields(cls):
            if (item.name not in payload and item.default is MISSING
                    and item.default_factory is MISSING):
                raise ContractError("Missing contract field: " + item.name)
        hints = _hints(cls)
        return cls(**{name: _decode(value, hints[name]) for name, value in payload.items()})


@dataclass(frozen=True)
class RunIdentity(Contract):
    run_id: str
    attempt_id: str
    generation: int
    cancel_epoch: int
    schema_version: int = 1

    def _validate(self) -> None:
        _identifier(self.run_id, "run_id")
        _identifier(self.attempt_id, "attempt_id")
        if self.generation <= 0 or self.cancel_epoch < 0:
            raise ContractError("Invalid generation or cancel_epoch")


@dataclass(frozen=True)
class MaterialIdentity(Contract):
    source_snapshot_id: str
    source_binding_hash: str
    extraction_hash: str
    interface_hash: str
    ir_hash: str
    semantic_hash: str
    operation_ledger_hash: str
    dependency_hash: str
    graph_hash: str
    schema_version: int = 1

    def _validate(self) -> None:
        _identifier(self.source_snapshot_id, "source_snapshot_id")
        for item in fields(self):
            if item.name.endswith("_hash"):
                _hash(getattr(self, item.name), item.name)


@dataclass(frozen=True)
class SourceBindingProof(Contract):
    source_snapshot_id: str
    canonical_path: str
    context_hash: str
    disk_hash: str
    disk_size: int
    disk_mtime_ns: int
    protocol: str
    implementation_qualification_hash: str
    memory_object_id: str
    memory_revision: str
    unsaved_changes: Optional[bool]
    stable_capture: Optional[bool]
    same_version: Optional[bool]
    interface_hash: str
    content_hash: str
    operation_inventory_hash: str
    host_record_id: str
    status: BindingStatus
    schema_version: int = 1

    def _validate(self) -> None:
        for name in ("source_snapshot_id", "canonical_path", "protocol"):
            _identifier(getattr(self, name), name)
        for item in fields(self):
            if item.name.endswith("_hash"):
                _hash(getattr(self, item.name), item.name)
        if self.disk_size < 0 or self.disk_mtime_ns < 0:
            raise ContractError("Invalid disk identity")
        if self.status is BindingStatus.VERIFIED:
            if (self.unsaved_changes is not False or self.stable_capture is not True
                    or self.same_version is not True):
                raise ContractError("Verified binding requires a stable saved version")
            for name in ("memory_object_id", "memory_revision", "host_record_id"):
                _identifier(getattr(self, name), name)


@dataclass(frozen=True)
class ResourceLimits(Contract):
    timeout_seconds: float = 120.0
    memory_bytes: int = 512 * 1024 * 1024
    process_count: int = 16
    output_bytes: int = 4 * 1024 * 1024
    schema_version: int = 1

    def _validate(self) -> None:
        maxima = {"timeout_seconds": 3600, "memory_bytes": 64 * 1024 ** 3,
                  "process_count": 128, "output_bytes": 64 * 1024 ** 2}
        for name, maximum in maxima.items():
            if not 0 < getattr(self, name) <= maximum:
                raise ContractError("{} is outside bounded resource limits".format(name))


@dataclass(frozen=True)
class DeliveryPolicy(Contract):
    target: Target
    scope: DeliveryScope
    standards_profile: str
    support_profile: str
    runner_qualification_hash: str
    environment_hash: str
    policy_version: str
    require_fresh_execution: bool
    limits: ResourceLimits
    schema_version: int = 1

    def _validate(self) -> None:
        for name in ("standards_profile", "support_profile", "policy_version"):
            _identifier(getattr(self, name), name)
        _hash(self.runner_qualification_hash, "runner_qualification_hash")
        _hash(self.environment_hash, "environment_hash")

    @property
    def policy_hash(self):
        return stable_json_hash(self.to_dict())


@dataclass(frozen=True)
class TestSpec(Contract):
    suite_id: str
    suite_version: str
    cases_hash: str
    source_snapshot_id: str
    interface_hash: str
    oracle_kind: OracleKind
    oracle_hash: str
    oracle_version: str
    comparator_hash: str
    harness_hash: str
    support_profile: str
    entrypoints: Tuple[str, ...]
    case_ids: Tuple[str, ...]
    required_categories: Tuple[str, ...]
    seed: int
    schema_version: int = 1

    def _validate(self) -> None:
        for name in ("suite_id", "suite_version", "source_snapshot_id",
                     "oracle_version", "support_profile"):
            _identifier(getattr(self, name), name)
        for item in fields(self):
            if item.name.endswith("_hash"):
                _hash(getattr(self, item.name), item.name)
        for name in ("entrypoints", "case_ids", "required_categories"):
            _unique(getattr(self, name), name)
        if self.seed < 0:
            raise ContractError("seed must be nonnegative")


@dataclass(frozen=True)
class BundleFile(Contract):
    role: FileRole
    relative_path: str
    sha256: str
    size: int
    schema_version: int = 1

    def _validate(self) -> None:
        _hash(self.sha256, "sha256")
        _identifier(self.relative_path, "relative_path")
        path = PurePosixPath(self.relative_path)
        if (path.is_absolute() or str(path) != self.relative_path
                or ".." in path.parts or "\\" in self.relative_path
                or ":" in self.relative_path or self.relative_path == "."):
            raise ContractError("Bundle paths must be normalized relative paths")
        reserved = r"(?:CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])"
        for part in path.parts:
            if (part.endswith((".", " ")) or any(char in part for char in '<>"|?*')
                    or re.fullmatch(reserved, part.split(".", 1)[0], re.IGNORECASE)):
                raise ContractError("Bundle paths cannot contain Windows aliases or reserved names")
        if self.size < 0:
            raise ContractError("File size must be nonnegative")
        if path.suffix.lower() in (".exe", ".dll", ".so", ".pyd", ".obj", ".o"):
            raise ContractError("Native test binaries are not delivery bundle files")


@dataclass(frozen=True)
class CandidateBundle(Contract):
    target: Target
    scope: DeliveryScope
    component_id: str
    material: MaterialIdentity
    files: Tuple[BundleFile, ...]
    schema_version: int = 1

    def _validate(self) -> None:
        _identifier(self.component_id, "component_id")
        if not self.files:
            raise ContractError("Candidate bundle cannot be empty")
        paths = [item.relative_path.casefold() for item in self.files]
        if len(set(paths)) != len(paths):
            raise ContractError("Bundle file paths must be unique")
        sources = [item for item in self.files if item.role is FileRole.SOURCE]
        if not sources:
            raise ContractError("Bundle requires real source files")
        suffix = ".py" if self.target is Target.PYTHON else ".c"
        if any(PurePosixPath(item.relative_path).suffix != suffix for item in sources):
            raise ContractError("Source files do not match bundle target")
        if self.target is Target.C:
            headers = [item for item in self.files if item.role is FileRole.HEADER]
            if not headers or any(PurePosixPath(item.relative_path).suffix != ".h"
                                  for item in headers):
                raise ContractError("C bundle requires real headers")

    @property
    def bundle_hash(self):
        return stable_json_hash({"target": self.target.value, "files": [
            item.to_dict() for item in sorted(self.files, key=lambda item: item.relative_path)
        ]})


@dataclass(frozen=True)
class FrozenBundle(Contract):
    candidate: CandidateBundle
    storage_ref: str
    schema_version: int = 1

    def _validate(self) -> None:
        _identifier(self.storage_ref, "storage_ref")


@dataclass(frozen=True)
class DeliveryRequest(Contract):
    run: RunIdentity
    target: Target
    scope: DeliveryScope
    component_id: str
    material: MaterialIdentity
    bundle_hash: str
    policy_hash: str
    validation_key: str
    requested: bool
    canceled: bool
    schema_version: int = 1

    def _validate(self) -> None:
        _identifier(self.component_id, "component_id")
        for name in ("bundle_hash", "policy_hash", "validation_key"):
            _hash(getattr(self, name), name)


@dataclass(frozen=True)
class ValidationEvidence(Contract):
    original_run: RunIdentity
    target: Target
    scope: DeliveryScope
    component_id: str
    material: MaterialIdentity
    bundle_hash: str
    policy_hash: str
    validation_key: str
    suite: TestSpec
    runner_qualification_hash: str
    environment_hash: str
    receipt_id: str
    evidence_core_hash: str
    started_at: str
    ended_at: str
    duration_seconds: float
    completed_case_ids: Tuple[str, ...]
    invoked_entrypoints: Tuple[str, ...]
    assertion_count: int
    comparison: CheckStatus
    cleanup: CheckStatus
    build: CheckStatus
    exit_code: int
    timed_out: bool
    canceled: bool
    schema_version: int = 1

    def _validate(self) -> None:
        for name in ("component_id", "receipt_id"):
            _identifier(getattr(self, name), name)
        for name in ("bundle_hash", "policy_hash", "validation_key", "evidence_core_hash",
                     "runner_qualification_hash", "environment_hash"):
            _hash(getattr(self, name), name)
        if _timestamp(self.ended_at) < _timestamp(self.started_at):
            raise ContractError("Audit end precedes start")
        if self.duration_seconds < 0 or self.assertion_count < 0:
            raise ContractError("Audit duration and assertion count must be nonnegative")
        _unique(self.completed_case_ids, "completed_case_ids")
        _unique(self.invoked_entrypoints, "invoked_entrypoints")


@dataclass(frozen=True)
class DeliveryDecision(Contract):
    request: DeliveryRequest
    status: DeliveryStatus
    reasons: Tuple[str, ...] = ()
    receipt_id: str = ""
    evidence_core_hash: Optional[str] = None
    evidence_reused: bool = False
    schema_version: int = 1

    def _validate(self) -> None:
        _unique(self.reasons, "reasons")
        if self.status is DeliveryStatus.PUBLISHED:
            raise ContractError("A decision cannot publish a bundle")
        if self.status is DeliveryStatus.ALLOWED:
            if self.reasons or not self.request.requested or self.request.canceled:
                raise ContractError("Allowed decision conflicts with request or reasons")
            _identifier(self.receipt_id, "receipt_id")
            _hash(self.evidence_core_hash, "evidence_core_hash")
        elif self.receipt_id or self.evidence_core_hash is not None or self.evidence_reused:
            raise ContractError("Only allowed decisions can reference eligible evidence")
        if self.status in (DeliveryStatus.BLOCKED, DeliveryStatus.FAILED,
                           DeliveryStatus.CANCELED) and not self.reasons:
            raise ContractError("Terminal non-delivery decisions require reasons")
        if self.status is DeliveryStatus.NOT_REQUESTED and self.request.requested:
            raise ContractError("Delivery was requested")


@dataclass(frozen=True)
class PublishIntent(Contract):
    request: DeliveryRequest
    bundle: FrozenBundle
    intent_id: str
    state: str = "prepared"
    schema_version: int = 1

    def _validate(self) -> None:
        _identifier(self.intent_id, "intent_id")
        if self.state != "prepared":
            raise ContractError("PublishIntent is internal preparation only")
        _validate_bundle_binding(self.request, self.bundle)


@dataclass(frozen=True)
class PublishedBundle(Contract):
    request: DeliveryRequest
    bundle: FrozenBundle
    publication_id: str
    receipt_id: str
    evidence_core_hash: str
    index_revision: int
    published_at: str
    schema_version: int = 1

    def _validate(self) -> None:
        _validate_bundle_binding(self.request, self.bundle)
        _identifier(self.publication_id, "publication_id")
        _identifier(self.receipt_id, "receipt_id")
        _hash(self.evidence_core_hash, "evidence_core_hash")
        _timestamp(self.published_at)
        if self.index_revision <= 0:
            raise ContractError("Published index revision must be positive")


def _validate_bundle_binding(request, bundle):
    candidate = bundle.candidate
    if (not request.requested or request.canceled
            or request.target is not candidate.target or request.scope is not candidate.scope
            or request.component_id != candidate.component_id
            or request.material != candidate.material or request.bundle_hash != candidate.bundle_hash):
        raise ContractError("Publication bundle does not match request")
