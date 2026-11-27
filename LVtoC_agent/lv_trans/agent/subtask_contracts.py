"""Neutral SubVI job values and the shared critical-fact normalizer."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List

MAX_CRITICAL_FACTS = 16

FACT_FIELD_CHARS = 480

_INTERNAL_ID_RE = re.compile(r"\b(?:ter|reg|loopTunnel|ctl)_[A-Za-z0-9_]+\b")

_FACT_EVIDENCE = {"dataflow", "declaration"}

_FACT_PRIORITY = {
    "loop": 0,
    "branch": 1,
    "state": 2,
    "channel": 3,
    "value": 4,
    "input": 5,
    "side_effect": 6,
    "output": 7,
    "declaration": 8,
}

def _sanitize_fact_text(value: object) -> str:
    """Remove extractor IDs while retaining the surrounding semantic fact."""

    text = _INTERNAL_ID_RE.sub("", str(value or ""))
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text.strip(" \t,，;；:：()（）")[:FACT_FIELD_CHARS]

def _normalize_critical_facts(
    raw_facts: object,
) -> tuple[List[Dict[str, str]], bool]:
    """Validate, sanitize, prioritize, and bound a critical-fact ledger."""

    if not isinstance(raw_facts, list):
        return [], False
    normalized: List[tuple[int, int, Dict[str, str]]] = []
    valid = True
    required = {"kind", "statement", "source", "effect", "evidence"}
    for index, item in enumerate(raw_facts):
        if not isinstance(item, dict) or set(item) != required:
            valid = False
            continue
        if not all(isinstance(item.get(key), str) for key in required):
            valid = False
            continue
        evidence = str(item["evidence"]).strip().lower()
        statement = _sanitize_fact_text(item["statement"])
        if evidence not in _FACT_EVIDENCE or not statement:
            valid = False
            continue
        kind = _sanitize_fact_text(item["kind"]).lower() or "value"
        fact = {
            "kind": kind,
            "statement": statement,
            "source": _sanitize_fact_text(item["source"]),
            "effect": _sanitize_fact_text(item["effect"]),
            "evidence": evidence,
        }
        priority = _FACT_PRIORITY.get(kind, 7)
        if evidence == "declaration":
            priority = max(priority, _FACT_PRIORITY["declaration"])
        normalized.append((priority, index, fact))
    normalized.sort(key=lambda row: (row[0], row[1]))
    return [row[2] for row in normalized[:MAX_CRITICAL_FACTS]], valid

@dataclass
class ChildAnalysisSummary:
    """Direct child state passed to a parent VI synthesis."""

    vi_path: str
    vi_name: str = ""
    status: str = "unavailable"
    compact_summary: str = ""
    critical_facts: List[Dict[str, str]] = field(default_factory=list)
    fact_capture_complete: bool = False

    def __post_init__(self) -> None:
        if not self.vi_name:
            self.vi_name = Path(self.vi_path).stem

@dataclass
class SubVIAnalysisJob:
    """One VI to analyze in an isolated model conversation."""

    vi_path: str
    pseudo_code: str
    subvi_info: str = ""
    vi_name: str = ""
    depth: int = 1
    child_paths: List[str] = field(default_factory=list)
    outline: List[str] = field(default_factory=list)
    child_summaries: List[ChildAnalysisSummary] = field(default_factory=list)
    parse_degraded: bool = False

    def __post_init__(self) -> None:
        if not self.vi_name:
            self.vi_name = Path(self.vi_path).stem
        normalized: List[ChildAnalysisSummary] = []
        for item in self.child_summaries:
            if isinstance(item, ChildAnalysisSummary):
                normalized.append(item)
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                normalized.append(
                    ChildAnalysisSummary(
                        vi_path=str(item[0]),
                        compact_summary=str(item[1]),
                        status="succeeded",
                    )
                )
            elif isinstance(item, dict):
                normalized.append(
                    ChildAnalysisSummary(
                        vi_path=str(item.get("vi_path") or ""),
                        vi_name=str(item.get("vi_name") or ""),
                        status=str(item.get("status") or "unavailable"),
                        compact_summary=str(item.get("compact_summary") or ""),
                        critical_facts=_normalize_critical_facts(
                            item.get("critical_facts") or []
                        )[0],
                        fact_capture_complete=bool(
                            item.get("fact_capture_complete")
                        ),
                    )
                )
        self.child_summaries = normalized

@dataclass
class SubVIAnalysisOutcome:
    """Result of one isolated VI analysis."""

    job: SubVIAnalysisJob
    status: str
    summary: str = ""
    compact_summary: str = ""
    grounded_draft: str = ""
    critical_facts: List[Dict[str, str]] = field(default_factory=list)
    fact_capture_complete: bool = False
    polish_status: str = "not_run"
    degradation_reasons: List[str] = field(default_factory=list)
    coverage_complete: bool = False
    total_chars: int = 0
    covered_chars: int = 0
    pages: int = 0
    page_notes: List[str] = field(default_factory=list)
    error: str = ""
    cached: bool = False
    artifact_path: str = ""
    elapsed_seconds: float = 0.0
    evidence_kind: str = "解析原文"
