"""Recognize vi_advisor's graph-cycle response without guessing wire order."""

from __future__ import annotations

import re
from dataclasses import dataclass


_ERROR_PREFIX_RE = re.compile(r"^\s*error\s*:\s*", re.IGNORECASE)
_GRAPH_CYCLE_PHRASE_RE = re.compile(
    r"the\s+wires\s+of\s+these\s+nodes\s+form\s+a\s+cycle\b",
    re.IGNORECASE,
)
_QUOTED_NODE_RE = re.compile(r'"([^"\r\n]+)"')


@dataclass(frozen=True)
class AdvisorGraphCycle:
    """Structured evidence returned by vi_advisor for an unorderable diagram."""

    nodes: tuple[str, ...]
    detail: str
    raw: str

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": "AdvisorGraphCycle",
            "nodes": list(self.nodes),
            "detail": self.detail,
        }


def parse_advisor_graph_cycle(text: str) -> AdvisorGraphCycle | None:
    """Parse only the exact vi_advisor cycle family.

    The response contains node labels but no wire endpoints. Those labels are
    retained as evidence; they are not treated as an executable SCC ordering.
    Other ``error:`` responses remain fatal extraction errors.
    """

    raw = (text or "").strip()
    prefix = _ERROR_PREFIX_RE.match(raw)
    if prefix is None:
        return None
    detail = raw[prefix.end() :].strip()
    phrase = _GRAPH_CYCLE_PHRASE_RE.search(detail)
    if phrase is None:
        return None

    labels = _QUOTED_NODE_RE.findall(detail[: phrase.start()])
    nodes = [label.strip() for label in labels if label.strip()]
    return AdvisorGraphCycle(nodes=tuple(nodes), detail=detail, raw=raw)
