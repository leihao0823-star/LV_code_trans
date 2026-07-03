"""M1 pipeline tests — Parser + SingleVIPipeline (落地实施指南 §4)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lv_trans.ast import OpKind
from lv_trans.parser import PseudocodeParser
from lv_trans.pipeline import SingleVIPipeline
from lv_trans.sdk import SDKLibrary

FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "output"
    / "run1"
    / ".lv_trans"
    / "pseudo"
    / "StarSim FPGA fromSnfnVtoRL.extract.json"
)


@pytest.fixture
def from_snfn_fixture() -> dict:
    assert FIXTURE.is_file(), f"missing fixture {FIXTURE}"
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_parser_from_snfn_vi(from_snfn_fixture: dict) -> None:
    vi_path = from_snfn_fixture["vi_path"]
    ast = PseudocodeParser().parse(vi_path, from_snfn_fixture["pseudo"])
    assert ast.vi_name == "StarSim FPGA fromSnfnVtoRL"
    assert len(ast.input_controls) == 3
    assert len(ast.output_controls) == 2
    arith = [o for o in ast.operations if o.op_kind == OpKind.ARITHMETIC]
    assert len(arith) >= 5
    connects = [o for o in ast.operations if o.op_kind == OpKind.CONNECT_TO]
    assert len(connects) == 2
    assert ast.connector_pane_order


def test_sdk_library_roundtrip(tmp_path: Path) -> None:
    sdk = SDKLibrary()
    sdk.enums["Mode"] = {"A": 0, "B": 1}
    sdk.save(tmp_path)
    loaded = SDKLibrary.load(tmp_path)
    assert loaded.enums["Mode"]["B"] == 1


def test_single_vi_pipeline_fixture(tmp_path: Path, from_snfn_fixture: dict) -> None:
    vi_path = Path(from_snfn_fixture["vi_path"])
    if not vi_path.is_file():
        pytest.skip("VI file not on disk")
    result = SingleVIPipeline(output_dir=tmp_path).run(vi_path, use_fixture=True)
    assert not result.errors
    assert result.ast_ops > 0
    assert Path(result.source_file).is_file()
