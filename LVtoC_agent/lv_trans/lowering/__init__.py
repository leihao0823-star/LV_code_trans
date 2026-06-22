"""Lowering layer — Unlowered reporting and conversion mode (Phase 0)."""

from .mode import ConversionMode
from .report import LoweringReport, UnsupportedEntry, classify_unlowered, save_lowering_report
from .symbols import (
    diagram_kind,
    extract_assigned_names,
    is_diagram_api_line,
    names_referenced_in,
    needs_honest_stub,
    references_unavailable,
)

__all__ = [
    "ConversionMode",
    "LoweringReport",
    "UnsupportedEntry",
    "classify_unlowered",
    "save_lowering_report",
    "diagram_kind",
    "extract_assigned_names",
    "is_diagram_api_line",
    "names_referenced_in",
    "needs_honest_stub",
    "references_unavailable",
]
