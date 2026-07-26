"""Inline variables that are referenced exactly once."""

from __future__ import annotations

import re

from .stmt import Stmt, is_ter_name, replace_word, use_pattern

# Keep matrix I/O as named temps — inlining nests huge brackets and breaks APIs.
_PROTECTED_VARS = frozenset({"matrix_in", "inverse_matrix"})
_SIMPLE_RHS_RE = re.compile(
    r"^(None|True|False|-?\d+(?:\.\d+)?|[A-Za-z_]\w*)$"
)
# Multi-use fold is safe only for immutable literals (Cap tree_edge=None ×3).
_STABLE_LITERAL_RE = re.compile(r"^(None|True|False|-?\d+(?:\.\d+)?)$")
_SLICE_EXPR_RE = re.compile(r"\[[^\[\]]*:[^\[\]]*\]")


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
        rhs = stmt.expr.strip()
        # ter_*/wire_* always candidates; other names only when RHS is trivial
        # (Bundel wire aliases: type=5, tree_edge=None, Value=tmp_…).
        if not (is_ter_name(var) or var.startswith("wire_") or _SIMPLE_RHS_RE.match(rhs)):
            continue
        # Cap: ``type = 5`` … call … ``type = 21`` … call — each live range
        # has one use; global count_uses would see 2 and skip both.
        # ``tree_edge = None`` used in both Bundel calls → multi-use literal fold.
        uses = _count_uses_in_live_range(var, stmts, i)
        is_stable_lit = bool(_STABLE_LITERAL_RE.match(rhs))
        if uses < 1:
            continue
        if uses != 1 and not is_stable_lit:
            continue
        if _should_not_inline_expr(rhs):
            continue

        if uses == 1:
            use_idx = _find_use_index_in_live_range(var, stmts, def_idx=i)
            if use_idx is None:
                continue
            # Cap/Inductor: ``t = circuit_element`` then Bundel reassigns circuit_element
            # before ``arr = [..., t, ...]`` — inlining would capture the new value.
            if _rhs_reassigned_between(rhs, stmts, i, use_idx):
                continue
            use_stmt = stmts[use_idx]
            if "inverse_matrix" in use_stmt.expr or var == "matrix_in":
                continue
            if use_stmt.targets == ["matrix_in"]:
                continue
            replacements.setdefault(use_idx, {})[var] = rhs
            drop.add(i)
            changed = True
            continue

        # Multi-use stable literal: substitute every use in the live range.
        end = _live_range_end(var, stmts, i)
        any_use = False
        for j in range(i + 1, end):
            stmt_j = stmts[j]
            if var in stmt_j.targets:
                continue
            blob = " ".join(stmt_j.targets) + " " + stmt_j.expr
            if not _count_ident_outside_strings(var, blob):
                continue
            if _rhs_reassigned_between(rhs, stmts, i, j):
                any_use = False
                break
            replacements.setdefault(j, {})[var] = rhs
            any_use = True
        if any_use:
            drop.add(i)
            changed = True

    if not changed:
        return stmts, False

    # Fold chains: Current_Edge_Index = tmp_007b (dropped) while call still has
    # Current_Edge_Index → tmp_007b — chase dropped RHS names to their values.
    dropped_def_rhs = {
        stmts[i].targets[0]: stmts[i].expr.strip()
        for i in drop
        if len(stmts[i].targets) == 1
    }

    def _chase(rhs: str) -> str:
        seen: set[str] = set()
        cur = rhs
        while (
            cur not in seen
            and _SIMPLE_RHS_RE.match(cur)
            and cur in dropped_def_rhs
        ):
            seen.add(cur)
            cur = dropped_def_rhs[cur]
        return cur

    new_stmts: list[Stmt] = []
    dropped_vars = {stmts[i].targets[0] for i in drop}
    for i, stmt in enumerate(stmts):
        if i in drop:
            continue
        expr = stmt.expr
        for var, rhs in replacements.get(i, {}).items():
            if var in _PROTECTED_VARS:
                continue
            resolved = _chase(rhs)
            repl = resolved if _SIMPLE_RHS_RE.match(resolved) else f"({resolved})"
            expr = replace_word(expr, var, repl)
        new_stmts.append(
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

    for var in dropped_vars:
        # Reassigned names (type=5 … type=21): a later definition may remain.
        if any(var in s.targets for s in new_stmts):
            continue
        for stmt in new_stmts:
            if _count_ident_outside_strings(var, stmt.expr):
                return stmts, False

    return new_stmts, True


def _should_not_inline_expr(expr: str) -> bool:
    """Skip array/matrix temporaries — inlining creates unreadable nested brackets."""
    if expr.startswith("[") or _SLICE_EXPR_RE.search(expr) or "matrix_in" in expr:
        return True
    if expr.startswith("{") or "inverse_matrix" in expr:
        return True
    return False


_IDENT_IN_EXPR_RE = re.compile(r"\b([A-Za-z_]\w*)\b")


def _rhs_reassigned_between(rhs: str, stmts: list[Stmt], def_idx: int, use_idx: int) -> bool:
    """True if any name mentioned in ``rhs`` is assigned between def and use."""
    if use_idx <= def_idx:
        return True
    names = {m.group(1) for m in _IDENT_IN_EXPR_RE.finditer(rhs)}
    names.discard("None")
    names.discard("True")
    names.discard("False")
    if not names:
        return False
    lo, hi = (def_idx + 1, use_idx) if def_idx < use_idx else (use_idx + 1, def_idx)
    for j in range(lo, hi):
        for t in stmts[j].targets:
            if t in names:
                return True
    return False


def _live_range_end(var: str, stmts: list[Stmt], def_idx: int) -> int:
    """Index of the next assignment to ``var`` after def, or len(stmts)."""
    for j in range(def_idx + 1, len(stmts)):
        if var in stmts[j].targets:
            return j
    return len(stmts)


def _count_uses_in_live_range(var: str, stmts: list[Stmt], def_idx: int) -> int:
    """Count uses of ``var`` after this definition until it is reassigned."""
    end = _live_range_end(var, stmts, def_idx)
    count = 0
    for j in range(def_idx + 1, end):
        stmt = stmts[j]
        if len(stmt.targets) == 1 and stmt.targets[0] == var:
            continue
        count += _count_ident_outside_strings(var, stmt.expr)
        for t in stmt.targets:
            if t != var:
                count += _count_ident_outside_strings(var, t)
    return count


def _find_use_index_in_live_range(var: str, stmts: list[Stmt], *, def_idx: int) -> int | None:
    end = _live_range_end(var, stmts, def_idx)
    for j in range(def_idx + 1, end):
        stmt = stmts[j]
        if len(stmt.targets) == 1 and stmt.targets[0] == var:
            continue
        blob = " ".join(stmt.targets) + " " + stmt.expr
        if _count_ident_outside_strings(var, blob):
            return j
    return None


def _count_ident_outside_strings(var: str, text: str) -> int:
    """Like ``use_pattern`` findall, but ignore matches inside quotes.

    Cap L/C info uses dict key ``\"original type\"`` which must not block
    inlining the RingConstant temp ``type = 21``.
    """
    if not text:
        return 0
    pat = use_pattern(var)
    count = 0
    in_str: str | None = None
    i = 0
    s = text
    while i < len(s):
        ch = s[i]
        if in_str:
            if ch == "\\" and i + 1 < len(s):
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_str = ch
            i += 1
            continue
        m = pat.match(s, i)
        if m:
            count += 1
            i = m.end()
            continue
        i += 1
    return count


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
