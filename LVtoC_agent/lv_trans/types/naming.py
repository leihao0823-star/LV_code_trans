"""VI file names → target-language identifiers."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from ..contracts.targets import TargetLanguage


def normalize_key(name: str) -> str:
    """Case-insensitive key for matching VI stems and pseudo-code calls."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def vi_to_function_name(vi_path: Path, lang: TargetLanguage) -> str:
    """
    Map VI stem to a valid function/module identifier.

    Preserves the source VI name (word casing); spaces and hyphens become ``_``.
    Example: ``StarSim FPGA AC Machine Para To DFIG Para.vi``
    → ``StarSim_FPGA_AC_Machine_Para_To_DFIG_Para``
    """
    stem = vi_path.stem.strip()
    if not stem:
        return "unnamed_vi"

    name = re.sub(r"[\s\-]+", "_", stem)
    name = re.sub(r"[^\w]", "", name, flags=re.ASCII)
    name = re.sub(r"_+", "_", name).strip("_")
    if not name:
        return "unnamed_vi"
    if name[0].isdigit():
        name = f"vi_{name}"
    return name


def vi_to_module_name(vi_path: Path) -> str:
    """Python module name (file without extension)."""
    return vi_to_function_name(vi_path, TargetLanguage.PYTHON)


def bounded_path_component(value: str, max_chars: int = 48, *, hash_source: str | None = None) -> str:
    """Bound an already sanitized filename component, retaining its full identity."""
    if max_chars < 12:
        raise ValueError("max_chars must leave room for a prefix and identity hash")
    if len(value) <= max_chars:
        return value
    digest = hashlib.sha256((hash_source or value).encode("utf-8")).hexdigest()[:10]
    return value[:max_chars - 11].rstrip("_") + "_" + digest


def normalize_filename(vi_name: str) -> str:
    """Guide §2.4 — VI stem → safe lowercase .py filename."""
    name = vi_name.replace(".vi", "").replace(" ", "_").replace("(", "").replace(")", "")
    name = re.sub(r"[^\w]", "_", name)
    return bounded_path_component(name.lower(), 64, hash_source=vi_name) + ".py"


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
