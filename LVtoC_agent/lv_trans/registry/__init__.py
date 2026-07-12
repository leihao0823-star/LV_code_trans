"""增量构建 registry：哈希版本、ConvertedVI 缓存、SDK 桥接。"""

from .hashing import (
    COMPAT_VERSION,
    GENERATOR_VERSION,
    IR_VERSION,
    REGISTRY_SCHEMA_VERSION,
    SEMANTIC_VERSION,
    TYPE_SYSTEM_VERSION,
    compute_record_hash,
    compute_vi_hash,
    sha256_text,
)
from .registry import ConversionRegistry, ConvertedVI
from .sdk_bridge import sdk_from_registry

__all__ = [
    "COMPAT_VERSION",
    "ConversionRegistry",
    "ConvertedVI",
    "GENERATOR_VERSION",
    "IR_VERSION",
    "REGISTRY_SCHEMA_VERSION",
    "SEMANTIC_VERSION",
    "TYPE_SYSTEM_VERSION",
    "compute_record_hash",
    "compute_vi_hash",
    "sdk_from_registry",
    "sha256_text",
]
