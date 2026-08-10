"""Project Advisor text and LVGraph JSON into a common comparison model."""

from __future__ import annotations

import os
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..compat.advisor_cycle import parse_advisor_graph_cycle
from ..graph.call_graph import parse_call_graph
from ..graph.interface_parser import parse_interface
from ..parser import PseudocodeParser
from .models import ExtractionArtifact


@dataclass
class ExtractionComparisonReport:
    vi_path: str
    common_fact_matches: list[dict[str, Any]] = field(default_factory=list)
    advisor_only_facts: list[dict[str, Any]] = field(default_factory=list)
    lvgraph_only_facts: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    advisor_loss_recovered: list[dict[str, Any]] = field(default_factory=list)
    manual_review_required: bool = False
    summary: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        value = {
            "vi_path": self.vi_path,
            "common_fact_matches": self.common_fact_matches,
            "advisor_only_facts": self.advisor_only_facts,
            "lvgraph_only_facts": self.lvgraph_only_facts,
            "conflicts": self.conflicts,
            "advisor_loss_recovered": self.advisor_loss_recovered,
            "manual_review_required": self.manual_review_required,
            "summary": {
                "matches": len(self.common_fact_matches),
                "advisor_only": len(self.advisor_only_facts),
                "lvgraph_only": len(self.lvgraph_only_facts),
                "conflicts": len(self.conflicts),
                "recovered_losses": len(self.advisor_loss_recovered),
            },
        }
        return _json_safe(value)


def _json_safe(value: Any) -> Any:
    if isinstance(value, Counter):
        return [
            {"key": _json_safe(key), "count": count}
            for key, count in sorted(value.items(), key=lambda item: repr(item[0]))
        ]
    if isinstance(value, tuple):
        return [_json_safe(item) for item in value]
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return value


def _norm_path(value: object) -> str:
    raw = str(value or "").strip().strip("'\"")
    if not raw:
        return ""
    return os.path.normcase(os.path.normpath(raw))


def _norm_kind(value: object) -> str:
    text = re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")
    aliases = {
        "subvi_call": "subvi",
        "sub_vi": "subvi",
        "constant": "constant",
        "arithmetic": "arithmetic",
        "comparison": "comparison",
        "for_loop": "for",
        "while_loop": "while",
        "case_structure": "case",
    }
    return aliases.get(text, text)


def _advisor_facts(artifact: ExtractionArtifact) -> dict[str, Any]:
    vi_path = Path(artifact.vi_path)
    ast = PseudocodeParser().parse(vi_path, artifact.pseudo_code or "")
    interface = parse_interface(artifact.subvi_info)
    call_graph = parse_call_graph(artifact.subvi_info)
    terminals = [
        (
            terminal.direction.value,
            terminal.name.casefold(),
            terminal.lv_type.kind.value.casefold(),
        )
        for terminal in interface.terminals
    ]
    controls = Counter(
        (
            control.label.casefold(),
            bool(control.is_indicator),
            control.control_type.casefold(),
        )
        for control in ast.all_controls()
    )
    normalized_kinds = [_norm_kind(op.op_kind.value) for op in ast.operations]
    recovered_edges = normalized_kinds.count("connect_to")
    ignored_kinds = {"assign", "connect_to", "scaffold", "raw"}
    operations = Counter(kind for kind in normalized_kinds if kind not in ignored_kinds)
    return {
        "vi_name": vi_path.stem.casefold(),
        "connector_pane": terminals,
        "connector_order": [value.casefold() for value in ast.connector_pane_order],
        "controls": controls,
        "subvis": Counter(_norm_path(path) for path in call_graph.callee_paths),
        "operations": operations,
        "dataflow_edges": recovered_edges,
        "graph_cycle": parse_advisor_graph_cycle(artifact.pseudo_code or "") is not None,
    }


def _lvgraph_facts(artifact: ExtractionArtifact) -> dict[str, Any]:
    graph = artifact.graph or {}
    vi = graph.get("vi") or {}
    controls_by_id = {
        str(item.get("id")): item
        for item in graph.get("controls") or []
        if isinstance(item, dict)
    }
    types_by_id = {
        str(item.get("id")): str(item.get("kind") or "unknown").casefold()
        for item in graph.get("types") or []
        if isinstance(item, dict)
    }
    connector = []
    for item in sorted(
        (entry for entry in graph.get("connector_pane") or [] if isinstance(entry, dict)),
        key=lambda entry: int(entry.get("connector_index", 0)),
    ):
        control = controls_by_id.get(str(item.get("control_id")), {})
        connector.append(
            (
                str(item.get("direction") or ""),
                str(control.get("label") or item.get("label") or "").casefold(),
                types_by_id.get(str(item.get("type_id")), "unknown"),
            )
        )
    controls = Counter(
        (
            str(control.get("label") or "").casefold(),
            bool(control.get("is_indicator")),
            str(control.get("control_type") or control.get("kind") or "unknown").casefold(),
        )
        for control in controls_by_id.values()
    )
    subvis = Counter(
        _norm_path(item.get("resolved_path") or item.get("referenced_path"))
        for item in graph.get("subvis") or []
        if isinstance(item, dict)
    )
    operations = Counter(
        _norm_kind(item.get("kind") or item.get("class"))
        for item in graph.get("nodes") or []
        if isinstance(item, dict)
    )
    wires = [item for item in graph.get("wires") or [] if isinstance(item, dict)]
    duplicate_labels = {
        label: [str(item.get("id")) for item in controls_by_id.values() if str(item.get("label") or "").casefold() == label]
        for label, count in Counter(
            str(item.get("label") or "").casefold() for item in controls_by_id.values()
        ).items()
        if label and count > 1
    }
    return {
        "vi_name": str(vi.get("name") or Path(artifact.vi_path).stem).casefold(),
        "connector_pane": connector,
        "controls": controls,
        "subvis": subvis,
        "operations": operations,
        "dataflow_edges": len(wires),
        "complete_wires": sum(bool(item.get("endpoint_complete")) for item in wires),
        "duplicate_labels": duplicate_labels,
    }


def _compare_value(
    report: ExtractionComparisonReport,
    name: str,
    advisor: object,
    lvgraph: object,
) -> None:
    entry = {"fact": name, "advisor": advisor, "lvgraph": lvgraph}
    if advisor == lvgraph:
        report.common_fact_matches.append(entry)
    elif advisor in (None, "", [], {}, Counter()):
        report.lvgraph_only_facts.append(entry)
    elif lvgraph in (None, "", [], {}, Counter()):
        report.advisor_only_facts.append(entry)
    else:
        report.conflicts.append(entry)


def _compare_operations(
    report: ExtractionComparisonReport,
    advisor: Counter,
    lvgraph: Counter,
) -> None:
    shared = Counter(
        {
            kind: min(advisor[kind], lvgraph[kind])
            for kind in advisor.keys() & lvgraph.keys()
        }
    )
    if shared or (not advisor and not lvgraph):
        report.common_fact_matches.append(
            {"fact": "operations", "advisor": shared, "lvgraph": shared}
        )
    for kind in sorted(advisor.keys() | lvgraph.keys()):
        advisor_count = advisor[kind]
        lvgraph_count = lvgraph[kind]
        if advisor_count == lvgraph_count:
            continue
        entry = {
            "fact": "operation_count",
            "kind": kind,
            "advisor": advisor_count,
            "lvgraph": lvgraph_count,
        }
        if advisor_count and lvgraph_count:
            report.conflicts.append(entry)
        elif advisor_count:
            report.advisor_only_facts.append(entry)
        else:
            report.lvgraph_only_facts.append(entry)


def compare_advisor_and_lvgraph(
    advisor: ExtractionArtifact,
    lvgraph: ExtractionArtifact,
) -> ExtractionComparisonReport:
    """Compare common facts; never treat Advisor pseudo as absolute truth."""

    if advisor.provider == "lvgraph" and lvgraph.provider == "advisor":
        advisor, lvgraph = lvgraph, advisor
    report = ExtractionComparisonReport(vi_path=advisor.vi_path or lvgraph.vi_path)
    if not advisor.ok:
        report.advisor_only_facts.append(
            {"fact": "advisor_frontend_failure", "errors": advisor.errors}
        )
    if not lvgraph.ok:
        report.lvgraph_only_facts.append(
            {"fact": "lvgraph_frontend_failure", "errors": lvgraph.errors}
        )
    if not advisor.pseudo_code or lvgraph.graph is None:
        report.manual_review_required = bool(report.conflicts or not advisor.ok or not lvgraph.ok)
        return report

    advisor_facts = _advisor_facts(advisor)
    lvgraph_facts = _lvgraph_facts(lvgraph)
    for fact in (
        "vi_name",
        "connector_pane",
        "controls",
        "subvis",
    ):
        _compare_value(report, fact, advisor_facts.get(fact), lvgraph_facts.get(fact))
    _compare_operations(
        report,
        advisor_facts["operations"],
        lvgraph_facts["operations"],
    )

    advisor_edges = advisor_facts["dataflow_edges"]
    lvgraph_edges = lvgraph_facts["dataflow_edges"]
    if advisor_edges == lvgraph_edges:
        report.common_fact_matches.append(
            {"fact": "dataflow_edges", "advisor": advisor_edges, "lvgraph": lvgraph_edges}
        )
    else:
        report.lvgraph_only_facts.append(
            {
                "fact": "dataflow_wire_evidence",
                "advisor_recoverable_edges": advisor_edges,
                "lvgraph_wires": lvgraph_edges,
                "note": "Advisor connectTo coverage is not a complete wire count",
            }
        )

    if advisor_facts["graph_cycle"] and lvgraph_facts["complete_wires"]:
        report.advisor_loss_recovered.append(
            {
                "kind": "cycle_wire_endpoints",
                "advisor": "node labels only",
                "lvgraph_complete_wires": lvgraph_facts["complete_wires"],
            }
        )
    for label, ids in lvgraph_facts["duplicate_labels"].items():
        if len(set(ids)) == len(ids):
            report.advisor_loss_recovered.append(
                {
                    "kind": "duplicate_label_identity",
                    "label": label,
                    "lvgraph_ids": ids,
                }
            )
    report.manual_review_required = bool(report.conflicts)
    return report
