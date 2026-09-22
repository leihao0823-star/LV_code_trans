"""Code Quality Pipeline — orchestrates post-codegen passes."""

from __future__ import annotations

import re

from dataclasses import dataclass, field
from typing import Any

from ..graph.interface_parser import ViInterface
from ..semantic.document import SemanticDocument
from .constants import apply_constants, needs_math_import
from .dead_code import drop_unused_assignments
from .dedupe import dedupe_identical_rhs
from .formatter import format_output_list
from .inline import InlineStats, inline_into_output
from .inline_singletons import inline_singletons
from .input_wires import propagate_input_wires
from .metrics import QualityReport, compute_report
from .naming import NamingStats, rename_terminals
from .normalize import normalize_stmts
from .stmt import emit_lines, parse_lines

__all__ = [
    "QualityConfig",
    "QualityResult",
    "run_pipeline",
    "needs_math_import",
]


@dataclass
class QualityConfig:
    min_semantic_confidence: float = 0.7
    format_min_list_items: int = 6


@dataclass
class QualityResult:
    lines: list[str]
    report: dict[str, Any] = field(default_factory=dict)
    needs_math: bool = False


def run_pipeline(
    body_lines: list[str],
    *,
    vi_name: str = "",
    semantic: SemanticDocument | None = None,
    interface: ViInterface | None = None,
    config: QualityConfig | None = None,
    preserve_semantics: bool = False,
) -> QualityResult:
    """Run naming → inline → format → constants; emit quality report."""
    if preserve_semantics:
        # Production naming belongs to NamePlan after lowering. Legacy flat passes
        # cannot establish effects/exception order, so keep them opt-in compatibility.
        return QualityResult(lines=list(body_lines), report={
            "legacy_passes": {"skipped": True, "reason": "no CFG/effect proof"}},
            needs_math=needs_math_import(body_lines))
    if not body_lines:
        return QualityResult(lines=body_lines, report={})

    cfg = config or QualityConfig()
    raw_lines = list(body_lines)

    stmts = parse_lines(body_lines)
    if not stmts:
        return QualityResult(lines=body_lines, report={})

    stmts = normalize_stmts(stmts)
    stmts, _input_wires = propagate_input_wires(stmts, interface=interface)
    stmts, naming = rename_terminals(
        stmts,
        semantic=semantic,
        interface=interface,
        min_confidence=cfg.min_semantic_confidence,
    )
    # Flat SSA-style bodies can be safely simplified globally.  Once a body
    # contains real control flow, those transforms need CFG/liveness knowledge:
    # e.g. ``acc = 0`` followed by ``for ...: acc = acc + x`` must not inline
    # the initial 0 into every iteration.  Keep naming/normalization, but defer
    # data-flow optimization until it is control-flow aware.
    has_control_flow = any(
        re.match(r"^\s*(?:for|while|if|elif|else)\b", line)
        for line in raw_lines
    )
    if has_control_flow:
        inline = InlineStats()
    else:
        stmts = drop_unused_assignments(stmts)
        stmts = dedupe_identical_rhs(stmts)
        stmts = inline_singletons(stmts)
        stmts, inline = inline_into_output(stmts)
    stmts = format_output_list(stmts, min_items=cfg.format_min_list_items)
    stmts, _needs_math_decl = apply_constants(stmts)

    prefix: list[str] = []
    if _needs_math_decl:
        indent = stmts[0].indent if stmts else "    "
        prefix = [f"{indent}TWO_PI = 2 * math.pi", ""]

    out_lines = emit_lines(stmts, extra_prefix=prefix)
    report = compute_report(
        vi_name=vi_name,
        raw_lines=raw_lines,
        polished_lines=out_lines,
        naming=naming,
        inline=inline,
        semantic=semantic,
    )

    return QualityResult(
        lines=out_lines,
        report=report.to_dict(),
        needs_math=_needs_math_decl or needs_math_import(out_lines),
    )
