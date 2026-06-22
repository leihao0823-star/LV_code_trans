"""Remove duplicate assignments with identical RHS."""

from __future__ import annotations

from .stmt import Stmt, replace_word

_PROTECTED = frozenset({"matrix_in", "inverse_matrix", "dfig_converted_para", "para_out"})


def dedupe_identical_rhs(stmts: list[Stmt]) -> list[Stmt]:
    """When two temporaries share the same RHS, drop the duplicate and rewrite uses."""
    canonical: dict[str, str] = {}
    drop: set[int] = set()
    rewrite: dict[str, str] = {}

    for i, stmt in enumerate(stmts):
        if (
            stmt.is_return
            or stmt.is_viarray
            or stmt.is_comment
            or stmt.is_raise
            or len(stmt.targets) != 1
        ):
            continue
        var = stmt.targets[0]
        if var in _PROTECTED or var == "_":
            continue
        expr = stmt.expr.strip()
        if expr in canonical:
            rewrite[var] = canonical[expr]
            drop.add(i)
        else:
            canonical[expr] = var

    if not drop:
        return stmts

    out: list[Stmt] = []
    for i, stmt in enumerate(stmts):
        if i in drop:
            continue
        if stmt.is_return or stmt.is_comment or stmt.is_raise:
            out.append(stmt)
            continue
        targets = list(stmt.targets)
        expr = stmt.expr
        for old, new in rewrite.items():
            if old in targets:
                targets = [new if t == old else t for t in targets]
            expr = replace_word(expr, old, new)
        out.append(
            Stmt(
                stmt.indent,
                targets,
                expr,
                stmt.is_return,
                stmt.is_viarray,
                stmt.is_comment,
                stmt.is_raise,
            )
        )
    return out
