"""Call Graph pipeline — dependency edges from get_subvi_info (no interface/types)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .discovery import ViIndex
from ..registry.hashing import sha256_text


@dataclass
class CallGraph:
    callee_paths: list[str] = field(default_factory=list)
    raw: str = ""

    @property
    def graph_hash(self) -> str:
        return sha256_text("\n".join(sorted(self.callee_paths)) or self.raw)


def parse_call_graph(subvi_info: str) -> CallGraph:
    """Extract only callee .vi references from get_subvi_info output."""
    text = subvi_info or ""
    return CallGraph(callee_paths=_extract_vi_paths(text), raw=text)


def resolve_callees(graph: CallGraph, index: ViIndex, self_path: Path | None = None) -> list[Path]:
    self_key = str(self_path.resolve()).lower() if self_path else None
    resolved: dict[str, Path] = {}

    for raw in graph.callee_paths:
        p = _resolve_one(raw, index)
        if p is None:
            continue
        key = str(p).lower()
        if key != self_key:
            resolved[key] = p
    return list(resolved.values())


def _resolve_one(raw: str, index: ViIndex) -> Path | None:
    raw = raw.strip().strip("'\"")
    candidate = Path(raw)
    if candidate.suffix.lower() == ".vi":
        if candidate.is_file():
            return candidate.resolve()
        hit = index.resolve_path_string(raw)
        if hit:
            return hit
    return index.resolve_by_name(Path(raw).stem)


def _extract_vi_paths(text: str) -> list[str]:
    paths: list[str] = []
    patterns = [
        r"['\"]([^'\"]+\.vi)['\"]",
        r"(?:SubVI|子VI|调用|Call|Reference)\s*[:：]\s*([^\s'\"]+\.vi)",
        r"([A-Za-z]:[^\s'\"]+\.vi)",
    ]
    seen: set[str] = set()
    for pat in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            p = m.group(1).replace("\\", "/")
            if p.lower() not in seen:
                seen.add(p.lower())
                paths.append(p)
    return paths
