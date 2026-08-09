"""Advisor/LVGraph normalized-fact comparison tests."""

from __future__ import annotations

import json
from pathlib import Path

from lv_trans.extraction import ExtractionArtifact, compare_advisor_and_lvgraph

FIXTURE = Path(__file__).parent / "fixtures" / "lvgraph" / "valid_numeric_wire.json"
PSEUDO = """from viscriptpy import *
VI=vi.VI("Add Two.vi")
panel=VI.panel
ctl_x=panel.addNumericControl(data=0.0,dtype="F64",is_indicator=False,label="x")
ctl_sum=panel.addNumericControl(data=0.0,dtype="F64",is_indicator=True,label="sum")
ter_one=1.0
ter_add=ctl_x.t+ter_one
ctl_sum.t=ter_add
VI.connectorPane.connectControls([ctl_x,ctl_sum])
"""
SUBVI_INFO = """Inputs:
  x (Double)
Outputs:
  sum (Double)
"""


def test_common_fact_report_is_json_serializable(tmp_path: Path):
    vi = tmp_path / "Add Two.vi"
    advisor = ExtractionArtifact.advisor(
        vi,
        pseudo_code=PSEUDO,
        subvi_info=SUBVI_INFO,
    )
    graph = json.loads(FIXTURE.read_text(encoding="utf-8"))
    lvgraph = ExtractionArtifact.lvgraph(vi, graph=graph)
    report = compare_advisor_and_lvgraph(advisor, lvgraph).to_dict()
    encoded = json.dumps(report, ensure_ascii=False)
    assert encoded
    facts = {item["fact"] for item in report["common_fact_matches"]}
    assert {"vi_name", "connector_pane", "controls"} <= facts
    assert report["summary"]["matches"] >= 4
    assert not report["manual_review_required"]
    assert any(
        item["fact"] == "dataflow_wire_evidence"
        for item in report["lvgraph_only_facts"]
    )
    assert any(
        item["fact"] == "operation_count" and item["kind"] == "constant"
        for item in report["lvgraph_only_facts"]
    )


def test_duplicate_control_labels_are_reported_as_recovered_identity(tmp_path: Path):
    vi = tmp_path / "Add Two.vi"
    advisor = ExtractionArtifact.advisor(
        vi,
        pseudo_code=PSEUDO,
        subvi_info=SUBVI_INFO,
    )
    graph = json.loads(FIXTURE.read_text(encoding="utf-8"))
    duplicate = dict(graph["controls"][0])
    duplicate["id"] = "control:x-second"
    duplicate["terminal_ids"] = []
    graph["controls"].append(duplicate)
    lvgraph = ExtractionArtifact.lvgraph(vi, graph=graph)
    report = compare_advisor_and_lvgraph(advisor, lvgraph).to_dict()
    recovered = report["advisor_loss_recovered"]
    assert any(item["kind"] == "duplicate_label_identity" for item in recovered)
