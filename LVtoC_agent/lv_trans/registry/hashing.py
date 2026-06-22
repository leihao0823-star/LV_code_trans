"""Content hashing for incremental build (CMake/Bazel-style)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

REGISTRY_SCHEMA_VERSION = 4
IR_VERSION = 2
SEMANTIC_VERSION = 1
GENERATOR_VERSION = 3
TYPE_SYSTEM_VERSION = 1
COMPAT_VERSION = 1


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_vi_hash(vi_path: Path) -> str:
    return sha256_file(vi_path.resolve())


def compute_record_hash(
    ir_hash: str,
    interface_hash: str,
    dep_hashes: dict[str, str],
) -> str:
    """record_hash = ir_hash + interface_hash + dep_hashes (no pseudo_hash)."""
    dep_blob = json.dumps(dep_hashes, sort_keys=True)
    return sha256_text(f"{ir_hash}|{interface_hash}|{dep_blob}")
