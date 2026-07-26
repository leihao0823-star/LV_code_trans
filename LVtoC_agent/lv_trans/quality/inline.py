"""Inline single-use temporaries into output list."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .inline_singletons import _rhs_reassigned_between
from .stmt import (
    Stmt,
    count_uses,
    find_output_list_stmt,
    replace_word,
    split_list_items,
)


@dataclass
class InlineStats:
    inlined_vars: int = 0


def inline_into_output(stmts: list[Stmt]) -> tuple[list[Stmt], InlineStats]:
    out_idx = find_output_list_stmt(stmts)
    if out_idx is None:
        return stmts, InlineStats()

    out_stmt = stmts[out_idx]
    list_expr = out_stmt.expr
    if not list_expr.startswith("["):
        return stmts, InlineStats()

    def_idx: dict[str, int] = {}
    bindings: dict[str, str] = {}
    for i, stmt in enumerate(stmts[:out_idx]):
        if stmt.is_viarray or len(stmt.targets) != 1:
            continue
        bindings[stmt.targets[0]] = stmt.expr
        def_idx[stmt.targets[0]] = i

    to_drop: set[str] = set()
    for var, rhs in bindings.items():
        if not _uses_only_in_output_list(var, stmts, out_idx):
            continue
        if count_uses(var, stmts, skip_idx=out_idx) < 1:
            continue
        # Same guard as inline_singletons: don't capture a name that is
        # reassigned between the temp's definition and the output list.
        if _rhs_reassigned_between(rhs, stmts, def_idx[var], out_idx):
            continue
        list_expr = _replace_output_list_binding(list_expr, var, rhs)
        to_drop.add(var)

    new_stmts: list[Stmt] = []
    for i, stmt in enumerate(stmts):
        if i == out_idx:
            new_stmts.append(Stmt(stmt.indent, stmt.targets, list_expr, stmt.is_return, stmt.is_viarray))
        elif len(stmt.targets) == 1 and stmt.targets[0] in to_drop:
            continue
        else:
            new_stmts.append(stmt)

    return new_stmts, InlineStats(inlined_vars=len(to_drop))


def _replace_output_list_binding(list_expr: str, var: str, rhs: str) -> str:
    """Inline one binding while preserving Build Array concatenate semantics."""

    stripped = list_expr.strip()
    if not (stripped.startswith("[") and stripped.endswith("]")):
        return replace_word(list_expr, var, rhs)
    items = split_list_items(stripped[1:-1])
    replaced: list[str] = []
    for item in items:
        value = item.strip()
        if value == var:
            replacement = rhs
            if _is_array_value(rhs):
                replacement = "*" + rhs
            replaced.append(replacement)
        elif value == "*" + var:
            replaced.append("*" + rhs)
        else:
            replaced.append(replace_word(item, var, rhs))
    return "[{}]".format(", ".join(replaced))


def _is_array_value(expr: str) -> bool:
    value = expr.strip()
    return bool(
        re.search(r"\[[^\[\]]*:[^\[\]]*\]", value)
        or (value.startswith("[") and value.endswith("]"))
        or (
            value.startswith("(")
            and value.endswith(")")
            and "," in value
        )
    )


def _uses_only_in_output_list(var: str, stmts: list[Stmt], out_idx: int) -> bool:
    """True when var is only referenced inside the output list (multi-use allowed)."""
    from .stmt import use_pattern

    pat = use_pattern(var)
    for i, stmt in enumerate(stmts):
        if i == out_idx:
            continue
        if len(stmt.targets) == 1 and stmt.targets[0] == var:
            continue
        blob = " ".join(stmt.targets) + " " + stmt.expr
        if pat.search(blob):
            return False
    return True
