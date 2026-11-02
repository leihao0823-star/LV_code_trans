"""VIRobotics mock 辅助的离线回归（纯函数，无 COM / 网络 / 注册表）。"""

from __future__ import annotations

import json

import pytest

from mock import mock_computer_id, mock_vi2python
from mock.virobotics_license_state import (
    LicenseRecord,
    LicenseState,
    LicenseStateStore,
)

pytestmark = pytest.mark.unit


def test_license_state_round_trip_stays_in_isolated_store(tmp_path):
    store = LicenseStateStore(tmp_path / "state.json")
    record = LicenseRecord(
        product="vi_advisor", state=LicenseState.EVALUATION, days_left=30
    )
    store.set(record)

    loaded = store.get("vi_advisor")
    assert loaded.state is LicenseState.EVALUATION
    assert loaded.status_text() == "30 days left."

    payload = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert payload["products"]["vi_advisor"]["state"] == "evaluation"

    described = store.describe("vi_advisor")
    assert described["affects_installed_product"] is False
    assert str(tmp_path) in described["store"]


def test_license_state_permanent_and_clear(tmp_path):
    store = LicenseStateStore(tmp_path / "state.json")
    store.set(
        LicenseRecord(product="genai", state=LicenseState.PERMANENT_LOCAL)
    )
    assert store.get("genai").status_text() == "Permanently local version"
    assert store.clear("genai") is True
    assert store.get("genai").state is LicenseState.NONE
    assert store.clear("genai") is False


def test_license_state_rejects_unknown_value():
    with pytest.raises(ValueError):
        LicenseState.parse("licensed-ish")


def test_computer_id_filters_placeholders_and_normalizes_separators():
    serial, rows = mock_computer_id.assemble_from_outputs(
        mock_computer_id.DEMO_OUTPUTS
    )

    rejected = {row.source for row in rows if not row.accepted}
    assert {"baseboard_serial", "bios_serial", "sqm_machine_id"} <= rejected
    assert "Default string" not in serial
    assert "FFFFFFFF" not in serial
    assert "DEMO_DISK_0001" in serial
    assert "00000_00000_00000_DEMO1" in serial
    # 顺序与 SOURCE_ORDER 一致
    assert serial.index("DEMO_DISK_0001") < serial.index("00000_00000_00000_DEMO1")


def test_computer_id_missing_sources_are_explicit():
    serial, rows = mock_computer_id.assemble_from_outputs({})
    assert serial == ""
    assert {row.reason for row in rows} == {"not_collected"}


def test_vi2python_renderer_emits_observed_scaffold_and_structures():
    text, report = mock_vi2python.render_pseudo_code(
        mock_vi2python.demo_diagram(), vi_path="Demo.vi"
    )

    assert text.splitlines()[0] == "# -*- coding: utf-8 -*-"
    assert "from viscriptpy import *" in text
    assert 'VI=vi.VI("Demo.vi")' in text
    assert "main_diagram=VI.diagram" in text
    assert text.rstrip().endswith("VI.save()")
    assert (
        "CaseStructure_1=main_diagram.addCaseStructure("
        "selector=flag,FrameNames=[False,True])" in text
    )
    assert "diagram_CaseStructure_1_0=main_diagram.diagrams[0]" in text
    assert "ForLoop_1=main_diagram.addForLoop(N=10)" in text
    assert "# UNSUPPORTED SubVI" in text
    assert "# UNSUPPORTED BuildArray" in text


def test_vi2python_renderer_reports_unsupported_instead_of_dropping():
    text, report = mock_vi2python.render_pseudo_code(mock_vi2python.demo_diagram())

    assert "# UNSUPPORTED GrowableFunction" in text
    assert "GrowableFunction" in report.unsupported
    assert report.ok is False
    assert "GrowableFunction" in mock_vi2python.KNOWN_CLASSES


def test_vi2python_loads_json_diagram(tmp_path):
    source = tmp_path / "diagram.json"
    source.write_text(
        json.dumps(
            {
                "nodes": [
                    {
                        "kind": "WhileLoop",
                        "name": "WhileLoop_1",
                        "params": {"condition": "True"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    diagram = mock_vi2python.load_diagram(source)
    text, report = mock_vi2python.render_pseudo_code(diagram)
    assert "WhileLoop_1=main_diagram.addWhileLoop(condition=True)" in text
    assert report.ok is True


def test_generated_pseudo_code_is_ingestible_by_project_parser():
    from lv_trans.parser.pseudocode_parser import PseudocodeParser

    text, _report = mock_vi2python.render_pseudo_code(mock_vi2python.demo_diagram())
    ast = PseudocodeParser().parse("Mock.vi", text)
    kinds = [operation.op_kind.name for operation in ast.operations]
    assert "CASE" in kinds
    assert "FOR_LOOP" in kinds
    assert "SCAFFOLD" in kinds
