"""Quality metrics and quality_report.json."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..semantic.document import SemanticDocument
from .inline import InlineStats
from .naming import NamingStats
from .stmt import Stmt, is_ter_name, parse_lines

from ..common.output import write_output_text

_MAGIC_FLOAT_RE = re.compile(
    r"\b\d+\.\d{4,}\b",
)
_TER_IN_TEXT_RE = re.compile(r"\bter_[0-9A-Fa-f]+\b", re.I)


@dataclass
class QualityReport:
    vi_name: str = ""
    semantic_name_ratio: float | None = None
    ter_variables: int = 0
    magic_numbers: int = 0
    temporary_variables: int = 0
    inline_ratio: float = 0.0
    domain_hits: list[str] = field(default_factory=list)
    semantic_hits: int = 0
    rule_hits: int = 0
    inlined_vars: int = 0
    quality_score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_report(
    *,
    vi_name: str,
    raw_lines: list[str],
    polished_lines: list[str],
    naming: NamingStats,
    inline: InlineStats,
    semantic: SemanticDocument | None = None,
) -> QualityReport:
    raw_stmts = parse_lines(raw_lines)
    polished_text = "\n".join(polished_lines)

    ter_before = _count_ter_in_stmts(raw_stmts)
    ter_after = len(_TER_IN_TEXT_RE.findall(polished_text))
    semantic_renamed = naming.semantic_hits
    semantic_name_ratio = semantic_renamed / ter_before if ter_before else None

    magic_numbers = len(_MAGIC_FLOAT_RE.findall(polished_text))
    if "TWO_PI" in polished_text:
        magic_numbers = max(0, magic_numbers - 1)

    temp_vars = _count_single_use_temps(raw_stmts)
    inline_ratio = inline.inlined_vars / temp_vars if temp_vars else 0.0

    domain_hits: list[str] = []
    if semantic:
        domain_hits = sorted({a for a in semantic.algorithms if a})
        for b in semantic.bindings:
            if b.algorithm and b.algorithm not in domain_hits:
                domain_hits.append(b.algorithm)
        domain_hits = sorted(set(domain_hits))

    report = QualityReport(
        vi_name=vi_name,
        semantic_name_ratio=round(semantic_name_ratio, 4) if semantic_name_ratio is not None else None,
        ter_variables=ter_after,
        magic_numbers=magic_numbers,
        temporary_variables=temp_vars,
        inline_ratio=round(inline_ratio, 4),
        domain_hits=domain_hits,
        semantic_hits=naming.semantic_hits,
        rule_hits=naming.rule_hits,
        inlined_vars=inline.inlined_vars,
    )
    report.quality_score = _score(report)
    return report


def save_quality_report(report: QualityReport | dict[str, Any], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = report if isinstance(report, dict) else report.to_dict()
    write_output_text(path, json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _count_ter_in_stmts(stmts: list[Stmt]) -> int:
    count = 0
    for s in stmts:
        for t in s.targets:
            if is_ter_name(t):
                count += 1
    return count


def _count_single_use_temps(stmts: list[Stmt]) -> int:
    """Count assignments that look like single-use temporaries before inline."""
    names: list[str] = []
    for s in stmts:
        if s.is_return or s.is_viarray or len(s.targets) != 1:
            continue
        names.append(s.targets[0])
    if not names:
        return 0
    from .stmt import count_uses
    return sum(names.count(name) == 1 and count_uses(name, stmts) == 1 for name in set(names))


def _score(report: QualityReport) -> float:
    score = 100.0
    score -= min(40, report.ter_variables * 4)
    score -= min(20, report.magic_numbers * 3)
    score += min(25, (report.semantic_name_ratio or 0.0) * 25)
    score += min(15, report.inline_ratio * 15)
    if report.semantic_hits > 0:
        score += 5
    return round(max(0.0, min(100.0, score)), 1)
