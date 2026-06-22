"""Post-process generated Python body for readability (deprecated — use quality.pipeline)."""

from __future__ import annotations

from ..quality.pipeline import needs_math_import, run_pipeline

__all__ = ["needs_math_import", "polish_body_lines"]


def polish_body_lines(lines: list[str]) -> list[str]:
    """Backward-compatible wrapper around Code Quality Pipeline."""
    return run_pipeline(lines).lines
