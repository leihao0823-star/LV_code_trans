"""Tests for ctl_* control map from pseudo source."""

from __future__ import annotations

from lv_trans.codegen.viscript import build_control_map, find_output_bindings, return_value_from_body
from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection


def test_build_control_map_from_pseudo_only():
    pseudo = (
        'ctl_Sn=panel.addNumericControl(label="Sn",is_indicator=False)\n'
        'ctl_R=panel.addNumericControl(label="R",is_indicator=True)\n'
        "ter_x=ctl_Sn.t/2\n"
        "ter_x.connectTo(ctl_R.t)\n"
    )
    terminals = [
        Terminal(name="Sn", direction=TerminalDirection.INPUT, lv_type=LvType(kind=LvTypeKind.DBL)),
        Terminal(name="R", direction=TerminalDirection.OUTPUT, lv_type=LvType(kind=LvTypeKind.DBL)),
    ]
    cmap = build_control_map([], terminals, pseudo=pseudo)
    assert cmap["ctl_Sn.t"] == "sn"
    assert cmap["ctl_R.t"] == "r"


def test_return_multi_output_from_connect_to():
    pseudo = (
        "ter_a=1\n"
        "ter_b=2\n"
        "ter_a.connectTo(ctl_R.t)\n"
        "ter_b.connectTo(ctl_L.t)\n"
    )
    terminals = [
        Terminal(name="R", direction=TerminalDirection.OUTPUT, lv_type=LvType(kind=LvTypeKind.DBL)),
        Terminal(name="L", direction=TerminalDirection.OUTPUT, lv_type=LvType(kind=LvTypeKind.DBL)),
    ]
    body = []
    cmap = build_control_map(body, terminals, pseudo=pseudo)
    for line in pseudo.splitlines():
        from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

        body.append(TypedIrNode(IrNodeKind.RAW, source_line=line))
    ret = return_value_from_body(body, cmap, terminals)
    assert ret == "r, l"
