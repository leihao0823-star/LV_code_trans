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
    converted_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    @property
    def path_key(self) -> str:
        """大小写不敏感的绝对路径键（Windows 友好）。"""
        return str(Path(self.vi_path).resolve()).lower()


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
        self.target = target
        self._path: Path = resolve_report_file(self.output_dir, self.REGISTRY_FILE)
        self._by_path: dict[str, ConvertedVI] = {}
        self._by_name_key: dict[str, ConvertedVI] = {}
        self._schema_version = REGISTRY_SCHEMA_VERSION
        self.load()

    def load(self) -> None:
        """从 disk 装载；过滤非当前 target，并丢弃无 ir_hash 的旧 schema 条目。"""
        if not self._path.exists():
            return
        data = json.loads(self._path.read_text(encoding="utf-8"))
        self._schema_version = data.get("version", 1)
        for entry in data.get("entries", []):
            entry.pop("pseudo_hash", None)  # 遗留字段，不再参与哈希
            rec = ConvertedVI(**{k: v for k, v in entry.items() if k in ConvertedVI.__dataclass_fields__})
            if rec.target != self.target.value:
                continue
            if self._schema_version < REGISTRY_SCHEMA_VERSION and not rec.ir_hash:
                continue
            self._register_keys(rec)

    def save(self) -> None:
        """原子性不强：整文件重写；调用方应在单 VI register 后立即 save。"""
        ensure_reports_dir(self.output_dir)
        self._path = report_path(self.output_dir, self.REGISTRY_FILE)
        entries = [asdict(v) for v in self._by_path.values()]
        self._path.write_text(
            json.dumps({"version": REGISTRY_SCHEMA_VERSION, "entries": entries}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _register_keys(self, rec: ConvertedVI) -> None:
        self._by_path[rec.path_key] = rec
        # 名称索引便于按 stem / 函数名回查（可能碰撞，path 为准）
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
        """True = 需要重新转换。dep_keys 为直接依赖的 path_key 列表。"""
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
        """登记成功转换结果并立即落盘。"""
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
