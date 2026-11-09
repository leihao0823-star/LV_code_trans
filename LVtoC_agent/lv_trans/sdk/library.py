"""
跨 VI 共享 SDK：签名 / 枚举 / Cluster / 已转换 IR，避免重复生成与接口漂移。

调用方（codegen、batch merge）通过 lookup 拿到子 VI 约定，再决定是否复用已转换实现。
"""

from __future__ import annotations

import json
import hashlib
import weakref
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..ir.type_codec import type_from_dict, type_from_dtype, type_to_dict
from ..ir.types import LvType
from ..common.output import write_output_text


_PUBLICATION_CANDIDATES = {}
_CONVERTED_WRITES = {}
_SDK_EFFECT_LOCK = threading.RLock()


def _converted_write(sdk, key, *, record=False, token=None):
    """Identity of a completed add_converted_vi, without changing SDK data fields."""
    identity = id(sdk)
    entry = _CONVERTED_WRITES.get(identity)
    if entry is None or entry[0]() is not sdk:
        if not record:
            return None

        def forget(reference):
            current = _CONVERTED_WRITES.get(identity)
            if current is not None and current[0] is reference:
                _CONVERTED_WRITES.pop(identity, None)

        entry = (weakref.ref(sdk, forget), {})
        _CONVERTED_WRITES[identity] = entry
    if record:
        entry[1][key] = object() if token is None else token
    return entry[1].get(key)


def _restore_converted_write(sdk, key, written, previous):
    """Restore a failed proposal's token only while it still owns the entry."""
    entry = _CONVERTED_WRITES.get(id(sdk))
    if entry is not None and entry[0]() is sdk and entry[1].get(key) is written:
        if previous is None:
            entry[1].pop(key, None)
        else:
            entry[1][key] = previous


def _prepare_converted_writes(sdk, changed):
    """Allocate a complete token map before a component's commit point."""
    identity = id(sdk)
    previous = _CONVERTED_WRITES.get(identity)
    def forget(reference):
        current = _CONVERTED_WRITES.get(identity)
        if current is not None and current[0] is reference:
            _CONVERTED_WRITES.pop(identity, None)
    reference = previous[0] if previous is not None and previous[0]() is sdk else weakref.ref(sdk, forget)
    tokens = dict(previous[1]) if previous is not None and previous[0]() is sdk else {}
    tokens.update({key: object() for key in changed})
    return reference, tokens


def _forget_candidate(reference, identity):
    entry = _PUBLICATION_CANDIDATES.get(identity)
    if entry is not None and entry[0] is reference:
        _PUBLICATION_CANDIDATES.pop(identity, None)


def _publication_write_root(sdk, directory):
    entry = _PUBLICATION_CANDIDATES.get(id(sdk))
    if entry is None or entry[0]() is not sdk:
        return
    service = entry[1]()
    if service is None:
        from ..delivery.publication import PublicationError
        raise PublicationError('candidate_owner_unavailable')
    service.require_staging(directory)


def rewrite_renamed_references(code: str, renamed: dict[str, str]) -> str:
    """Rewrite proven incoming SDK globals, preserving literals and lexical bindings."""
    from .merge import rewrite
    return rewrite(code, renamed)


@dataclass
class ParamSignature:
    """端子级签名：生成调用/声明时对齐 LabVIEW 控件语义。"""

    name: str
    label: str = ""  # 控件显示名；与 name 分离，便于人类可读导出
    type_name: str = "ANY"
    default_value: Any = None
    is_indicator: bool = False  # True=输出指示器；False=输入控件
    type_details: dict | None = None

    @property
    def lv_type(self) -> LvType:
        return type_from_dict(self.type_details) if self.type_details is not None else type_from_dtype(self.type_name)


@dataclass
class SubVISignature:
    """单个子 VI 的对外契约；跨项目调用前先对齐 params/returns。"""

    path: str
    description: str = ""
    params: list[ParamSignature] = field(default_factory=list)
    returns: list[ParamSignature] = field(default_factory=list)
    enums: dict[str, dict[str, int]] = field(default_factory=dict)  # 该 VI 局部枚举快照
    clusters: dict[str, dict[str, str]] = field(default_factory=dict)  # 字段名 → 类型名
    declaration_status: str = "inferred"
    output_slots: dict[str, int] = field(default_factory=dict)
    signature_schema: int = 2
    target_abis: dict[str, str] = field(default_factory=dict)


@dataclass
class MergeReport:
    """跨项目 SDK 合并结果（指南里程碑 M3：冲突处理）。"""

    added_signatures: int = 0
    added_enums: int = 0
    added_clusters: int = 0
    added_functions: int = 0
    added_helpers: int = 0
    # 每条: {"kind": "enum|cluster|signature|function", "name": ..., "resolution": ...}
    conflicts: list[dict[str, str]] = field(default_factory=list)
    # 冲突枚举/Cluster 在目标库中的改名映射: 原名 → 新名
    renamed: dict[str, str] = field(default_factory=dict)
    # 因改名映射被自动重写引用的合入代码条数（converted_python + helpers）
    rewritten_code: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SDKLibrary:
    """
    跨 VI / 跨项目共享库：统一签名与已转换产物，使后转换 VI 可直接调用先转换的子 VI。

    字段用意：
    - subvi_signatures: 路径键 → 接口契约（lookup 首选）
    - enums / clusters: 全局类型表，避免同结构重复定义
    - helper_functions: 手写/抽取辅助代码，按需导出到 sdk/helpers.py
    - converted_functions / converted_python: IR 与源码缓存，供复用与 merge 回灌
    """

    subvi_signatures: dict[str, SubVISignature] = field(default_factory=dict)
    enums: dict[str, dict[str, int]] = field(default_factory=dict)
    clusters: dict[str, dict[str, str]] = field(default_factory=dict)
    helper_functions: dict[str, str] = field(default_factory=dict)
    converted_functions: dict[str, dict[str, Any]] = field(default_factory=dict)
    converted_python: dict[str, str] = field(default_factory=dict)

    def bind_publication_candidate(self, service):
        from ..delivery.publication import PublicationService
        if type(service) is not PublicationService:
            raise TypeError('Expected a concrete publication service')
        identity = id(self)
        existing = _PUBLICATION_CANDIDATES.get(identity)
        if existing is not None and existing[0]() is self and existing[1]() is not service:
            raise ValueError('SDK candidate already belongs to another request')
        reference = weakref.ref(self, lambda ref: _forget_candidate(ref, identity))
        _PUBLICATION_CANDIDATES[identity] = (reference, weakref.ref(service))

    def publication_owner(self):
        entry = _PUBLICATION_CANDIDATES.get(id(self))
        if entry is None or entry[0]() is not self:
            return None
        service = entry[1]()
        if service is None:
            from ..delivery.publication import PublicationError
            raise PublicationError('candidate_owner_unavailable')
        return service

    def get_subvi_signature(self, path: str) -> SubVISignature | None:
        """按路径/stem 查找签名；磁盘键可能是 stem，故需回退到 IR 再推导。"""
        key = str(Path(path).resolve()).lower()
        # Prefer the resolved-path entry written by add_converted_vi (codegen order).
        hit = self.subvi_signatures.get(key)
        if hit is not None and (hit.params or hit.returns or hit.declaration_status == "declared"):
            return hit
        stem = Path(path).stem.lower()
        matches: list[SubVISignature] = []
        for k, sig in self.subvi_signatures.items():
            if k.lower() == key or Path(k).stem.lower() == stem:
                if sig.declaration_status == "declared" and str(Path(sig.path).resolve()).lower() != key:
                    continue
                matches.append(sig)
        if len({str(Path(sig.path).resolve()).lower() for sig in matches}) > 1:
            return None
        if matches:
            # Prefer non-empty params (converted VI) over COM/inferred placeholders.
            matches.sort(
                key=lambda s: (len(s.params) + len(s.returns), bool(s.params)),
                reverse=True,
            )
            return matches[0]
        ir = self.get_converted_function(path)
        if ir is not None:
            return self._ir_to_signature(path, ir)
        return None

    def get_converted_function(self, path: str) -> dict[str, Any] | None:
        """Resolve exact identity first; stem fallback is legacy and unambiguous only."""
        key = str(Path(path).resolve()).lower()
        for candidate in (key, path):
            if candidate in self.converted_functions:
                return self.converted_functions[candidate]
        stem = Path(path).stem.lower().replace(" ", "_")
        matches = []
        for candidate, metadata in self.converted_functions.items():
            candidate_key = str(Path(candidate).resolve()).lower()
            if candidate_key == key:
                return metadata
            if Path(candidate).stem.lower().replace(" ", "_") != stem:
                continue
            if metadata.get("interface_status") in ("declared", "failed"):
                continue
            matches.append(metadata)
        return matches[0] if len(matches) == 1 else None

    def get_or_create_enum(self, label: str, names: list[str], values: list[int]) -> str:
        """内容相同则复用已有枚举名；否则 sanitize 后去重命名，保证稳定标识符。"""
        variants = dict(zip(names, values))
        for name, existing in self.enums.items():
            if existing == variants:
                return name
        enum_name = self._sanitize(label) or "Enum"
        base = enum_name
        i = 2
        while enum_name in self.enums:
            enum_name = f"{base}_{i}"
            i += 1
        self.enums[enum_name] = variants
        return enum_name

    def get_or_create_cluster(self, label: str, fields: dict[str, str]) -> str:
        """字段集合相同则复用；冲突时另起名，避免静默覆盖类型。"""
        for name, existing in self.clusters.items():
            if existing == fields:
                return name
        cluster_name = self._sanitize(label) or "Cluster"
        base = cluster_name
        i = 2
        while cluster_name in self.clusters:
            cluster_name = f"{base}_{i}"
            i += 1
        self.clusters[cluster_name] = dict(fields)
        return cluster_name

    def add_converted_vi(self, path: str, ir: dict[str, Any], code: str) -> None:
        """登记一次成功转换：IR + 源码 + 签名一并写入，供后续 VI 复用。"""
        with _SDK_EFFECT_LOCK:
            self._add_converted_vi(path, ir, code)

    def prepare_converted_vi(self, path: str, ir: dict[str, Any], code: str, *, validate, context=None):
        """Prepare a detached triplet for a consumer with live admission checks."""
        from .converted import ConvertedVIProposal
        return ConvertedVIProposal(self, path, ir, code, validate=validate, context=context)

    def _add_converted_vi(self, path: str, ir: dict[str, Any], code: str, *, _write_token=None) -> None:
        key = str(Path(path).resolve()).lower()
        tables = (self.converted_functions, self.converted_python, self.subvi_signatures)
        previous = [(key in table, table.get(key)) for table in tables]
        previous_write = _converted_write(self, key)
        try:
            self.converted_functions[key] = ir
            self.converted_python[key] = code
            self._store_converted_signature(path, ir, key)
            if _converted_write(self, key) is not previous_write:
                raise ValueError('converted_write_superseded')
        except BaseException:
            if _converted_write(self, key) is not previous_write:
                # A completed reentrant writer now owns all three values.
                # An older failing attempt must not undo that replacement.
                raise
            for table, (present, value) in zip(tables, previous):
                if present:
                    table[key] = value
                else:
                    table.pop(key, None)
            raise
        _converted_write(self, key, record=True, token=_write_token)

    def _effect_tokens(self):
        with _SDK_EFFECT_LOCK:
            return tuple((key, _converted_write(self, key)) for key in sorted(
                set(self.converted_functions) | set(self.converted_python) | set(self.subvi_signatures)))

    def _commit_candidate_state(self, candidate, expected, tokens, context, epoch):
        """Explicit native in-memory candidate commit, never publication authority.

        Native converted writers share this lock. Direct concurrent edits of public
        dictionaries are outside this opt-in exclusive-owner contract.
        """
        from ..application import producer_materials as values
        from ..application.context import AdmissionRejected
        if type(self) is not SDKLibrary or type(candidate) is not SDKLibrary:
            raise ValueError('native_sdk_required')
        # All decoding/allocation and signature work precede the commit point.
        prepared = dict(vars(candidate))
        if set(prepared) != set(self.__dataclass_fields__) or any(type(v) is not dict for v in prepared.values()):
            raise ValueError('native_sdk_tables_required')
        with _SDK_EFFECT_LOCK, context.ledger._lock:
            if (self.publication_owner() is not None or candidate.publication_owner() is not None
                    or not values.native() or values._capture(self) != expected
                    or self._effect_tokens() != tokens):
                raise ValueError('sdk_effect_precondition_changed')
            for name in ('converted_functions', 'converted_python'):
                if values._capture(prepared[name]) != values._capture(getattr(self, name)):
                    raise ValueError('converted_effect_contract_required')
                prepared[name] = getattr(self, name)
            signatures = dict(prepared['subvi_signatures'])
            for key in set(self.converted_functions) | set(self.converted_python):
                if ((key in signatures) != (key in self.subvi_signatures)
                        or (key in signatures and values._capture(signatures[key]) !=
                            values._capture(self.subvi_signatures[key]))):
                    raise ValueError('converted_signature_effect_contract_required')
            for key, previous in self.subvi_signatures.items():
                if key in signatures and values._capture(signatures[key]) == values._capture(previous):
                    signatures[key] = previous
                elif key in self.converted_functions or key in self.converted_python:
                    raise ValueError('converted_signature_effect_contract_required')
            prepared['subvi_signatures'] = signatures
            if values._capture(SDKLibrary(**prepared)) != values._capture(candidate):
                raise ValueError('sdk_effect_alias_contract_required')
            if not context.scope.accepts(epoch):
                raise AdmissionRejected('SDK effect scope no longer current')
            after_tokens = tuple((key, _converted_write(self, key)) for key in sorted(
                set(prepared['converted_functions']) | set(prepared['converted_python']) | set(signatures)))
            # One builtin dictionary update replaces all six table references.
            # No user callbacks, I/O, signature computation or cancellation await
            # occurs between the three converted-table assignments.
            vars(self).update(prepared)
            return after_tokens

    def add_converted_signature(self, path: str, ir: dict[str, Any]) -> None:
        """Register connector/ABI declarations without publishing an implementation."""
        key = str(Path(path).resolve()).lower()
        self._store_converted_signature(path, ir, key)

    def _store_converted_signature(self, path: str, ir: dict[str, Any], key: str) -> None:
        sig = self._ir_to_signature(path, ir)
        # Never clobber a richer signature with an empty IR-derived one.
        existing = self.subvi_signatures.get(key)
        if sig.params or sig.returns or sig.declaration_status == "declared" or existing is None:
            self.subvi_signatures[key] = sig
        elif existing is not None:
            self.subvi_signatures[key] = existing

    def merge_enum(self, enum_name: str, variants: dict[str, int]) -> str:
        """Guide §6.3 — union variants when new definition is a superset."""
        if enum_name not in self.enums:
            self.enums[enum_name] = dict(variants)
            return enum_name
        existing = self.enums[enum_name]
        # 共有变体取值全部一致 → 并集合并（含对方新增变体）；否则冲突改名。
        if all(existing[k] == v for k, v in variants.items() if k in existing):
            merged = dict(existing)
            for k, v in variants.items():
                if k not in merged:
                    merged[k] = v
            self.enums[enum_name] = merged
            return enum_name
        return self.get_or_create_enum(enum_name, list(variants.keys()), list(variants.values()))

    def merge_cluster(self, cluster_name: str, fields: dict[str, str]) -> str:
        """同名Cluster合并：字段类型无冲突则取并集，否则另起新名。"""
        if cluster_name not in self.clusters:
            self.clusters[cluster_name] = dict(fields)
            return cluster_name
        existing = self.clusters[cluster_name]
        if all(existing.get(k) == t for k, t in fields.items() if k in existing):
            merged = dict(existing)
            for k, t in fields.items():
                if k not in merged:
                    merged[k] = t
            self.clusters[cluster_name] = merged
            return cluster_name
        return self.get_or_create_cluster(cluster_name, fields)

    def merge(self, other: "SDKLibrary") -> MergeReport:
        """Preflight an isolated merge; commit six tables and owner only on success."""
        from .merge import TABLES, prepare
        owner, incoming = self.publication_owner(), other.publication_owner()
        if incoming is not None and owner is not None and owner is not incoming:
            from ..delivery.publication import PublicationError
            raise PublicationError('candidate_sdk_request_mismatch')
        tables, report = prepare(self, other)
        if self.publication_owner() is not owner or other.publication_owner() is not incoming:
            from .merge import SDKMergeError
            raise SDKMergeError('candidate_owner_changed')
        previous = {name: getattr(self, name) for name in TABLES}
        prior_binding = _PUBLICATION_CANDIDATES.get(id(self))
        try:
            if incoming is not None and owner is None:
                self.bind_publication_candidate(incoming)
            vars(self).update(tables)
        except BaseException:
            vars(self).update(previous)
            if prior_binding is None:
                _PUBLICATION_CANDIDATES.pop(id(self), None)
            else:
                _PUBLICATION_CANDIDATES[id(self)] = prior_binding
            raise
        return report

    def export_enums_py(self) -> str:
        """导出可 import 的枚举类源码（供生成工程直接引用）。"""
        lines: list[str] = []
        for enum_name, variants in sorted(self.enums.items()):
            lines.append(f"class {enum_name}:")
            for variant_name, value in variants.items():
                safe = (
                    variant_name.upper()
                    .replace(" ", "_")
                    .replace("(", "")
                    .replace(")", "")
                    .replace(":", "_")
                )
                safe = "".join(c if c.isalnum() or c == "_" else "_" for c in safe) or "VALUE"
                lines.append(f"    {safe} = {value}")
            lines.append("")
        return "\n".join(lines)

    def export_clusters_py(self) -> str:
        """导出 Cluster → dataclass 源码；默认值按 LV 类型给出，避免调用方手填。"""
        lines = [
            "from dataclasses import dataclass, field",
            "from typing import Any, Dict, List, Optional",
            "",
        ]
        for cluster_name, fields in sorted(self.clusters.items()):
            lines.append("@dataclass")
            lines.append(f"class {cluster_name}:")
            if not fields:
                lines.append("    pass")
            else:
                for field_name, field_type in fields.items():
                    py_type = self._type_name_to_python(field_type)
                    default = self._default_for_type_name(field_type)
                    safe_name = field_name.replace(" ", "_").replace("(", "").replace(")", "")
                    lines.append(f"    {safe_name}: {py_type} = {default}")
            lines.append("")
        return "\n".join(lines)

    def export_helpers_py(self) -> str:
        """拼接 helper 源码块；注释保留原 VI 路径便于溯源。"""
        lines: list[str] = []
        for vi_path in sorted(self.helper_functions):
            lines.append(f"# 对应子VI: {vi_path}")
            lines.append(self.helper_functions[vi_path])
            lines.append("")
        return "\n".join(lines)

    def write_bundle_files(self, sdk_dir: str | Path, *, publication_service=None) -> Path:
        """把可 import 的 bundle 文件（__init__/enums/dataclasses/helpers）写入指定目录。"""
        if publication_service is not None:
            from ..delivery.publication import PublicationService
            if type(publication_service) is not PublicationService:
                raise TypeError("Expected a concrete publication service")
            return publication_service.export_sdk()
        _publication_write_root(self, sdk_dir)
        sdk_dir = Path(sdk_dir)
        sdk_dir.mkdir(parents=True, exist_ok=True)
        write_output_text(sdk_dir / "__init__.py", '"""Shared SDK for converted LabVIEW VIs."""\n', encoding="utf-8")
        write_output_text(sdk_dir / "enums.py", self.export_enums_py() or "pass\n", encoding="utf-8")
        write_output_text(sdk_dir / "dataclasses.py", self.export_clusters_py() or "pass\n", encoding="utf-8")
        write_output_text(sdk_dir / "helpers.py", self.export_helpers_py() or "pass\n", encoding="utf-8")
        return sdk_dir

    def write_python_bundle(self, output_root: str | Path, *, publication_service=None) -> Path:
        """Guide §5.5 step 2.7 — 写出可 import 的 sdk/ 并顺带 save 持久化 JSON。"""
        if publication_service is not None:
            return self.write_bundle_files(output_root, publication_service=publication_service)
        sdk_dir = self.write_bundle_files(Path(output_root) / "sdk")
        self.save(sdk_dir)
        return sdk_dir

    def save(self, directory: str | Path, *, compact_filenames: bool = False) -> None:
        """
        持久化到目录：JSON 存结构，converted_* 按 stem 拆文件。
        index.json 把 stem 映回原始路径键，load 时才能恢复跨机路径。
        compact_filenames 仅缩短文件名；索引、接口及代码内容保持原格式。
        """
        _publication_write_root(self, directory)
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        write_output_text(root / "subvi_signatures.json",
            json.dumps({k: asdict(v) for k, v in self.subvi_signatures.items()}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        write_output_text(root / "enums.json", json.dumps(self.enums, ensure_ascii=False, indent=2), encoding="utf-8")
        write_output_text(root / "clusters.json", json.dumps(self.clusters, ensure_ascii=False, indent=2), encoding="utf-8")
        if self.helper_functions:
            lines = [self.helper_functions[k] for k in sorted(self.helper_functions)]
            write_output_text(root / "helper_functions.py", "\n\n".join(lines) + "\n", encoding="utf-8")
        conv = root / "converted_functions"
        conv.mkdir(exist_ok=True)
        code_dir = root / "converted_python"
        if self.converted_python:
            code_dir.mkdir(exist_ok=True)
        index: dict[str, str] = {}
        used: set[str] = set()
        for k, ir in self.converted_functions.items():
            stem = ("vi_" + hashlib.sha256(k.encode("utf-8")).hexdigest()[:16]
                    if compact_filenames else Path(k).stem.replace(" ", "_"))
            base, i = stem, 2
            while stem in used:
                stem = f"{base}_{i}"
                i += 1
            used.add(stem)
            index[stem] = k
            write_output_text(conv / f"{stem}.json", json.dumps(ir, ensure_ascii=False, indent=2), encoding="utf-8")
            code = self.converted_python.get(k)
            if code is not None:
                write_output_text(code_dir / f"{stem}.py", code, encoding="utf-8")
        write_output_text(conv / "index.json", json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, directory: str | Path) -> "SDKLibrary":
        """从 save 目录恢复；缺文件视为空表，便于增量/部分 SDK 目录。"""
        root = Path(directory)
        sdk = cls()
        sig_path = root / "subvi_signatures.json"
        if sig_path.exists():
            data = json.loads(sig_path.read_text(encoding="utf-8"))
            for k, v in data.items():
                sdk.subvi_signatures[k] = SubVISignature(
                    path=v.get("path", k),
                    description=v.get("description", ""),
                    params=[ParamSignature(**p) for p in v.get("params", [])],
                    returns=[ParamSignature(**p) for p in v.get("returns", [])],
                    enums=v.get("enums", {}),
                    clusters=v.get("clusters", {}),
                    declaration_status=v.get("declaration_status", "inferred"),
                    output_slots=v.get("output_slots", {}),
                    signature_schema=v.get("signature_schema", 1),
                    target_abis=v.get("target_abis", {}),
                )
        if (root / "enums.json").exists():
            sdk.enums = json.loads((root / "enums.json").read_text(encoding="utf-8"))
        if (root / "clusters.json").exists():
            sdk.clusters = json.loads((root / "clusters.json").read_text(encoding="utf-8"))
        helper_path = root / "helper_functions.py"
        if helper_path.exists():
            sdk.helper_functions["__bundle__"] = helper_path.read_text(encoding="utf-8")
        conv = root / "converted_functions"
        if conv.is_dir():
            index: dict[str, str] = {}
            idx_path = conv / "index.json"
            if idx_path.exists():
                try:
                    index = json.loads(idx_path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    index = {}
            code_dir = root / "converted_python"
            for fp in conv.glob("*.json"):
                if fp.name == "index.json":
                    continue
                try:
                    ir = json.loads(fp.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue
                key = index.get(fp.stem, fp.stem.lower())
                sdk.converted_functions[key] = ir
                code_path = code_dir / f"{fp.stem}.py"
                if code_path.exists():
                    sdk.converted_python[key] = code_path.read_text(encoding="utf-8")
        return sdk

    @staticmethod
    def _type_name_to_python(type_name: str) -> str:
        mapping = {
            "I32": "int",
            "I64": "int",
            "U16": "int",
            "F64": "float",
            "BOOL": "bool",
            "STRING": "str",
            "PATH": "str",
            "ARRAY": "list",
            "ANY": "Any",
        }
        return mapping.get((type_name or "ANY").upper(), "Any")

    @staticmethod
    def _default_for_type_name(type_name: str) -> str:
        mapping = {
            "I32": "0",
            "I64": "0",
            "U16": "0",
            "F64": "0.0",
            "BOOL": "False",
            "STRING": '""',
            "PATH": '""',
            "ARRAY": "field(default_factory=list)",
        }
        return mapping.get((type_name or "ANY").upper(), "None")

    @staticmethod
    def _sanitize(label: str) -> str:
        import re

        s = re.sub(r"[^a-zA-Z0-9]+", "_", (label or "").strip()).strip("_")
        return s[:64]

    @staticmethod
    def _ir_to_signature(path: str, ir: dict[str, Any]) -> SubVISignature:
        """从已转换 IR 反推签名；lookup 命中 converted_functions 但无独立签名表时用。"""
        inputs = ir.get("params")
        outputs = ir.get("returns")
        if inputs is None:
            inputs = [t for t in ir.get("terminals", []) if t.get("direction") in ("input", "input_output")]
        if outputs is None:
            outputs = [t for t in ir.get("terminals", []) if t.get("direction") in ("output", "input_output")]

        def parameter(item, indicator=False):
            details = item.get("type_details")
            if details is not None:
                details = type_to_dict(type_from_dict(details))
            return ParamSignature(
                name=item.get("name", ""), label=item.get("label", item.get("name", "")),
                type_name=item.get("type", "ANY"), is_indicator=indicator,
                default_value=item.get("default"), type_details=details,
            )

        return SubVISignature(
            path=path, params=[parameter(p) for p in inputs],
            returns=[parameter(r, True) for r in outputs],
            declaration_status=ir.get("interface_status", "inferred"),
            output_slots=ir.get("output_slots", {}), target_abis=ir.get("target_abis", {}),
        )


from ..common.native_snapshot import capture_native_namespace as _capture_producer_records


_PRODUCER_RECORDS_NATIVE = _capture_producer_records({
    "__name__": __name__,
    "SDKLibrary": SDKLibrary,
    "SubVISignature": SubVISignature,
    "ParamSignature": ParamSignature,
})
_PRODUCER_RECORDS_NATIVE = (globals(),) + _PRODUCER_RECORDS_NATIVE[1:]
