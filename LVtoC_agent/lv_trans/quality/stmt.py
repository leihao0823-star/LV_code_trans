"""Statement model for Code Quality Pipeline."""

from __future__ import annotations

import re
from dataclasses import dataclass

_ASSIGN_RE = re.compile(
    r"^(\s*)([A-Za-z_][\w]*(?:\s*,\s*[A-Za-z_][\w]*)*)\s*=\s*(.+)$",
)
_RETURN_RE = re.compile(r"^(\s*)return\s+(.+)$")
_TER_RE = re.compile(r"^ter_[0-9A-Fa-f]+$", re.I)
_USE_RE_CACHE: dict[str, re.Pattern[str]] = {}
_STABLE_LITERAL_RE = re.compile(r"^(None|True|False|-?\d+(?:\.\d+)?)$")


@dataclass
class Stmt:
    """One logical line in the quality pipeline (assign / return / stub)."""

    indent: str           # leading whitespace preserved for re-emit
    targets: list[str]    # LHS names; empty for return/comment/raise
    expr: str             # RHS or full non-assign text
    is_return: bool = False   # `return expr` — don't treat as assign
    is_viarray: bool = False  # still needs array lowering; emit as comment
    is_comment: bool = False  # e.g. # UNLOWERED — pass through
    is_raise: bool = False    # NotImplementedError stub — pass through
    is_code: bool = False     # control-flow header / call / break — pass through


def is_ter_name(name: str) -> bool:
    return bool(_TER_RE.match(name))


def parse_lines(lines: list[str]) -> list[Stmt]:
    stmts: list[Stmt] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("# UNLOWERED:"):
            indent = line[: len(line) - len(line.lstrip())]
            stmts.append(Stmt(indent, [], stripped, is_comment=True))
            continue
        if stripped.startswith("raise NotImplementedError"):
            indent = line[: len(line) - len(line.lstrip())]
            stmts.append(Stmt(indent, [], stripped, is_raise=True))
            continue
        if stripped.startswith("#"):
            indent = line[: len(line) - len(line.lstrip())]
            stmts.append(Stmt(indent, [], stripped, is_comment=True))
            continue
        m_ret = _RETURN_RE.match(line)
        if m_ret:
            stmts.append(Stmt(m_ret.group(1), [], m_ret.group(2).strip(), is_return=True))
            continue
        m = _ASSIGN_RE.match(line)
        if not m:
            # Structured Python (for/if/while/else), standalone calls and
            # break/continue are executable statements too.  Dropping them here
            # used to flatten freshly lowered control flow back into a list of
            # assignments during the quality pass.
            indent = line[: len(line) - len(line.lstrip())]
            stmts.append(Stmt(indent, [], stripped, is_code=True))
            continue
        targets = [t.strip() for t in m.group(2).split(",")]
        expr = m.group(3).strip()
        is_viarray = "viarray." in expr
        stmts.append(Stmt(m.group(1), targets, expr, is_viarray=is_viarray))
    return stmts


def emit_lines(stmts: list[Stmt], *, extra_prefix: list[str] | None = None) -> list[str]:
    out: list[str] = list(extra_prefix or [])
    for s in stmts:
        if s.is_comment or s.is_raise or s.is_code:
            out.append(f"{s.indent}{s.expr}")
            continue
        if s.is_return:
            out.append(f"{s.indent}return {s.expr}")
        elif s.is_viarray:
            tgts = ", ".join(s.targets)
            out.append(f"{s.indent}# {tgts} = {s.expr}")
        elif len(s.targets) == 1:
            out.append(f"{s.indent}{s.targets[0]} = {s.expr}")
        elif s.targets:
            out.append(f"{s.indent}{', '.join(s.targets)} = {s.expr}")
        else:
            out.append(f"{s.indent}{s.expr}")
    return out


def apply_rename(stmt: Stmt, rename: dict[str, str]) -> Stmt:
    if not rename or stmt.is_comment or stmt.is_raise:
        return stmt
    targets = [rename.get(t, t) for t in stmt.targets]
    expr = stmt.expr
    for old in sorted(rename, key=len, reverse=True):
        expr = replace_word(expr, old, rename[old])
    return Stmt(
        stmt.indent,
        targets,
        expr,
        stmt.is_return,
        stmt.is_viarray,
        stmt.is_comment,
        stmt.is_raise,
        stmt.is_code,
    )


def replace_word(expr: str, old: str, new: str) -> str:
    """Replace whole-word ``old`` with ``new``.

    When ``new`` is a stable literal (``None`` / bool / number), also collapse
    ``old[i]`` / ``old[i][j]`` to ``new`` so inlining never yields ``None[6]``.
    """
    if _STABLE_LITERAL_RE.match((new or "").strip()):
        expr = re.sub(rf"\b{re.escape(old)}(?:\[[^\]]*\])+", new, expr)
    return use_pattern(old).sub(new, expr)


def use_pattern(var: str) -> re.Pattern[str]:
    if var not in _USE_RE_CACHE:
        _USE_RE_CACHE[var] = re.compile(rf"\b{re.escape(var)}\b")
    return _USE_RE_CACHE[var]


def count_uses(var: str, stmts: list[Stmt], skip_idx: int | None = None) -> int:
    count = 0
    for i, stmt in enumerate(stmts):
        if stmt.is_comment:
            continue
        if i == skip_idx:
            blob = stmt.expr
        else:
            if len(stmt.targets) == 1 and stmt.targets[0] == var:
                continue
            blob = stmt.expr
        count += len(use_pattern(var).findall(blob))
    return count


def find_output_list_stmt(stmts: list[Stmt]) -> int | None:
    for i in range(len(stmts) - 1, -1, -1):
        s = stmts[i]
        if s.is_return or s.is_viarray:
            continue
        if len(s.targets) != 1:
            continue
        expr = s.expr.lstrip()
        if not expr.startswith("["):
            continue
        if expr.startswith("[["):
            continue
        if s.targets[0] in ("inverse_matrix", "matrix_in"):
            continue
        return i
    return None


def split_list_items(inner: str) -> list[str]:
    items: list[str] = []
    depth = 0
    buf: list[str] = []
    for ch in inner:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            items.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        items.append("".join(buf).strip())
    return items


def unique_name(name: str, used: set[str]) -> str:
    if name not in used:
        used.add(name)
        return name
    i = 2
    while f"{name}_{i}" in used:
        i += 1
    name = f"{name}_{i}"
    used.add(name)
    return name
