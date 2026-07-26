"""Normalize expressions in statement list."""

from __future__ import annotations

import re

from .stmt import Stmt


def normalize_stmts(stmts: list[Stmt]) -> list[Stmt]:
    """Cosmetic cleanup so later dedupe/inline see stable expression text."""
    return [_normalize_stmt(s) for s in stmts]


def _normalize_stmt(stmt: Stmt) -> Stmt:
    if stmt.is_return or stmt.is_comment or stmt.is_raise or not stmt.expr:
        return stmt
    expr = stmt.expr
    # Advisor marks unwired terminals; drop so RHS is a clean expression.
    expr = re.sub(
        r"(?i)\s*#\s*(输入未连线|未连线|unwired|not\s+wired)\s*$",
        "",
        expr,
    )
    # Generic trailing advisor comment after None / literal (keep code comments elsewhere).
    if re.match(r"^(None|True|False|-?\d+(\.\d+)?)\s*#", expr):
        expr = re.sub(r"\s*#.*$", "", expr)
    # Advisor emits LV half-open slices as [i:j+1]; Python wants [i:j].
    expr = re.sub(r"\[(\d+):(\d+)\+1\]", r"[\1:\2]", expr)
    # Collapse float noise (1.0000 / 0.0000) so identical RHS dedupe can match.
    expr = re.sub(r"(\d+)\.0{3,}\b", r"\1.0", expr)
    expr = re.sub(r"\b0\.0{3,}\b", "0.0", expr)
    # Advisor pads *1.500000; normalize for readability and constant matching.
    expr = re.sub(r"\*1\.5(?:0+)\b", "* 1.5", expr)
    expr = re.sub(r"\*1\.500000\b", "* 1.5", expr)
    # Prefer stdlib math over vimath.* once lowering has finished.
    expr = re.sub(r"\bvimath\.(sqrt|sin|cos|tan|log|exp|pow)\b", r"math.\1", expr)
    return Stmt(
        stmt.indent, stmt.targets, expr, stmt.is_return, stmt.is_viarray,
        stmt.is_comment, stmt.is_raise, stmt.is_code,
    )
