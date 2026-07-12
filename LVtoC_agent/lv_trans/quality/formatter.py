"""Format output arrays and layout."""

from __future__ import annotations

import re

from .stmt import Stmt, split_list_items


def format_output_list(stmts: list[Stmt], min_items: int = 6) -> list[Stmt]:
    """
    Expand long one-line list assignments onto multiple lines.

    Matrix / connector outputs from LV are often 6+ elements; a single line
    is unreadable in reviews and diffs. Short lists stay inline.
    """
    for i, stmt in enumerate(stmts):
        if stmt.is_return or len(stmt.targets) != 1:
            continue
        m = re.match(r"^\[(.+)\]$", stmt.expr, re.S)
        if not m:
            continue
        items = split_list_items(m.group(1))
        if len(items) < min_items:
            continue
        indent = stmt.indent + "    "
        formatted = "[\n" + ",\n".join(f"{indent}{it}" for it in items) + f"\n{stmt.indent}]"
        stmts[i] = Stmt(stmt.indent, stmt.targets, formatted)
    return stmts
