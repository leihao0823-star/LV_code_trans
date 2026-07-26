"""Advisor graph cycles proceed as evidence-preserving degraded conversions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lv_trans.ast.models import OpKind
from lv_trans.compat.advisor_cycle import parse_advisor_graph_cycle
from lv_trans.ir.nodes import IrNodeKind
from lv_trans.parser import PseudocodeParser
from lv_trans.pipeline.single_vi import SingleVIPipeline
from lv_trans.sdk import SDKLibrary


REAL_CYCLE = (
    'error:\n"Release Queue","SubVI","MergeError","FlatSequence",'
    '"Obtain Queue",the wires of these nodes form a cycle, making these '
    "parts of the diagram interdependent, so each must wait for an input "
    "from the other and none can execute."
)


def test_cycle_parser_keeps_advisor_node_order_and_multiplicity():
    info = parse_advisor_graph_cycle(REAL_CYCLE)
    assert info is not None
    assert info.nodes == (
        "Release Queue",
        "SubVI",
        "MergeError",
        "FlatSequence",
        "Obtain Queue",
    )
    assert info.to_dict()["kind"] == "AdvisorGraphCycle"
    assert parse_advisor_graph_cycle("error: vi_advisor has no license") is None
    assert parse_advisor_graph_cycle("x = 'form a cycle'") is None

    repeated = parse_advisor_graph_cycle(
        'error: "Invoke","Property","Property","Invoke",'
        "the wires of these nodes form a cycle."
    )
    assert repeated is not None
    assert repeated.nodes == ("Invoke", "Property", "Property", "Invoke")


def test_cycle_becomes_one_typed_ast_operation(tmp_path: Path):
    ast = PseudocodeParser().parse(tmp_path / "Timed Loop Mode.vi", REAL_CYCLE)
    assert len(ast.operations) == 1
    op = ast.operations[0]
    assert op.op_kind == OpKind.ADVISOR_GRAPH_CYCLE
    assert op.attrs["nodes"][0] == "Release Queue"


def test_cycle_pipeline_completes_with_honest_python_and_c_stub(tmp_path: Path):
    vi = tmp_path / "Timed Loop Mode.vi"
    vi.write_bytes(b"")
    out = tmp_path / "out"

    result = SingleVIPipeline(
        output_dir=out,
        sdk=SDKLibrary(),
        use_ai=False,
    ).run(
        vi,
        use_fixture=False,
        pseudo=REAL_CYCLE,
        subvi_info="Inputs:\n  mode (I32)\nOutputs:\n  status (I32)\n",
        emit_c=True,
    )

    assert not result.errors
    assert "1.11 result_validate" in result.steps
    assert result.validation["syntax_ok"] is True
    assert result.validation["lowering_status"] == "DEGRADED"
    assert result.validation["advisor_graph_cycle"]["nodes"][-1] == "Obtain Queue"
    assert any("AdvisorGraphCycle" in warning for warning in result.warnings)

    source = Path(result.source_file).read_text(encoding="utf-8")
    assert 'raise NotImplementedError("UNLOWERED: AdvisorGraphCycle")' in source

    ir = json.loads(Path(result.validation["ir_file"]).read_text(encoding="utf-8"))
    assert len(ir["body"]) == 1
    assert ir["body"][0]["kind"] == IrNodeKind.UNSUPPORTED_INTRINSIC.value
    assert ir["body"][0]["attrs"]["nodes"][2] == "MergeError"

    c_source = next((out / "c").glob("*.c")).read_text(encoding="utf-8")
    assert "UNLOWERED: AdvisorGraphCycle" in c_source
    assert "Release Queue" in c_source

    namespace: dict[str, object] = {}
    exec(compile(source, result.source_file, "exec"), namespace)
    fn = namespace["Timed_Loop_Mode"]
    with pytest.raises(NotImplementedError, match="AdvisorGraphCycle"):
        fn(0)
