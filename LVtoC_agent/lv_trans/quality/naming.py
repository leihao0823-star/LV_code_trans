"""Naming pass — Variable Naming Engine integration."""

from __future__ import annotations

import re

from dataclasses import dataclass

from ..graph.interface_parser import ViInterface
from ..semantic.document import SemanticDocument
from ..types.variable_namer import VariableNamer
from .stmt import Stmt, apply_rename, is_ter_name, unique_name


@dataclass
class NamingStats:
    renamed: dict[str, str]
    semantic_hits: int = 0
    rule_hits: int = 0


def rename_terminals(
    stmts: list[Stmt],
    *,
    semantic: SemanticDocument | None = None,
    interface: ViInterface | None = None,
    min_confidence: float = 0.7,
) -> tuple[list[Stmt], NamingStats]:
    namer = VariableNamer(min_semantic_confidence=min_confidence)
    namer.load_semantic(semantic)
    namer.load_interface(interface)

    rename: dict[str, str] = {}
    used: set[str] = set()
    semantic_hits = 0
    rule_hits = 0

    for stmt in stmts:
        if stmt.is_return or stmt.is_viarray or not stmt.targets:
            continue

        if len(stmt.targets) == 1 and is_ter_name(stmt.targets[0]):
            if re.match(r"^[a-z_][\w]*\[\d+\]$", stmt.expr.strip()):
                continue
            new_name = namer.get_name(stmt.targets[0], expr=stmt.expr, rename_so_far=rename)
            if new_name and new_name != stmt.targets[0]:
                if _is_semantic_name(stmt.targets[0], new_name, semantic):
                    semantic_hits += 1
                else:
                    rule_hits += 1
                rename[stmt.targets[0]] = unique_name(new_name, used)
            continue

        parts = [p.strip() for p in stmt.expr.split(",")]
        if len(stmt.targets) == len(parts):
            if all(re.match(r"^[a-z_][\w]*\[\d+\]$", p) for p in parts):
                continue
            for tgt, part in zip(stmt.targets, parts):
                if not is_ter_name(tgt):
                    continue
                new_name = namer.get_name(tgt, expr=part, rename_so_far=rename)
                if new_name and new_name != tgt:
                    if _is_semantic_name(tgt, new_name, semantic):
                        semantic_hits += 1
                    else:
                        rule_hits += 1
                    rename[tgt] = unique_name(new_name, used)

    stats = NamingStats(renamed=rename, semantic_hits=semantic_hits, rule_hits=rule_hits)
    return [apply_rename(s, rename) for s in stmts], stats


def _is_semantic_name(wire_id: str, new_name: str, semantic: SemanticDocument | None) -> bool:
    if not semantic:
        return False
    for b in semantic.bindings:
        if b.id == wire_id and b.semantic_name == new_name:
            return True
    return False
