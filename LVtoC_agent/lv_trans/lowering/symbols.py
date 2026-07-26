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
    ("DiagramControlFlow", re.compile(r"\bloopTunnel_\w+", re.I)),
    ("DiagramControlFlow", re.compile(r"\.(?:tis|ti)\b", re.I)),
    ("DiagramAPI", re.compile(r"\.RingConstant\b", re.I)),
    ("DiagramControlFlow", re.compile(r"\.addInput\b", re.I)),
    ("DiagramControlFlow", re.compile(r"\.addOutput\b", re.I)),
    ("DiagramControlFlow", re.compile(r"\.Selector\b", re.I)),
]

_ASSIGN_RE = re.compile(r"^([\w,\s]+)\s*=")
_IDENT_RE = re.compile(r"\b([A-Za-z_][\w]*)\b")

_HONEST_STUB_KINDS = frozenset({"DiagramAPI", "DiagramControlFlow", "UnavailableRef"})
_LOSSY_ADVISOR_KINDS = frozenset({"AdvisorControlIdCollision", "AdvisorGraphCycle"})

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


def substitute_unavailable(expr: str, unavailable: set[str]) -> str:
    """Replace unavailable wire names with ``None`` so lowered lines stay valid."""
    if not expr or not unavailable:
        return expr
    out = expr
    for name in sorted(unavailable, key=len, reverse=True):
        # Tunnel/case accessors: replace whole ``Name.tis[i]`` / ``Name.ti`` (avoid None.tis).
        out = re.sub(
            rf"\b{re.escape(name)}\.(?:tis|ti|to)\b(?:\[[^\]]*\])?",
            "None",
            out,
        )
        # Indexing an unavailable wire → whole ``Name[i]`` / ``Name[i][j]`` is None
        # (never emit ``None[6]``, which is a SyntaxWarning / runtime TypeError).
        out = re.sub(
            rf"\b{re.escape(name)}(?:\[[^\]]*\])+",
            "None",
            out,
        )
        out = re.sub(rf"\b{re.escape(name)}\b", "None", out)
    return out


def needs_honest_stub(
    *,
    kinds: set[str],
    vi_mode: str = "function",
    has_unlowered: bool,
) -> bool:
    """
    Whether to replace the whole body with a single NotImplementedError.

    For plain ``function`` VIs we keep partial lowering (e.g. NamedUnbundle
    succeeded while a few DiagramAPI lines remain). State-machine / AE modes
    still prefer an honest stub when any critical kind is present — mixed
    stubs there are usually misleading.
    """
    if not has_unlowered:
        return False
    if kinds & _LOSSY_ADVISOR_KINDS:
        return True
    if vi_mode in ("state_machine", "action_engine", "task", "stream"):
        return True
    # function / object: only wipe when diagram control-flow dominates
    # (Case/For) — stray DiagramAPI comments alone should not erase lowered math.
    if "DiagramControlFlow" in kinds and not (kinds - _HONEST_STUB_KINDS - {"DiagramControlFlow"}):
        # Only control-flow + honest kinds, no other unlowered → still allow
        # partial if caller has executable body; force stub only via empty-body path.
        return False
    return False
