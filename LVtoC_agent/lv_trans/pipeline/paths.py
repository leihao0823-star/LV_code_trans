"""Path keys for pipeline dedupe.

Windows paths differ by case and separators; all caches (SDK, registry,
pseudo maps) must use one canonical key so Topology and Batch agree on
whether a VI was already converted.
"""

from __future__ import annotations

from pathlib import Path


def path_key(vi_path: str | Path) -> str:
    """Resolved, lowercased path — stable identity across converters."""
    return str(Path(vi_path).resolve()).lower()
