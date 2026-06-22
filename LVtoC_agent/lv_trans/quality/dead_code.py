"""Remove unused temporary assignments from statement list."""

from __future__ import annotations

from .stmt import Stmt, count_uses, is_ter_name, use_pattern


def drop_unused_assignments(stmts: list[Stmt]) -> list[Stmt]:
    """Drop ter_* / wire_* assignments that are never referenced."""
    if not stmts:
        return stmts

    return_names: set[str] = set()
    for s in stmts:
        if s.is_return:
            for part in s.expr.split(","):
                return_names.add(part.strip())

    to_drop: set[str] = set()
    for i, stmt in enumerate(stmts):
        if stmt.is_return or stmt.is_viarray or len(stmt.targets) != 1:
            continue
        var = stmt.targets[0]
        if var in return_names or var == "_":
            continue
        if not (is_ter_name(var) or var.startswith("wire_")):
            continue
        if count_uses(var, stmts) == 0:
            to_drop.add(var)
            continue
        # Used only in its own RHS (self-reference in index_array pseudo)
        if _only_self_use(var, stmt, stmts):
            to_drop.add(var)

    if not to_drop:
        return stmts

    return [s for s in stmts if not (len(s.targets) == 1 and s.targets[0] in to_drop)]


def _only_self_use(var: str, def_stmt: Stmt, stmts: list[Stmt]) -> bool:
    pat = use_pattern(var)
    uses = 0
    for stmt in stmts:
        if stmt is def_stmt:
            continue
        blob = " ".join(stmt.targets) + " " + stmt.expr
        uses += len(pat.findall(blob))
    return uses == 0 and pat.search(def_stmt.expr) is not None
