"""Normalize expressions in statement list."""

from __future__ import annotations

import re

from .stmt import Stmt


def normalize_stmts(stmts: list[Stmt]) -> list[Stmt]:
    return [_normalize_stmt(s) for s in stmts]


def _normalize_stmt(stmt: Stmt) -> Stmt:
    if stmt.is_return or stmt.is_comment or stmt.is_raise or not stmt.expr:
        return stmt
    expr = stmt.expr
    expr = re.sub(r"\[(\d+):(\d+)\+1\]", r"[\1:\2]", expr)
    expr = re.sub(r"(\d+)\.0{3,}\b", r"\1.0", expr)
    expr = re.sub(r"\b0\.0{3,}\b", "0.0", expr)
    expr = re.sub(r"\*1\.5(?:0+)\b", "* 1.5", expr)
    expr = re.sub(r"\*1\.500000\b", "* 1.5", expr)
    expr = re.sub(r"\bvimath\.(sqrt|sin|cos|tan|log|exp|pow)\b", r"math.\1", expr)
    return Stmt(
        stmt.indent, stmt.targets, expr, stmt.is_return, stmt.is_viarray, stmt.is_comment, stmt.is_raise,
    )
