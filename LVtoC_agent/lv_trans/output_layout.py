"""Output directory layout — code vs JSON reports vs intermediate cache."""

from __future__ import annotations

from pathlib import Path

from .bridge.agent import TargetLanguage

CACHE_DIRNAME = ".lv_trans"
REPORTS_DIRNAME = "reports"


def cache_dir(output_dir: Path) -> Path:
    return output_dir / CACHE_DIRNAME


def reports_dir(output_dir: Path) -> Path:
    """Human-readable JSON (batch report, records, metrics) — separate from code."""
    return output_dir / REPORTS_DIRNAME


def report_path(output_dir: Path, filename: str) -> Path:
    return reports_dir(output_dir) / filename


def code_dir(output_dir: Path, target: TargetLanguage) -> Path:
    return output_dir / target.value


def pseudo_dir(output_dir: Path) -> Path:
    return cache_dir(output_dir) / "pseudo"


def ir_dir(output_dir: Path) -> Path:
    return cache_dir(output_dir) / "ir"


def semantic_dir(output_dir: Path) -> Path:
    return cache_dir(output_dir) / "semantic"


def quality_dir(output_dir: Path) -> Path:
    return cache_dir(output_dir) / "quality"


def lowering_dir(output_dir: Path) -> Path:
    return cache_dir(output_dir) / "lowering"


def extract_record_path(output_dir: Path, vi_stem: str) -> Path:
    """Single JSON per VI: pseudo + subvi_info (no separate .meta.json)."""
    return pseudo_dir(output_dir) / f"{vi_stem}.extract.json"


def resolve_report_file(output_dir: Path, filename: str) -> Path:
    """Prefer reports/<file>; fall back to legacy run-root layout."""
    new_path = report_path(output_dir, filename)
    legacy = output_dir / filename
    if new_path.exists() or not legacy.exists():
        return new_path
    return legacy


def ensure_reports_dir(output_dir: Path) -> Path:
    path = reports_dir(output_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path
