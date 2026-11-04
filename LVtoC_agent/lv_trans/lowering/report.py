"""Lowering / Unlowered report — Phase 0 Typed Stub contract."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from ..common.output import write_output_text


@dataclass
class UnsupportedEntry:
    """One construct that Phase 0 could not lower to typed IR."""

    kind: str              # classifier tag (ViArray, SubVICall, …)
    source_line: str = ""  # truncated original for triage
    line_hint: int = 0
    subvi_path: str = ""   # filled when vibridge.subvi(...) is detected
    detail: str = ""


@dataclass
class LoweringReport:
    """Per-VI lowering status; DEGRADED when any unsupported entry exists."""

    vi_name: str = ""
    vi_path: str = ""
    status: str = "SUCCESS"  # SUCCESS | DEGRADED
    unsupported: list[UnsupportedEntry] = field(default_factory=list)

    @property
    def has_unlowered(self) -> bool:
        return bool(self.unsupported)

    def add(self, entry: UnsupportedEntry) -> None:
        """Append and flip status so ci/release modes can fail the run."""
        self.unsupported.append(entry)
        self.status = "DEGRADED"

    def merge_quality_report(self, report: dict[str, Any]) -> dict[str, Any]:
        out = dict(report)
        out["lowering_status"] = self.status
        out["unsupported"] = [asdict(u) for u in self.unsupported]
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "vi": self.vi_path or self.vi_name,
            "vi_name": self.vi_name,
            "status": self.status,
            "unsupported": [asdict(u) for u in self.unsupported],
        }


_KIND_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("NamedUnbundle", re.compile(r"vicluster\.NamedUnbundle\b", re.I)),
    ("NamedBundle", re.compile(r"vicluster\.NamedBundle\b", re.I)),
    ("MatrixInverse", re.compile(r"Matrix\s+Inverse|vibridge\.subvi\([^)]*Matrix", re.I)),
    ("SubVICall", re.compile(r"vibridge\.subvi\b", re.I)),
    ("IndexArray", re.compile(r"viarray\.index_array\b", re.I)),
    ("StackArray", re.compile(r"viarray\.stack_array\b", re.I)),
    ("BuildArray", re.compile(r"viarray\.build_array\b", re.I)),
    ("ViArray", re.compile(r"viarray\.", re.I)),
    ("ViCluster", re.compile(r"vicluster\.", re.I)),
    ("ViPath", re.compile(r"vipath\.", re.I)),
    ("ViMath", re.compile(r"vimath\.", re.I)),
    ("PanelScaffold", re.compile(r"\.panel\.add", re.I)),
    ("DiagramAPI", re.compile(r"\bmain_diagram\.|\bdiagram_\d+\.|\.RingConstant\b", re.I)),
    (
        "DiagramControlFlow",
        re.compile(
            r"\baddCaseStructure\b|\baddForLoop\b|"
            r"\bCaseStructure_\w+|\bForLoop_\w+|\bTunnel_\w+|"
            r"\.addInput\b|\.addOutput\b|\.Selector\b",
            re.I,
        ),
    ),
]


def classify_unlowered(source_line: str, *, line_hint: int = 0) -> UnsupportedEntry:
    s = (source_line or "").strip()
    kind = "ViscriptLine"
    subvi_path = ""
    for name, pat in _KIND_PATTERNS:
        if pat.search(s):
            kind = name
            break
    m = re.search(r"vibridge\.subvi\(\s*r?[\"']([^\"']+)[\"']", s, re.I)
    if m:
        subvi_path = m.group(1)
    return UnsupportedEntry(
        kind=kind,
        source_line=s[:500],
        line_hint=line_hint,
        subvi_path=subvi_path,
    )


def save_lowering_report(report: LoweringReport, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_output_text(path, json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")


# Definition-time record methods for optional pure typed-emission values.
from ..common.native_snapshot import capture_native_namespace as _capture_emission_namespace


_EMISSION_KIND_PATTERNS = tuple(_KIND_PATTERNS)
_EMISSION_NATIVE = _capture_emission_namespace(globals())
