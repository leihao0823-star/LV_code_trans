"""Propagate VI input parameters through ter_* wire aliases."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..graph.interface_parser import ViInterface
from ..ir.types import TerminalDirection
from .stmt import Stmt, apply_rename, is_ter_name

_PARAM_INDEX_RE = re.compile(r"^([a-z_][\w]*)(\[\d+\])+$")


@dataclass
class InputWireStats:
    aliases: dict[str, str]
    substituted: int = 0


def interface_param_names(interface: ViInterface | None) -> set[str]:
    if not interface:
        return set()
    names: set[str] = set()
    for term in interface.terminals:
        if term.direction in (TerminalDirection.INPUT, TerminalDirection.INPUT_OUTPUT):
            names.add(_param_name(term.name))
    return names


def propagate_input_wires(
    stmts: list[Stmt],
    *,
    interface: ViInterface | None = None,
    param_names: set[str] | None = None,
) -> tuple[list[Stmt], InputWireStats]:
    """
    Replace ter_* wires that only alias function inputs, e.g.
    ter_0565 = inverse_matrix_[0]  →  use inverse_matrix_[0] at all sites.
    """
    params = param_names or interface_param_names(interface)
    if not params:
        return stmts, InputWireStats(aliases={})

    aliases: dict[str, str] = {}
    for stmt in stmts:
        if stmt.is_return or stmt.is_viarray or len(stmt.targets) != 1:
            continue
        wire = stmt.targets[0]
        if not is_ter_name(wire):
            continue
        expr = stmt.expr.strip()
        if _is_input_derived_expr(expr, params):
            aliases[wire] = expr

    if not aliases:
        return stmts, InputWireStats(aliases={})

    new_stmts: list[Stmt] = []
    for stmt in stmts:
        if (
            not stmt.is_return
            and len(stmt.targets) == 1
            and stmt.targets[0] in aliases
            and stmt.expr.strip() == aliases[stmt.targets[0]]
        ):
            continue
        new_stmts.append(apply_rename(stmt, aliases))

    return new_stmts, InputWireStats(aliases=aliases, substituted=len(aliases))


def _is_input_derived_expr(expr: str, param_names: set[str]) -> bool:
    expr = expr.strip()
    for name in sorted(param_names, key=len, reverse=True):
        if expr == name:
            return True
        m = _PARAM_INDEX_RE.match(expr)
        if m and m.group(1) == name:
            return True
    return False


def _param_name(name: str) -> str:
    return name.lstrip("_").replace(" ", "_").lower()
