"""Mathematical constant recognition and replacement."""

from __future__ import annotations

from .stmt import Stmt

# Truncated 2π from LabVIEW DBL display; replace with TWO_PI = 2 * math.pi.
TWO_PI_LITERAL = "6.28319"


def apply_constants(stmts: list[Stmt]) -> tuple[list[Stmt], bool]:
    """Replace magic TWO_PI literal; prepend TWO_PI = 2 * math.pi when needed."""
    needs_math = any(TWO_PI_LITERAL in s.expr for s in stmts)
    if not needs_math:
        return stmts, False

    for s in stmts:
        s.expr = s.expr.replace(TWO_PI_LITERAL, "TWO_PI")

    indent = stmts[0].indent if stmts else "    "
    prefix = [
        f"{indent}TWO_PI = 2 * math.pi",
        "",
    ]
    return stmts, True


def needs_math_import(lines: list[str]) -> bool:
    text = "\n".join(lines)
    return (
        TWO_PI_LITERAL in text
        or "TWO_PI" in text
        or "math." in text
    )
