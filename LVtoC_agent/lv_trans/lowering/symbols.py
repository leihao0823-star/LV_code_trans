"""Symbol availability tracking for Phase 0.5 partial-stub cascade."""

from __future__ import annotations

import re

# Diagram / control-flow pseudo API — never valid Python.
_DIAGRAM_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("DiagramAPI", re.compile(r"\bmain_diagram\.", re.I)),
    ("DiagramAPI", re.compile(r"\bdiagram_\d+\.", re.I)),
    ("DiagramControlFlow", re.compile(r"\baddCaseStructure\b", re.I)),
    ("DiagramControlFlow", re.compile(r"\baddForLoop\b", re.I)),
    ("DiagramControlFlow", re.compile(r"\bCaseStructure_\w+", re.I)),
    ("DiagramControlFlow", re.compile(r"\bForLoop_\w+", re.I)),
    ("DiagramControlFlow", re.compile(r"\bTunnel_\w+", re.I)),
    ("DiagramAPI", re.compile(r"\.RingConstant\b", re.I)),
    ("DiagramControlFlow", re.compile(r"\.addInput\b", re.I)),
    ("DiagramControlFlow", re.compile(r"\.addOutput\b", re.I)),
    ("DiagramControlFlow", re.compile(r"\.Selector\b", re.I)),
]

_ASSIGN_RE = re.compile(r"^([\w,\s]+)\s*=")
_IDENT_RE = re.compile(r"\b([A-Za-z_][\w]*)\b")

_HONEST_STUB_KINDS = frozenset({"DiagramAPI", "DiagramControlFlow", "UnavailableRef"})

_BUILTIN_NAMES = frozenset(
    {
        "True",
        "False",
        "None",
        "math",
        "len",
        "int",
        "float",
        "str",
        "list",
        "dict",
        "tuple",
        "set",
        "and",
        "or",
        "not",
        "in",
        "if",
        "else",
    }
)


def diagram_kind(source_line: str) -> str | None:
    s = (source_line or "").strip()
    if not s:
        return None
    for kind, pat in _DIAGRAM_PATTERNS:
        if pat.search(s):
            return kind
    return None


def is_diagram_api_line(source_line: str) -> bool:
    return diagram_kind(source_line) is not None


def extract_assigned_names(source_line: str) -> list[str]:
    s = (source_line or "").strip()
    m = _ASSIGN_RE.match(s)
    if not m:
        return []
    return [n.strip() for n in m.group(1).split(",") if n.strip() and n.strip() != "_"]


def names_referenced_in(source_line: str) -> set[str]:
    s = (source_line or "").strip()
    if not s:
        return set()
    skip_prefixes = ("CaseStructure_", "ForLoop_", "Tunnel_", "loopTunnel_")
    out: set[str] = set()
    for name in _IDENT_RE.findall(s):
        if name in _BUILTIN_NAMES or name == "main_diagram":
            continue
        if any(name.startswith(p) for p in skip_prefixes):
            continue
        out.add(name)
    return out


def references_unavailable(source_line: str, unavailable: set[str]) -> bool:
    if not unavailable:
        return False
    refs = names_referenced_in(source_line)
    return bool(refs & unavailable)


def needs_honest_stub(
    *,
    kinds: set[str],
    vi_mode: str = "function",
    has_unlowered: bool,
) -> bool:
    """Replace mixed stub/executable body with a single NotImplementedError."""
    if not has_unlowered:
        return False
    if kinds & _HONEST_STUB_KINDS:
        return True
    if vi_mode in ("state_machine", "action_engine", "task", "stream") and has_unlowered:
        return True
    return False
