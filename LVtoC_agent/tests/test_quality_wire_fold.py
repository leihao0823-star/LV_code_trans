"""Quality: fold input wire aliases + strip unwired comments."""

from __future__ import annotations

from lv_trans.graph.interface_parser import ViInterface
from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection
from lv_trans.quality.input_wires import propagate_input_wires
from lv_trans.quality.normalize import normalize_stmts
from lv_trans.quality.pipeline import run_pipeline
from lv_trans.quality.stmt import Stmt, parse_lines


def test_normalize_strips_unwired_comment():
    stmts = [
        Stmt("    ", ["tree_edge"], "None #输入未连线"),
        Stmt("    ", ["x"], "1 # unwired"),
    ]
    out = normalize_stmts(stmts)
    assert out[0].expr == "None"
    assert out[1].expr == "1"


def test_propagate_named_input_aliases():
    iface = ViInterface(
        terminals=[
            Terminal(name="From", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.I32)),
            Terminal(name="Name", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.STRING)),
            Terminal(name="To", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.I32)),
        ]
    )
    stmts = parse_lines(
        [
            "    From = from_",
            "    To = to",
            "    component_name = name",
            "    out = fn(From, To, component_name)",
        ]
    )
    out, stats = propagate_input_wires(stmts, interface=iface)
    assert stats.substituted >= 2
    text = "\n".join(f"{s.targets}={s.expr}" for s in out)
    assert "From = from_" not in text
    assert "from_" in out[-1].expr
    assert "to" in out[-1].expr
    assert "name" in out[-1].expr


def test_pipeline_folds_bundel_wire_aliases():
    iface = ViInterface(
        terminals=[
            Terminal(name="From", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.I32)),
            Terminal(name="Name", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.STRING)),
            Terminal(name="R", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.DBL)),
            Terminal(name="To", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.I32)),
            Terminal(
                name="FPGA_Process_Info_in",
                direction=TerminalDirection.INPUT,
                lv_type=LvType(LvTypeKind.CLUSTER),
            ),
        ]
    )
    body = [
        "    tmp_00ab = fpga_process_info_in[\"EdgeIndex\"]",
        "    tmp_0080 = [r]",
        "    type = 5",
        "    From = from_",
        "    To = to",
        "    tree_edge = None #输入未连线",
        "    Value = tmp_0080",
        "    Current_Edge_Index = tmp_00ab",
        "    component_name = name",
        "    circuit_element, Next_Edge_index = StarSim_Trans_ComponentsBundel("
        "component_name, Current_Edge_Index, From, To, tree_edge, type, Value)",
        "    return circuit_element, Next_Edge_index",
    ]
    result = run_pipeline(body, vi_name="Resistor", interface=iface)
    joined = "\n".join(result.lines)
    assert "输入未连线" not in joined
    assert "From = from_" not in joined
    assert "To = to" not in joined
    assert "component_name = name" not in joined
    assert "tree_edge = None" not in joined
    assert "type = 5" not in joined
    assert "StarSim_Trans_ComponentsBundel(" in joined
    # Call should use params / simples directly
    assert "from_" in joined
    assert "name" in joined
    assert "None" in joined
    assert "5" in joined
