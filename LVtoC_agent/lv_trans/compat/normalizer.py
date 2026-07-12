"""Normalize raw vi_advisor output to internal framework format."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .raw_parser import AdvisorSource, RawAdvisorOutput


@dataclass
class InternalFormat:
    """Version-agnostic internal representation after compat layer."""

    vi_path: str
    vi_name: str
    pseudo: str              # cleaned block-diagram pseudo-Python
    subvi_info: str          # raw connector / terminal text from advisor
    connector_pane: list[dict] = field(default_factory=list)  # parsed terminals
    source: str = "unknown"  # AdvisorSource value — for debug / version forks
    diagram_image: str | None = None
    terminal_image: str | None = None
    compat_version: int = 1  # bump when normalizer semantics change


def normalize_advisor_output(raw: RawAdvisorOutput) -> InternalFormat:
    pseudo = _normalize_pseudo(raw.pseudo)
    subvi_info = _normalize_subvi_info(raw.subvi_info)
    connector = _extract_connector_pane(subvi_info)
    return InternalFormat(
        vi_path=raw.vi_path,
        vi_name=raw.vi_name,
        pseudo=pseudo,
        subvi_info=subvi_info,
        connector_pane=connector,
        source=raw.source.value,
        diagram_image=raw.diagram_image,
        terminal_image=raw.terminal_image,
    )


def _normalize_pseudo(text: str) -> str:
    text = text.replace("\r\n", "\n")
    text = re.sub(r"^\s*#.*$", "", text, flags=re.MULTILINE)
    return text.strip()


def _normalize_subvi_info(text: str) -> str:
    text = text.replace("\r\n", "\n")
    text = re.sub(r"InputOutput", "Input/Output", text, flags=re.IGNORECASE)
    return text.strip()


def _extract_connector_pane(subvi_info: str) -> list[dict]:
    pane: list[dict] = []
    for line in subvi_info.splitlines():
        m = re.match(
            r"^(Input|Output|Input/Output|In|Out|IO)\s*[:：]?\s*"
            r"([A-Za-z0-9_\s]+?)(?:\s*[\(\[]\s*([A-Za-z0-9_\s]+)\s*[\)\]])?",
            line.strip(),
            re.IGNORECASE,
        )
        if m:
            pane.append({
                "direction": m.group(1).lower(),
                "name": m.group(2).strip(),
                "type": (m.group(3) or "Unknown").strip(),
            })
    return pane
