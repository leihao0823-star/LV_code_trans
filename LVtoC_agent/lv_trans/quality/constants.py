"""Constant compatibility helpers. Numeric source literals are authoritative."""
from __future__ import annotations

from .stmt import Stmt

TWO_PI_LITERAL = "6.28319"


def apply_constants(stmts: list[Stmt]) -> tuple[list[Stmt], bool]:
    """Do not replace rounded/calibration values with different mathematical values.

    Constant hoisting requires expression IR and explicit source provenance; legacy
    text replacement is intentionally disabled, including inside string literals.
    """
    return stmts, False


def needs_math_import(lines: list[str]) -> bool:
    return "math." in "\n".join(lines)
