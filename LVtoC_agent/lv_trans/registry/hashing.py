"""Content hashing for incremental build (CMake/Bazel-style).

版本常量被 ConversionRegistry.is_stale 引用：任意常量上调都会使旧条目失效并重转。
record_hash 刻意不包含伪代码原文哈希，避免仅排版变化触发级联重编。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Iterable, Mapping, Tuple

# 下列常量与 registry JSON 字段对齐；递增即全局失效缓存
REGISTRY_SCHEMA_VERSION = 5
IR_VERSION = 3
SEMANTIC_VERSION = 1
# Epoch 10 binds legacy scalar C calls to their candidate output-pointer declaration.
GENERATOR_VERSION = 10
TYPE_SYSTEM_VERSION = 2
COMPAT_VERSION = 1


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    """流式读文件，避免大 VI 二进制一次性进内存。"""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_vi_hash(vi_path: Path) -> str:
    """VI 二进制内容哈希（变更检测辅助，不单独驱动 stale）。"""
    return sha256_file(vi_path.resolve())


def compute_record_hash(
    ir_hash: str,
    interface_hash: str,
    dep_hashes: dict[str, str],
) -> str:
    """record_hash = ir_hash + interface_hash + dep_hashes（不含 pseudo_hash）。

    下游 VI 通过比较依赖方的 record_hash 做传播失效。
    """
    dep_blob = json.dumps(dep_hashes, sort_keys=True)
    return sha256_text(f"{ir_hash}|{interface_hash}|{dep_blob}")


def canonical_path_key(path: Any) -> str:
    """Resolved filesystem identity, using the host's case semantics."""
    return os.path.normcase(str(Path(path).resolve())).replace("\\", "/")


def canonical_path_digest(path: Any, length: int = 16) -> str:
    if not 1 <= length <= 64:
        raise ValueError("Path digest length must be between 1 and 64")
    return sha256_text(canonical_path_key(path))[:length]


def stable_json_hash(data: Any) -> str:
    return sha256_text(json.dumps(data, sort_keys=True, ensure_ascii=False,
                                  separators=(",", ":"), allow_nan=False))


def member_intrinsic_fingerprint(facts: Mapping[str, Any]) -> str:
    """Hash local facts only; callers must not supply recursive record hashes."""
    return stable_json_hash({"identity_schema": 1, "member": dict(facts)})


def component_fingerprint(members: Mapping[str, str],
                          internal_edges: Iterable[Tuple[str, str]],
                          strategy: str = "scc-v1") -> str:
    edges = sorted(set(tuple(edge) for edge in internal_edges))
    if any(len(edge) != 2 or edge[0] not in members or edge[1] not in members for edge in edges):
        raise ValueError("Component edges must connect members of the component")
    return stable_json_hash({"identity_schema": 1, "members": dict(members),
                             "internal_edges": edges, "strategy": strategy})


def exported_dependency_fingerprint(component: str, external_exports: Mapping[str, str]) -> str:
    """Only external component exports enter this DAG-level fingerprint."""
    return stable_json_hash({"identity_schema": 1, "component": component,
                             "external_exports": dict(external_exports)})


def target_entry_hash(exported: str, target: str, **identity: Any) -> str:
    return stable_json_hash({"identity_schema": 1, "proof_schema": 1,
                             "exported": exported, "target": getattr(target, "value", target),
                             "identity": identity})
