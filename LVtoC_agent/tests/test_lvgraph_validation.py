"""LVGraph schema and referential-integrity validation tests."""

from __future__ import annotations

import copy
import json
import pkgutil
from pathlib import Path

import pytest

from lv_trans.extraction import (
    LVGraphValidationError,
    parse_lvgraph_json,
    validate_lvgraph_document,
)

FIXTURE = Path(__file__).parent / "fixtures" / "lvgraph" / "valid_numeric_wire.json"


def _document() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _error_codes(document: object) -> set[str]:
    return {issue.code for issue in validate_lvgraph_document(document).errors}


def test_valid_numeric_wire_fixture_passes():
    document = _document()
    result = validate_lvgraph_document(document)
    assert result.valid, result.to_dict()
    assert parse_lvgraph_json(json.dumps(document))["schema_version"] == "0.1.0"


def test_json_schema_is_available_as_package_data():
    raw = pkgutil.get_data(
        "lv_trans.extraction", "schemas/vi_graph_v0_1.schema.json"
    )
    assert raw is not None
    schema = json.loads(raw.decode("utf-8"))
    assert schema["$id"] == "com.lvgraph.vi-graph/0.1.0"
    assert schema["properties"]["wires"]["items"]["$ref"] == "#/$defs/wire"


def test_duplicate_ids_are_rejected():
    document = _document()
    document["types"][0]["id"] = document["controls"][0]["id"]
    assert "LVGRAPH_DUPLICATE_ID" in _error_codes(document)


def test_dangling_wire_endpoint_is_rejected():
    document = _document()
    document["wires"][0]["source_terminal_id"] = "terminal:missing"
    assert "LVGRAPH_DANGLING_REFERENCE" in _error_codes(document)


def test_existing_wrong_reference_kind_is_rejected():
    document = _document()
    document["wires"][0]["source_terminal_id"] = "control:x"
    assert "LVGRAPH_WRONG_REFERENCE_KIND" in _error_codes(document)


def test_wire_terminal_reciprocity_is_required():
    document = _document()
    document["terminals"][0]["wire_ids"] = []
    assert "LVGRAPH_WIRE_TERMINAL_MISMATCH" in _error_codes(document)


def test_terminal_owner_must_match_owner_terminal_list():
    document = _document()
    document["terminals"][1]["owner_id"] = "node:one"
    assert "LVGRAPH_TERMINAL_OWNER_MISMATCH" in _error_codes(document)


def test_owner_cycles_are_rejected():
    document = _document()
    document["controls"][0]["owner_id"] = "control:sum"
    document["controls"][1]["owner_id"] = "control:x"
    assert "LVGRAPH_OWNER_CYCLE" in _error_codes(document)


def test_duplicate_connector_indices_are_rejected():
    document = _document()
    document["connector_pane"][1]["connector_index"] = 0
    assert "LVGRAPH_DUPLICATE_CONNECTOR_INDEX" in _error_codes(document)


def test_unknown_schema_major_is_rejected_strictly():
    document = _document()
    document["schema_version"] = "1.0.0"
    with pytest.raises(LVGraphValidationError) as raised:
        parse_lvgraph_json(json.dumps(document), strict=True)
    assert {
        issue.code for issue in raised.value.result.errors
    } >= {"LVGRAPH_UNSUPPORTED_SCHEMA_MAJOR"}


def test_failed_result_without_error_is_structured_warning():
    document = _document()
    document["ok"] = False
    result = validate_lvgraph_document(document)
    assert result.valid
    assert [warning.code for warning in result.warnings] == [
        "LVGRAPH_FAILED_WITHOUT_ERROR"
    ]


def test_non_object_root_keeps_diagnostics_in_non_strict_mode():
    value = parse_lvgraph_json("[]", strict=False)
    assert value["_raw"] == []
    assert value["_validation"]["errors"][0]["code"] == "LVGRAPH_ROOT_NOT_OBJECT"


def test_validation_does_not_mutate_document():
    document = _document()
    before = copy.deepcopy(document)
    validate_lvgraph_document(document)
    assert document == before
