"""Capability report: LabVIEW feature coverage statistics."""

from __future__ import annotations

import json
import re
from pathlib import Path

from ..graph.discovery import ViIndex

from ..common.output import write_output_text


_FEATURE_PATTERNS = {
    "cluster": r"cluster|bundle|unbundle",
    "variant": r"variant",
    "shift_register": r"shift\s*register",
    "feedback": r"feedback|delay",
    "array": r"array|auto\s*index|build\s*array",
    "state_machine": r"state\s*machine|case\s*structure",
    "dynamic_call": r"open\s*vi\s*reference|call\s*by\s*reference|invoke\s*node",
    "tcp": r"\btcp\b|tcp\s*listen|tcp\s*read",
    "daq": r"\bdaq\b|nidaq|analog\s*input",
}


def scan_capabilities(pseudo_by_path: dict[str, str], subvi_by_path: dict[str, str]) -> dict:
    counts = {k: 0 for k in _FEATURE_PATTERNS}
    total = len(pseudo_by_path)
    for key in pseudo_by_path:
        blob = (pseudo_by_path.get(key, "") + subvi_by_path.get(key, "")).lower()
        for feat, pat in _FEATURE_PATTERNS.items():
            if re.search(pat, blob, re.IGNORECASE):
                counts[feat] += 1

    partial = {k for k, v in counts.items() if v > 0 and k in ("cluster", "array", "shift_register", "feedback", "state_machine")}
    needs_llm = {k for k, v in counts.items() if v > 0 and k in ("dynamic_call", "tcp", "daq", "variant")}

    return {
        "total_vis": total,
        "feature_counts": counts,
        "supported": ["function_vi", "subvi_call", "basic_assign", "typed_ir", "hash_registry"],
        "partial_support": sorted(partial),
        "needs_manual_or_llm": sorted(needs_llm),
        "coverage_estimate": round(
            100.0 * (total - sum(counts[k] for k in needs_llm)) / total if total else 0, 1
        ),
    }


def write_capability_report(
    index: ViIndex,
    pseudo_by_path: dict[str, str],
    subvi_by_path: dict[str, str],
    path: Path,
) -> None:
    report = scan_capabilities(pseudo_by_path, subvi_by_path)
    report["vi_count"] = len(index.by_path)
    write_output_text(path, json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
