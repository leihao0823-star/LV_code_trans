"""Phase 0.5 + Phase 1 SubVI rule tests."""

from __future__ import annotations

from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.ir.nodes import IrModule, IrNode, IrNodeKind
from lv_trans.lowering.rules.subvi import try_lower_subvi_call
from lv_trans.lowering.symbols import is_diagram_api_line, needs_honest_stub, references_unavailable
from lv_trans.registry import ConvertedVI


def test_diagram_api_detected():
    assert is_diagram_api_line("x = main_diagram.Constant(1).t")
    assert is_diagram_api_line("CaseStructure_595 = main_diagram.addCaseStructure(selector=x)")


def test_unavailable_ref_cascade():
    unavailable = {"Model_Tags"}
    assert references_unavailable("ter_01D1 = Model_Tags", unavailable)


def test_honest_stub_for_state_machine():
    assert needs_honest_stub(kinds={"SubVICall"}, vi_mode="state_machine", has_unlowered=True)


def test_honest_stub_for_diagram():
    assert needs_honest_stub(kinds={"DiagramAPI"}, vi_mode="function", has_unlowered=True)


def test_subvi_lower_when_callee_known():
    callee_map = {"StarSim Model Tag Names": "StarSim_Model_Tag_Names"}
    out = try_lower_subvi_call(
        'Model_Tags=vibridge.subvi(r"D:/lib/StarSim Model Tag Names.vi", name)[0]',
        callee_map,
    )
    assert out is not None
    assert "StarSim_Model_Tag_Names" in out[0]
    assert "vibridge" not in out[0]


def test_state_machine_degraded_is_honest_stub():
    module = IrModule(
        vi_path="C:/t.vi",
        vi_name="Proc",
        mode="state_machine",
        body=[
            IrNode(kind=IrNodeKind.RAW, source_line="x = main_diagram.Constant(1).t"),
            IrNode(kind=IrNodeKind.RAW, source_line="ter_01D1 = Model_Tags"),
        ],
    )
    src, _ = PythonGenerator().generate(module, [])
    assert "main_diagram" not in src
    assert "raise NotImplementedError" in src


def test_subvi_in_body_when_registered():
    module = IrModule(
        vi_path="C:/caller.vi",
        vi_name="Caller",
        mode="function",
        body=[
            IrNode(
                kind=IrNodeKind.RAW,
                source_line='tags=vibridge.subvi(r"D:/lib/StarSim Model Tag Names.vi", model_name)',
            ),
        ],
    )
    subvis = [
        ConvertedVI(
            vi_path="D:/lib/StarSim Model Tag Names.vi",
            vi_name="StarSim Model Tag Names",
            function_name="StarSim_Model_Tag_Names",
            target="python",
            source_file="StarSim_Model_Tag_Names.py",
        ),
    ]
    src, _ = PythonGenerator().generate(module, subvis)
    assert "StarSim_Model_Tag_Names" in src
    assert "vibridge" not in src
