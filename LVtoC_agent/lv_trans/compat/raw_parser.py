"""Parse raw vi_advisor output from any LabVIEW / AI Agent version."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class AdvisorSource(str, Enum):
    """Which advisor/LabVIEW flavor produced the raw text (compat routing)."""

    LABVIEW_2020 = "labview_2020"
    LABVIEW_2023 = "labview_2023"
    AI_AGENT = "ai_agent"
    UNKNOWN = "unknown"


@dataclass
class RawAdvisorOutput:
    """Untouched vi_advisor payload before normalize_advisor_output()."""

    vi_path: str
    pseudo: str
    subvi_info: str
    vi_name: str = ""
    source: AdvisorSource = AdvisorSource.UNKNOWN
    diagram_image: str | None = None   # optional path/base64 from --pic
    terminal_image: str | None = None
    metadata: dict = field(default_factory=dict)  # passthrough extras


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


_PURE_FACT_TYPES = (AdvisorSource, RawAdvisorOutput)


from ..common.native_snapshot import capture_native_namespace as _capture_producer_records

_PRODUCER_RECORDS_NATIVE = _capture_producer_records({
    "__name__": __name__,
    "RawAdvisorOutput": RawAdvisorOutput,
    "AdvisorSource": AdvisorSource,
})
_PRODUCER_RECORDS_NATIVE = (globals(),) + _PRODUCER_RECORDS_NATIVE[1:]
