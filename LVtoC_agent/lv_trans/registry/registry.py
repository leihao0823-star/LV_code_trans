"""Hash-based conversion registry with IR hash and dependency propagation."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..bridge.agent import TargetLanguage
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
)
from ..types.naming import normalize_key, vi_to_function_name


@dataclass
class ConvertedVI:
    vi_path: str
    vi_name: str
    function_name: str
    target: str
    source_file: str
    header_file: str | None = None
    signature: str = ""
    pseudo_file: str = ""
    ir_file: str = ""
    vi_hash: str = ""
    ir_hash: str = ""
    interface_hash: str = ""
    record_hash: str = ""
    dep_hashes: dict[str, str] = field(default_factory=dict)
    scc_group: str | None = None
    scc_strategy: str = "none"
    vi_mode: str = "function"
    registry_version: int = REGISTRY_SCHEMA_VERSION
    ir_version: int = 0
    generator_version: int = 0
    type_system_version: int = 0
    semantic_version: int = 0
    semantic_hash: str = ""
    capability_strategy: str = "standard"
    converted_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    @property
    def path_key(self) -> str:
        return str(Path(self.vi_path).resolve()).lower()


class ConversionRegistry:
    """
    Incremental build cache.

    Stale when:
    - ir_hash or interface_hash changes
    - any direct dependency record_hash changes (propagation)
  - registry schema version mismatch
    """

    REGISTRY_FILE = "conversion_registry.json"

    def __init__(self, output_dir: Path, target: TargetLanguage):
        self.output_dir = output_dir.resolve()
        self.target = target
        self._path: Path = resolve_report_file(self.output_dir, self.REGISTRY_FILE)
        self._by_path: dict[str, ConvertedVI] = {}
        self._by_name_key: dict[str, ConvertedVI] = {}
        self._schema_version = REGISTRY_SCHEMA_VERSION
        self.load()

    def load(self) -> None:
        if not self._path.exists():
            return
        data = json.loads(self._path.read_text(encoding="utf-8"))
        self._schema_version = data.get("version", 1)
        for entry in data.get("entries", []):
            entry.pop("pseudo_hash", None)
            rec = ConvertedVI(**{k: v for k, v in entry.items() if k in ConvertedVI.__dataclass_fields__})
            if rec.target != self.target.value:
                continue
            if self._schema_version < REGISTRY_SCHEMA_VERSION and not rec.ir_hash:
                continue
            self._register_keys(rec)

    def save(self) -> None:
        ensure_reports_dir(self.output_dir)
        self._path = report_path(self.output_dir, self.REGISTRY_FILE)
        entries = [asdict(v) for v in self._by_path.values()]
        self._path.write_text(
            json.dumps({"version": REGISTRY_SCHEMA_VERSION, "entries": entries}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _register_keys(self, rec: ConvertedVI) -> None:
        self._by_path[rec.path_key] = rec
        self._by_name_key[normalize_key(rec.vi_name)] = rec
        self._by_name_key[normalize_key(rec.function_name)] = rec

    def get_by_path(self, vi_path: Path) -> ConvertedVI | None:
        return self._by_path.get(str(vi_path.resolve()).lower())

    def is_stale(
        self,
        vi_path: Path,
        *,
        ir_hash: str,
        interface_hash: str,
        semantic_hash: str,
        dep_keys: list[str],
    ) -> bool:
        rec = self.get_by_path(vi_path)
        if rec is None:
            return True
        if not Path(rec.source_file).exists():
            return True
        if rec.registry_version < REGISTRY_SCHEMA_VERSION:
            return True
        if rec.ir_version < IR_VERSION:
            return True
        if rec.generator_version < GENERATOR_VERSION:
            return True
        if rec.type_system_version < TYPE_SYSTEM_VERSION:
            return True
        if rec.semantic_version < SEMANTIC_VERSION and semantic_hash:
            return True
        if rec.ir_hash != ir_hash:
            return True
        if rec.interface_hash != interface_hash:
            return True
        if semantic_hash and rec.semantic_hash != semantic_hash:
            return True
        for dk in dep_keys:
            dep_rec = self._by_path.get(dk)
            if dep_rec is None:
                return True
            if rec.dep_hashes.get(dk) != dep_rec.record_hash:
                return True
        return False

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
    ) -> ConvertedVI:
        vi_path = vi_path.resolve()
        dep_hashes = dep_hashes or {}
        record_hash = compute_record_hash(ir_hash, interface_hash, dep_hashes)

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
            semantic_version=SEMANTIC_VERSION if semantic_hash else 0,
        )
        self._register_keys(rec)
        self.save()
        return rec

    def lookup_many(self, vi_paths: list[Path]) -> list[ConvertedVI]:
        seen: set[str] = set()
        result: list[ConvertedVI] = []
        for p in vi_paths:
            rec = self.get_by_path(p)
            if rec and rec.path_key not in seen:
                seen.add(rec.path_key)
                result.append(rec)
        return result

    def invalidate_dependents(self, changed_path_key: str) -> list[str]:
        return [k for k, rec in self._by_path.items() if changed_path_key in rec.dep_hashes]

    def all_entries(self) -> list[ConvertedVI]:
        return list(self._by_path.values())
