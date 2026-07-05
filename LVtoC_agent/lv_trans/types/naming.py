"""VI file names → target-language identifiers."""

from __future__ import annotations

import re
from pathlib import Path

from ..bridge.agent import TargetLanguage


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


def normalize_filename(vi_name: str) -> str:
    """Guide §2.4 — VI stem → safe lowercase .py filename."""
    name = vi_name.replace(".vi", "").replace(" ", "_").replace("(", "").replace(")", "")
    name = re.sub(r"[^\w]", "_", name)
    return name.lower() + ".py"
