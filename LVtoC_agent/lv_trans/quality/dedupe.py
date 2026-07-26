"""Remove duplicate assignments with identical RHS."""

from __future__ import annotations

import re

from .stmt import Stmt, replace_word

# Semantic / API names: collapsing them into another temp would break call sites.
_PROTECTED = frozenset({"matrix_in", "inverse_matrix", "dfig_converted_para", "para_out"})
# Only fold when RHS cannot change via later reassignment of a name it mentions.
_STABLE_RHS_RE = re.compile(
    r"^(None|True|False|-?\d+(?:\.\d+)?|'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")$"
)


def dedupe_identical_rhs(stmts: list[Stmt]) -> list[Stmt]:
    """When two temporaries share the same *stable* RHS, drop the duplicate.

    Identifier RHS (e.g. ``circuit_element``) must not be deduped: Cap/Inductor
    reassign that name between two Bundel calls, so ``ter_a = circuit_element``
    and ``ter_b = circuit_element`` are different values.

    Rewrites apply only to statements *after* the dropped definition.
    """
    canonical: dict[str, str] = {}
    drop: set[int] = set()
    # old_name → (canonical_name, drop_index)
    rewrite: dict[str, tuple[str, int]] = {}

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
        if not _STABLE_RHS_RE.match(expr):
            continue
        if expr in canonical:
            rewrite[var] = (canonical[expr], i)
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
            expr = stmt.expr
            for old, (new, drop_idx) in rewrite.items():
                if i > drop_idx:
                    expr = replace_word(expr, old, new)
            out.append(
                Stmt(
                    stmt.indent,
                    list(stmt.targets),
                    expr,
                    stmt.is_return,
                    stmt.is_viarray,
                    stmt.is_comment,
                    stmt.is_raise,
                    stmt.is_code,
                )
            )
            continue
        targets = list(stmt.targets)
        expr = stmt.expr
        for old, (new, drop_idx) in rewrite.items():
            if i <= drop_idx:
                continue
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
                stmt.is_code,
            )
        )
    return out
