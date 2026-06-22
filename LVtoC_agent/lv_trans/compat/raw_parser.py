"""Parse raw vi_advisor output from any LabVIEW / AI Agent version."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class AdvisorSource(str, Enum):
    LABVIEW_2020 = "labview_2020"
    LABVIEW_2023 = "labview_2023"
    AI_AGENT = "ai_agent"
    UNKNOWN = "unknown"


@dataclass
class RawAdvisorOutput:
    vi_path: str
    pseudo: str
    subvi_info: str
    vi_name: str = ""
    source: AdvisorSource = AdvisorSource.UNKNOWN
    diagram_image: str | None = None
    terminal_image: str | None = None
    metadata: dict = field(default_factory=dict)


def parse_raw_output(
    vi_path: Path,
    pseudo: str,
    subvi_info: str,
    *,
    source: AdvisorSource = AdvisorSource.UNKNOWN,
    diagram_image: str | None = None,
    terminal_image: str | None = None,
    metadata: dict | None = None,
) -> RawAdvisorOutput:
    return RawAdvisorOutput(
        vi_path=str(vi_path.resolve()),
        vi_name=vi_path.stem,
        pseudo=pseudo or "",
        subvi_info=subvi_info or "",
        source=source,
        diagram_image=diagram_image,
        terminal_image=terminal_image,
        metadata=metadata or {},
    )
