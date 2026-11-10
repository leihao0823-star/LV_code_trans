"""输出目录布局（指南 §5.5 / §6.2）。

vi_modules/ 与 sdk/ 为交付物；.lv_trans/ 为中间缓存；reports/ 为人类可读报告。
"""

from __future__ import annotations

from pathlib import Path

from .contracts.targets import TargetLanguage
from .types.naming import bounded_path_component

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


def logic_tree_dir(output_dir: Path) -> Path:
    """Recursive main-VI/sub-VI logic tree artifacts."""
    return cache_dir(output_dir) / "logic_tree"


def logic_tree_path(output_dir: Path, vi_stem: str) -> Path:
    """JSON artifact for one main VI's recursive logic tree."""
    return logic_tree_dir(output_dir) / f"{bounded_path_component(vi_stem)}.vi_logic_tree.json"


def logic_tree_markdown_path(output_dir: Path, vi_stem: str) -> Path:
    """Human-readable outline for one main VI's recursive logic tree."""
    return logic_tree_dir(output_dir) / f"{bounded_path_component(vi_stem)}.vi_logic_tree.md"


def subvi_analysis_dir(output_dir: Path) -> Path:
    """Per-sub-VI isolated LLM analysis artifacts (fan-out summaries)."""
    return cache_dir(output_dir) / "subvi_analysis"


def subvi_analysis_path(output_dir: Path, safe_stem: str, pseudo_hash: str) -> Path:
    """One cached analysis per (VI stem, pseudo content hash) revision."""
    return subvi_analysis_dir(output_dir) / f"{bounded_path_component(safe_stem)}.{pseudo_hash}.json"


def quality_dir(output_dir: Path) -> Path:
    return cache_dir(output_dir) / "quality"


def lowering_dir(output_dir: Path) -> Path:
    return cache_dir(output_dir) / "lowering"


def internal_artifact_key(vi_path: Path | str) -> str:
    """Readable cache key bound to the complete canonical source path."""
    from .registry.hashing import canonical_path_digest

    path = Path(vi_path)
    return f"{bounded_path_component(path.stem, max_chars=64)}.{canonical_path_digest(path)}"


def extract_record_path(output_dir: Path, vi_path: Path | str) -> Path:
    """Source-bound extraction record; callers must pass the complete VI path."""
    return pseudo_dir(output_dir) / f"{internal_artifact_key(vi_path)}.extract.json"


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


def vi_modules_dir(output_dir: Path) -> Path:
    """Per-VI Python modules (guide §5.5)."""
    return output_dir / "vi_modules"


def sdk_output_dir(output_dir: Path) -> Path:
    """Shared sdk package (enums / dataclasses / helpers)."""
    return output_dir / "sdk"


def tests_dir(output_dir: Path) -> Path:
    """Generated integration tests directory."""
    return output_dir / "tests"


def guide_ir_dir(output_dir: Path) -> Path:
    """IR JSON export — required input for M4 multi-backend."""
    return output_dir / "ir"


def sdk_cache_dir(output_dir: Path) -> Path:
    """Cross-project SDK persistence (guide §6.2)."""
    return output_dir / "sdk_cache"


def ensure_guide_output_tree(output_dir: Path) -> None:
    """Create §5.5 tree so writers never race on missing parents."""
    for fn in (
        vi_modules_dir,
        sdk_output_dir,
        tests_dir,
        guide_ir_dir,
        reports_dir,
        pseudo_dir,
    ):
        fn(output_dir).mkdir(parents=True, exist_ok=True)
    marker = tests_dir(output_dir) / "__init__.py"
    if not marker.exists():
        from .common.atomic import atomic_write_text
        atomic_write_text(marker, "")
