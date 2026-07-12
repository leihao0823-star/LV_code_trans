"""Content hashing for incremental build (CMake/Bazel-style).

版本常量被 ConversionRegistry.is_stale 引用：任意常量上调都会使旧条目失效并重转。
record_hash 刻意不包含伪代码原文哈希，避免仅排版变化触发级联重编。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

# 下列常量与 registry JSON 字段对齐；递增即全局失效缓存
REGISTRY_SCHEMA_VERSION = 4
IR_VERSION = 2
SEMANTIC_VERSION = 1
GENERATOR_VERSION = 3
TYPE_SYSTEM_VERSION = 1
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
