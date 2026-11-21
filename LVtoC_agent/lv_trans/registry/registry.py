"""Hash-based conversion registry with IR hash and dependency propagation."""

from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..artifacts import review_state
from ..contracts.targets import TargetLanguage
from ..output_layout import ensure_reports_dir, report_path, resolve_report_file
from .hashing import (
    COMPAT_VERSION,
    GENERATOR_VERSION,
    IR_VERSION,
    REGISTRY_SCHEMA_VERSION,
    SEMANTIC_VERSION,
    TYPE_SYSTEM_VERSION,
    compute_record_hash,
    compute_vi_hash,
    canonical_path_key,
)
from ..common.atomic import atomic_write_text
from ..types.naming import normalize_key, vi_to_function_name


@dataclass
class ConvertedVI:
    """已转换 VI 在 registry 中的缓存条目。"""

    vi_path: str
    vi_name: str
    function_name: str
    target: str
    source_file: str  # 生成的 .py / .c
    header_file: str | None = None
    signature: str = ""
    pseudo_file: str = ""
    ir_file: str = ""
    vi_hash: str = ""  # VI 二进制；辅助审计
    ir_hash: str = ""  # IR 内容；stale 主判据之一
    interface_hash: str = ""  # 连接器面板 / 接口
    record_hash: str = ""  # 供被调用方做依赖传播
    dep_hashes: dict[str, str] = field(default_factory=dict)  # path_key → dep record_hash
    scc_group: str | None = None
    scc_strategy: str = "none"  # none | stub | break_cycle | ...
    vi_mode: str = "function"
    registry_version: int = REGISTRY_SCHEMA_VERSION
    ir_version: int = 0
    generator_version: int = 0
    type_system_version: int = 0
    semantic_version: int = 0
    semantic_hash: str = ""
    capability_strategy: str = "standard"
    source_identity: dict = field(default_factory=dict)
    semantic_state: str = "unknown"
    manifest: dict = field(default_factory=dict)
    artifact: dict = field(default_factory=dict)
    generation_policy: str = ""
    mode: str = "dev"
    component_fingerprint: str = ""
    exported_dependency_fingerprint: str = ""
    target_entry_hash: str = ""
    compat_version: int = 0
    candidate_only: bool = True
    converted_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    @property
    def path_key(self) -> str:
        """大小写不敏感的绝对路径键（Windows 友好）。"""
        return canonical_path_key(self.vi_path)


class ConversionRegistry:
    """
    Incremental build cache.

    Stale when:
    - ir_hash / interface_hash / semantic_hash 变化
    - 任一直接依赖的 record_hash 变化（传播）
    - schema / IR / generator / type_system / semantic 版本落后
    - 已登记的 source_file 丢失
    """

    REGISTRY_FILE = "conversion_registry.json"

    def __init__(self, output_dir: Path, target: TargetLanguage):
        self.output_dir = output_dir.resolve()
        self.target = TargetLanguage(target)
        self.filename = "conversion_registry.%s.json" % self.target.value
        self._path: Path = report_path(self.output_dir, self.filename)
        self.diagnostics: list[dict] = []
        self._load_rejected = False
        self.qualified_keys: set[str] = set()
        self._by_path: dict[str, ConvertedVI] = {}
        self._by_name_key: dict[str, ConvertedVI] = {}
        self._schema_version = REGISTRY_SCHEMA_VERSION
        self.load()

    def load(self) -> None:
        """Strict current schema; legacy inputs are retained as candidates only."""
        self._by_path.clear()
        self._by_name_key.clear()
        self.qualified_keys.clear()
        self.diagnostics.clear()
        self._load_rejected = False
        path = self._path
        legacy = not path.exists()
        if legacy:
            path = resolve_report_file(self.output_dir, self.REGISTRY_FILE)
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError, UnicodeError):
            self._reject_load("registry_load_failed", path)
            return
        if not isinstance(data, dict):
            self._reject_load("registry_invalid", path)
            return
        version = data.get("version")
        if type(version) is not int or not 1 <= version <= REGISTRY_SCHEMA_VERSION:
            self._reject_load("schema_unsupported", path)
            return
        self._schema_version = version
        if not isinstance(data.get("entries"), list):
            self._reject_load("registry_entries_invalid", path)
            return
        if version == REGISTRY_SCHEMA_VERSION and (data.get("target") != self.target.value or
                data.get("output_key") != canonical_path_key(self.output_dir)):
            self._reject_load("registry_identity_mismatch", path)
            return
        for index, entry in enumerate(data["entries"]):
            if not isinstance(entry, dict):
                self.diagnostics.append({"reason": "entry_invalid", "index": index})
                continue
            if entry.get("target") != self.target.value:
                self.diagnostics.append({"reason": "entry_target_mismatch", "index": index})
                continue
            try:
                required = ("vi_path", "vi_name", "function_name", "target", "source_file")
                if any(not isinstance(entry.get(k), str) or not entry[k] for k in required):
                    raise ValueError("Missing identity")
                if version == REGISTRY_SCHEMA_VERSION:
                    if any(k not in entry for k in ConvertedVI.__dataclass_fields__):
                        raise ValueError("Missing schema field")
                    if not isinstance(entry["candidate_only"], bool):
                        raise ValueError("Invalid candidate flag")
                    optional_paths = ("header_file", "scc_group")
                    mapping_fields = ("source_identity", "manifest", "artifact", "dep_hashes")
                    version_fields = ("registry_version", "ir_version", "generator_version",
                                      "type_system_version", "semantic_version", "compat_version")
                    for key in ConvertedVI.__dataclass_fields__:
                        value = entry[key]
                        if key in mapping_fields:
                            valid = isinstance(value, dict)
                        elif key in version_fields:
                            valid = type(value) is int and value >= 0
                        elif key == "candidate_only":
                            valid = type(value) is bool
                        elif key in optional_paths:
                            valid = value is None or isinstance(value, str)
                        else:
                            valid = isinstance(value, str)
                        if not valid:
                            raise ValueError("Invalid field type: " + key)
                    if any(not isinstance(k, str) or not isinstance(v, str)
                           for k, v in entry["dep_hashes"].items()):
                        raise ValueError("Invalid dependency mapping")
                    if any(not isinstance(ref, dict) for ref in entry["manifest"].values()):
                        raise ValueError("Invalid file reference")
                rec = ConvertedVI(**{k: v for k, v in entry.items() if k in ConvertedVI.__dataclass_fields__})
                if legacy or version < REGISTRY_SCHEMA_VERSION:
                    rec.candidate_only = True
                    rec.registry_version = version
                    self.diagnostics.append({"reason": "legacy_candidate", "index": index})
                elif not rec.candidate_only and self._missing_facts(rec):
                    raise ValueError("Missing proof facts")
                if rec.path_key in self._by_path:
                    self._by_path[rec.path_key].candidate_only = True
                    raise ValueError("Duplicate identity")
                self._register_keys(rec)
            except (TypeError, ValueError, OSError):
                self.diagnostics.append({"reason": "entry_invalid", "index": index})

    def _reject_load(self, reason: str, path: Path) -> None:
        self.diagnostics.append({"reason": reason, "path": str(path)})
        self._load_rejected = path == self._path

    def save(self) -> None:
        """Single-writer atomic target publication; never overwrite rejected input."""
        if self._load_rejected:
            raise ValueError("Cannot overwrite rejected target registry")
        ensure_reports_dir(self.output_dir)
        entries = [asdict(self._by_path[k]) for k in sorted(self._by_path)]
        options = {}
        guard = getattr(self, "_component_commit_guard", None)
        if guard is not None:
            options["commit_guard"] = guard
        atomic_write_text(self._path, json.dumps({"version": REGISTRY_SCHEMA_VERSION,
            "target": self.target.value, "output_key": canonical_path_key(self.output_dir),
            "entries": entries}, ensure_ascii=False, indent=2), **options)

    @staticmethod
    def _valid_hash(value) -> bool:
        return (isinstance(value, str) and len(value) == 64
                and all(char in "0123456789abcdef" for char in value))

    @classmethod
    def _missing_facts(cls, rec: ConvertedVI) -> bool:
        hashes = (rec.ir_hash, rec.interface_hash, rec.semantic_hash,
                  rec.component_fingerprint, rec.exported_dependency_fingerprint, rec.target_entry_hash)
        if (any(not cls._valid_hash(h) for h in hashes)
                or rec.semantic_state not in ("contributed", "empty", "not_run")
                or not isinstance(rec.source_identity, dict) or not rec.source_identity
                or not isinstance(rec.manifest, dict) or not rec.manifest
                or not isinstance(rec.artifact, dict) or not rec.artifact
                or not isinstance(rec.dep_hashes, dict)
                or not rec.generation_policy or not rec.ir_file or not rec.pseudo_file
                or rec.mode not in ("dev", "ci", "release")):
            return True
        identity = rec.source_identity
        if (not isinstance(identity.get("path_key"), str) or not cls._valid_hash(identity.get("sha256"))
                or type(identity.get("size")) is not int or identity["size"] < 0
                or type(identity.get("mtime_ns")) is not int):
            return True
        if any(not isinstance(k, str) or canonical_path_key(k) != k or not cls._valid_hash(v)
               for k, v in rec.dep_hashes.items()):
            return True
        for ref in rec.manifest.values():
            if (not isinstance(ref, dict) or not isinstance(ref.get("path"), str)
                    or not cls._valid_hash(ref.get("sha256"))
                    or type(ref.get("size")) is not int or ref["size"] < 0):
                return True
        artifact = rec.artifact
        if artifact.get("target") != rec.target or type(artifact.get("generated")) is not bool:
            return True
        stages = ("contract", "syntax", "lowering", "compile", "runtime", "behavior")
        known_states = {"passed", "success", "succeeded", "ok", "complete", "degraded",
                        "partial", "unsupported", "not_run", "not_verified", "skipped",
                        "failed", "error", "invalid", "failure"}
        for stage in stages:
            value = artifact.get(stage)
            if isinstance(value, dict):
                value = value.get("status")
            if isinstance(value, bool):
                continue
            if not isinstance(value, str) or value.lower() not in known_states:
                return True
        return False

    def _register_keys(self, rec: ConvertedVI) -> None:
        self._by_path[rec.path_key] = rec
        # 名称索引便于按 stem / 函数名回查（可能碰撞，path 为准）
        self._by_name_key[normalize_key(rec.vi_name)] = rec
        self._by_name_key[normalize_key(rec.function_name)] = rec

    def get_by_path(self, vi_path: Path) -> ConvertedVI | None:
        return self._by_path.get(canonical_path_key(vi_path))

    def is_stale(
        self,
        vi_path: Path,
        *,
        ir_hash: str,
        interface_hash: str,
        semantic_hash: str,
        dep_keys: list[str],
    ) -> bool:
        """Conservative compatibility adapter; absent current policy is not proof."""
        return not self.check_freshness(vi_path, ir_hash=ir_hash,
            interface_hash=interface_hash, semantic_hash=semantic_hash, dep_keys=dep_keys).eligible

    def check_freshness(self, vi_path: Path, *, ir_hash: str, interface_hash: str,
                        semantic_hash: str, dep_keys: list[str], dep_hashes: dict | None = None,
                        source_identity=None, semantic_state: str = "unknown",
                        generation_policy: str = "", mode: str = "dev",
                        component_fingerprint: str | None = None,
                        exported_dependency_fingerprint: str | None = None,
                        target_entry_hash: str | None = None,
                        allow_requalify: bool = True):
        from ..artifacts import ArtifactProof, artifact_accepted
        from ..batch.freshness import FreshnessResult, SourceIdentity, load_extraction_record, validate_manifest

        rec = self.get_by_path(vi_path)
        if rec is None:
            return FreshnessResult(reasons=("registry_missing",))
        reasons = []
        if rec.candidate_only or self._missing_facts(rec):
            self.qualified_keys.discard(rec.path_key)
            return FreshnessResult(True, False, ("proof_facts_missing",))
        for key, expected in (("registry_version", REGISTRY_SCHEMA_VERSION),
                ("ir_version", IR_VERSION), ("generator_version", GENERATOR_VERSION),
                ("type_system_version", TYPE_SYSTEM_VERSION), ("semantic_version", SEMANTIC_VERSION),
                ("compat_version", COMPAT_VERSION)):
            if getattr(rec, key) != expected:
                reasons.append(key + "_changed")
        try:
            current = SourceIdentity.capture(vi_path).to_dict()
            supplied = source_identity.to_dict() if isinstance(source_identity, SourceIdentity) else source_identity
            if rec.source_identity != current or (supplied is not None and supplied != current):
                reasons.append("source_changed")
        except (OSError, ValueError, TypeError):
            reasons.append("source_unavailable")
        for key, expected in (("ir_hash", ir_hash), ("interface_hash", interface_hash),
                ("semantic_hash", semantic_hash), ("semantic_state", semantic_state),
                ("generation_policy", generation_policy), ("mode", mode),
                ("component_fingerprint", component_fingerprint),
                ("exported_dependency_fingerprint", exported_dependency_fingerprint),
                ("target_entry_hash", target_entry_hash)):
            if expected is None or getattr(rec, key) != expected:
                reasons.append(key + "_changed")
        if rec.target != self.target.value:
            reasons.append("artifact_target_mismatch")
        current_keys = {canonical_path_key(k) for k in dep_keys}
        stored_keys = set(rec.dep_hashes)
        if current_keys - stored_keys:
            reasons.append("dependency_added")
        if stored_keys - current_keys:
            reasons.append("dependency_removed")
        if dep_hashes is None:
            if current_keys:
                reasons.append("dependency_proof_missing")
            dep_hashes = {}
        normalized_deps = {canonical_path_key(k): v for k, v in dep_hashes.items()}
        if set(normalized_deps) != current_keys or any(not v for v in normalized_deps.values()):
            reasons.append("dependency_proof_missing")
        if rec.dep_hashes != normalized_deps:
            reasons.append("dependency_changed")
        reasons.extend(validate_manifest(rec.manifest, self.target.value).reasons)
        report_ref = rec.manifest.get("report", {})
        if not isinstance(report_ref, dict) or not report_ref.get("path"):
            reasons.append("manifest_report_missing")
        for role, expected in (("source", rec.source_file), ("ir", rec.ir_file),
                               ("extraction", rec.pseudo_file)):
            ref = rec.manifest.get(role, {})
            if not isinstance(ref, dict) or not expected or ref.get("path") != str(Path(expected).resolve()):
                reasons.append("manifest_%s_mismatch" % role)
        if self.target.value == "c":
            if not rec.header_file or rec.manifest.get("header", {}).get("path") != str(Path(rec.header_file).resolve()):
                reasons.append("artifact_header_missing")
        suffix = ".py" if self.target.value == "python" else ".c"
        if Path(rec.source_file).suffix.lower() != suffix or (self.target.value == "c" and
                (not rec.header_file or Path(rec.header_file).suffix.lower() != ".h")):
            reasons.append("artifact_target_mismatch")
        _, extracted = load_extraction_record(Path(rec.pseudo_file), vi_path)
        reasons.extend(extracted.reasons)
        proof = ArtifactProof.from_dict(self.target.value, rec.artifact).to_dict()
        if not artifact_accepted(proof["status"], mode):
            reasons.append("artifact_not_accepted")
        if rec.artifact.get("source_file") != rec.source_file or (self.target.value == "c" and
                rec.artifact.get("header_file") != rec.header_file):
            reasons.append("artifact_proof_mismatch")
        reasons = tuple(dict.fromkeys(reasons))
        if reasons:
            self.qualified_keys.discard(rec.path_key)
        elif allow_requalify:
            self.qualified_keys.add(rec.path_key)
        return FreshnessResult(True, not reasons, reasons, "registry_reused" if not reasons else "not_eligible")

    def register(
        self,
        vi_path: Path,
        source_file: Path,
        *,
        header_file: Path | None = None,
        signature: str = "",
        pseudo_file: Path | None = None,
        ir_file: Path | None = None,
        ir_hash: str = "",
        interface_hash: str = "",
        semantic_hash: str = "",
        dep_hashes: dict[str, str] | None = None,
        scc_group: str | None = None,
        scc_strategy: str = "none",
        vi_mode: str = "function",
        capability_strategy: str = "standard",
        source_identity=None,
        semantic_state: str = "unknown",
        manifest: dict | None = None,
        artifact: dict | None = None,
        generation_policy: str = "",
        mode: str = "dev",
        component_fingerprint: str = "",
        exported_dependency_fingerprint: str = "",
        target_entry_hash: str = "",
    ) -> ConvertedVI:
        """登记成功转换结果并立即落盘。"""
        vi_path = vi_path.resolve()
        dep_hashes = {canonical_path_key(k): v for k, v in (dep_hashes or {}).items()}
        record_hash = target_entry_hash or compute_record_hash(ir_hash, interface_hash, dep_hashes)
        if source_identity is not None and hasattr(source_identity, "to_dict"):
            source_identity = source_identity.to_dict()

        rec = ConvertedVI(
            vi_path=str(vi_path),
            vi_name=vi_path.stem,
            function_name=vi_to_function_name(vi_path, self.target),
            target=self.target.value,
            source_file=str(source_file.resolve()),
            header_file=str(header_file.resolve()) if header_file else None,
            signature=signature,
            pseudo_file=str(pseudo_file.resolve()) if pseudo_file else "",
            ir_file=str(ir_file.resolve()) if ir_file else "",
            vi_hash=compute_vi_hash(vi_path),
            ir_hash=ir_hash,
            interface_hash=interface_hash,
            semantic_hash=semantic_hash,
            record_hash=record_hash,
            dep_hashes=dep_hashes,
            scc_group=scc_group,
            scc_strategy=scc_strategy,
            vi_mode=vi_mode,
            capability_strategy=capability_strategy,
            registry_version=REGISTRY_SCHEMA_VERSION,
            ir_version=IR_VERSION,
            generator_version=GENERATOR_VERSION,
            type_system_version=TYPE_SYSTEM_VERSION,
            semantic_version=SEMANTIC_VERSION,
            compat_version=COMPAT_VERSION,
            source_identity=dict(source_identity or {}),
            semantic_state=semantic_state,
            manifest=dict(manifest or {}),
            artifact=dict(artifact or {}),
            generation_policy=generation_policy,
            mode=mode,
            component_fingerprint=component_fingerprint,
            exported_dependency_fingerprint=exported_dependency_fingerprint,
            target_entry_hash=target_entry_hash,
        )
        for existing in self._by_path.values():
            if existing.path_key == rec.path_key:
                continue
            if (canonical_path_key(existing.source_file) == canonical_path_key(rec.source_file)
                    or existing.function_name == rec.function_name
                    or (existing.header_file and rec.header_file and
                        canonical_path_key(existing.header_file) == canonical_path_key(rec.header_file))):
                raise ValueError("artifact_path_collision")
        previous = dict(self._by_path)
        previous_names = dict(self._by_name_key)
        previous_qualified = set(self.qualified_keys)
        self.qualified_keys.discard(rec.path_key)
        rec.candidate_only = self._missing_facts(rec)
        self._register_keys(rec)
        try:
            if not rec.candidate_only:
                freshness = self.check_freshness(vi_path, ir_hash=ir_hash,
                    interface_hash=interface_hash, semantic_hash=semantic_hash,
                    dep_keys=list(dep_hashes), dep_hashes=dep_hashes,
                    source_identity=source_identity, semantic_state=semantic_state,
                    generation_policy=generation_policy, mode=mode,
                    component_fingerprint=component_fingerprint,
                    exported_dependency_fingerprint=exported_dependency_fingerprint,
                    target_entry_hash=target_entry_hash)
                if not freshness.eligible:
                    raise ValueError("Registry publication rejected: " + ", ".join(freshness.reasons))
            if not getattr(self, "_staging_component", False):
                self.save()
        except Exception:
            self._by_path = previous
            self._by_name_key = previous_names
            self.qualified_keys = previous_qualified
            raise
        return rec

    def register_many(self, registrations: list[dict], *, component_members, context=None,
                      component_effects=None) -> list[ConvertedVI]:
        """Publish one complete component in one atomic target-registry replacement.

        Artifact writes precede this barrier and may survive failure. They cannot
        become qualified entries through a partially published component. This
        single-writer operation is not a multi-file or multi-process transaction.
        """
        from copy import copy

        if getattr(self, "_component_commit_guard", None) is not None:
            raise ValueError("component_commit_already_active")
        epoch = context.scope.epoch() if context is not None else None
        expected = {canonical_path_key(path) for path in component_members}
        actual = [canonical_path_key(values["vi_path"]) for values in registrations]
        if not expected or set(actual) != expected or len(actual) != len(expected):
            raise ValueError("component_incomplete")
        for field in ("component_fingerprint", "exported_dependency_fingerprint", "target_entry_hash"):
            values = {item.get(field) for item in registrations}
            if len(values) != 1 or not all(self._valid_hash(value) for value in values):
                raise ValueError("component_identity_mismatch")
        staged = copy(self)
        staged._by_path = dict(self._by_path)
        staged._by_name_key = dict(self._by_name_key)
        staged.qualified_keys = set(self.qualified_keys)
        staged._staging_component = True
        records = [staged.register(**values) for values in registrations]
        if any(record.candidate_only for record in records):
            raise ValueError("component_proof_incomplete")
        if any(review_state(record.artifact.get("code_review")) == "failed" for record in records):
            raise ValueError("component_quality_blocked")
        if component_effects is not None:
            from ..sdk.component import ComponentEffects
            if type(component_effects) is not ComponentEffects or component_effects.context is not context:
                raise ValueError("component_effect_owner_mismatch")
            component_effects.prepare(staged, records)
        snapshots = [asdict(record) for record in records]
        committed = False

        @contextmanager
        def guard():
            nonlocal committed
            with component_effects.guard() if component_effects is not None else nullcontext():
                with self._component_admission(records, snapshots, context, epoch, component_effects):
                    yield
                    if component_effects is not None:
                        component_effects.finish()
                    committed = True

        previous = self._by_path, self._by_name_key, self.qualified_keys
        self._by_path, self._by_name_key, self.qualified_keys = (
            staged._by_path, staged._by_name_key, staged.qualified_keys,
        )
        self._component_commit_guard = guard
        try:
            self.save()
        except BaseException:
            # Never regrant a qualification removed while the staged component
            # was awaiting its final single-writer commit barrier.
            if not committed:
                previous[2].intersection_update(self.qualified_keys)
                self._by_path, self._by_name_key, self.qualified_keys = previous
            raise
        finally:
            self._component_commit_guard = None
        return records

    @contextmanager
    def _component_admission(self, records, snapshots, context, epoch, effects):
        def current():
            if any(self.get_by_path(Path(record.vi_path)) is not record
                   or asdict(record) != snapshot or record.path_key not in self.qualified_keys
                   for record, snapshot in zip(records, snapshots)):
                raise ValueError("component_admission_changed")
        current()
        for record in records:
            decision = self.check_freshness(Path(record.vi_path), ir_hash=record.ir_hash,
                interface_hash=record.interface_hash, semantic_hash=record.semantic_hash,
                dep_keys=list(record.dep_hashes), dep_hashes=record.dep_hashes,
                source_identity=record.source_identity, semantic_state=record.semantic_state,
                generation_policy=record.generation_policy, mode=record.mode,
                component_fingerprint=record.component_fingerprint,
                exported_dependency_fingerprint=record.exported_dependency_fingerprint,
                target_entry_hash=record.target_entry_hash, allow_requalify=False)
            if not decision.eligible:
                raise ValueError("component_final_freshness_rejected")
        # No source reads under the cancellation lock. A later cancellation
        # does not undo a completed registry/effect commit.
        with context.ledger._lock if context is not None else nullcontext():
            current()
            if effects is not None:
                effects.check_prepared()
            if context is not None and not context.scope.accepts(epoch):
                from ..application.context import AdmissionRejected
                raise AdmissionRejected("Component scope no longer current")
            yield

    def reuse_component_effects(self, component_members, *, context, component_effects):
        """Admit preparation effects against existing qualified component bytes.

        Reuse does not rewrite a registry or grant qualification. It shares the
        final admission barrier with a newly generated component.
        """
        from ..sdk.component import ComponentEffects
        if type(component_effects) is not ComponentEffects or component_effects.context is not context:
            raise ValueError("component_effect_owner_mismatch")
        members = {canonical_path_key(path) for path in component_members}
        records = [self.get_by_path(Path(path)) for path in sorted(members)]
        if (not members or any(record is None or record.candidate_only
                or review_state(record.artifact.get("code_review")) == "failed" for record in records)):
            raise ValueError("component_proof_incomplete")
        snapshots = [asdict(record) for record in records]
        epoch = context.scope.epoch()
        component_effects.prepare(self, records)
        with component_effects.guard(), self._component_admission(
                records, snapshots, context, epoch, component_effects):
            component_effects.finish()

    def lookup_many(self, vi_paths: list[Path]) -> list[ConvertedVI]:
        """按路径批量查询，去重保序。"""
        seen: set[str] = set()
        result: list[ConvertedVI] = []
        for p in vi_paths:
            rec = self.get_by_path(p)
            if rec and rec.path_key not in seen:
                seen.add(rec.path_key)
                result.append(rec)
        return result

    def invalidate_dependents(self, changed_path_key: str) -> list[str]:
        """返回直接依赖 changed_path_key 的条目 path_key（不自动删缓存）。"""
        return [k for k, rec in self._by_path.items() if changed_path_key in rec.dep_hashes]

    def all_entries(self) -> list[ConvertedVI]:
        return list(self._by_path.values())


# Observe only the inert ConvertedVI record; registry I/O is not cached.
from ..common.native_snapshot import capture_native_namespace as _capture_emission_record

_EMISSION_RECORD_NATIVE = _capture_emission_record({
    "__name__": __name__, "ConvertedVI": ConvertedVI,
})
_EMISSION_RECORD_NATIVE = (globals(),) + _EMISSION_RECORD_NATIVE[1:]
