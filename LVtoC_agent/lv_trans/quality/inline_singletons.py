"""Inline variables that are referenced exactly once."""

from __future__ import annotations

from .stmt import Stmt, count_uses, is_ter_name, replace_word, use_pattern

_PROTECTED_VARS = frozenset({"matrix_in", "inverse_matrix"})


def inline_singletons(stmts: list[Stmt], *, max_passes: int = 32) -> list[Stmt]:
    """Repeatedly inline single-use temporaries into their sole consumer."""
    for _ in range(max_passes):
        stmts, changed = _inline_pass(stmts)
        if not changed:
            break
    return stmts


def _inline_pass(stmts: list[Stmt]) -> tuple[list[Stmt], bool]:
    changed = False
    drop: set[int] = set()
    replacements: dict[int, dict[str, str]] = {}

    for i, stmt in enumerate(stmts):
        if stmt.is_return or stmt.is_viarray or stmt.is_comment or stmt.is_raise or len(stmt.targets) != 1:
            continue
        var = stmt.targets[0]
        if var == "_" or var in _PROTECTED_VARS:
            continue
        if not (is_ter_name(var) or var.startswith("wire_")):
            continue
        if count_uses(var, stmts) != 1:
            continue
        rhs = stmt.expr.strip()
        if _should_not_inline_expr(rhs):
            continue

        use_idx = _find_use_index(var, stmts, skip=i)
        if use_idx is None:
            continue
        use_stmt = stmts[use_idx]
        if "inverse_matrix" in use_stmt.expr or var == "matrix_in":
            continue
        if use_stmt.targets == ["matrix_in"]:
            continue

        replacements.setdefault(use_idx, {})[var] = rhs
        drop.add(i)
        changed = True

    if not changed:
        return stmts, False

    new_stmts: list[Stmt] = []
    dropped_vars = {stmts[i].targets[0] for i in drop}
    for i, stmt in enumerate(stmts):
        if i in drop:
            continue
        expr = stmt.expr
        for var, rhs in replacements.get(i, {}).items():
            if var in _PROTECTED_VARS:
                continue
            expr = replace_word(expr, var, f"({rhs})")
        new_stmts.append(
            Stmt(
                stmt.indent,
                list(stmt.targets),
                expr,
                stmt.is_return,
                stmt.is_viarray,
                stmt.is_comment,
                stmt.is_raise,
            )
        )

    for var in dropped_vars:
        pat = use_pattern(var)
        for stmt in new_stmts:
            if pat.search(" ".join(stmt.targets) + " " + stmt.expr):
                return stmts, False

    return new_stmts, True


def _should_not_inline_expr(expr: str) -> bool:
    """Skip array/matrix temporaries — inlining creates unreadable nested brackets."""
    if expr.startswith("[") or "matrix_in" in expr:
        return True
    if expr.startswith("{") or "inverse_matrix" in expr:
        return True
    return False


def _find_use_index(var: str, stmts: list[Stmt], *, skip: int) -> int | None:
    pat = use_pattern(var)
    for i, stmt in enumerate(stmts):
        if i == skip:
            continue
        if len(stmt.targets) == 1 and stmt.targets[0] == var:
            continue
        blob = " ".join(stmt.targets) + " " + stmt.expr
        if pat.search(blob):
            return i
    return None
