"""dedupe_identical_rhs must not rewrite uses before the duplicate definition."""

from __future__ import annotations

from lv_trans.graph.interface_parser import ViInterface
from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection
from lv_trans.quality.dedupe import dedupe_identical_rhs
from lv_trans.quality.pipeline import run_pipeline
from lv_trans.quality.stmt import parse_lines


def test_dedupe_does_not_collapse_reassigned_ident():
    """Cap: two ``x = circuit_element`` after reassignment must stay distinct."""
    stmts = parse_lines(
        [
            "    circuit_element, Next_Edge_index = Bundel(a)",
            "    ter_006c = circuit_element",
            "    circuit_element, Next_Edge_index = Bundel(b)",
            "    ter_00e6 = circuit_element",
            "    arr = [base, ter_006c, ter_00e6]",
        ]
    )
    out = dedupe_identical_rhs(stmts)
    arr = [s for s in out if s.targets == ["arr"]][0]
    assert "ter_006c" in arr.expr and "ter_00e6" in arr.expr
    assert arr.expr.count("ter_006c") == 1


def test_pipeline_preserves_both_circuit_elements():
    """Full quality path must not inline first circuit_element across reassignment."""
    from lv_trans.quality.pipeline import run_pipeline

    body = [
        "    circuit_element, Next_Edge_index = Bundel(a)",
        "    ter_006c = circuit_element",
        "    circuit_element, Next_Edge_index = Bundel(b)",
        "    ter_00e6 = circuit_element",
        "    arr = [base, ter_006c, ter_00e6]",
        "    return arr",
    ]
    result = run_pipeline(body)
    arr_line = next(ln for ln in result.lines if "arr" in ln and "[" in ln)
    # Must keep two distinct component slots (temps), not the rebound name twice.
    assert "[base, circuit_element, circuit_element]" not in arr_line.replace(" ", "")
    assert "[base, circuit_element, ter_00e6]" not in arr_line.replace(" ", "")
    assert "[base, circuit_element,tmp_00e6]" not in arr_line.replace(" ", "")
    # First slot must not be the live circuit_element name after the second Bundel.
    inside = arr_line.split("[", 1)[1].rsplit("]", 1)[0]
    parts = [p.strip() for p in inside.split(",")]
    assert parts[1] != "circuit_element"
    assert parts[1] != parts[2]


def test_dedupe_does_not_rewrite_earlier_value():
    stmts = parse_lines(
        [
            "    tree_edge = None",
            "    Value = tmp_00b2",
            "    a = fn(tree_edge, type, Value)",
            "    tree_edge = None",
            "    Value = None",
            "    b = fn(tree_edge, type, Value)",
        ]
    )
    out = dedupe_identical_rhs(stmts)
    # First call must keep distinct Value (tmp), not collapse to tree_edge.
    first = [s for s in out if s.targets == ["a"]][0]
    assert "tmp_00b2" in first.expr or "Value" in first.expr
    assert first.expr.count("tree_edge") == 1


def test_cap_like_pipeline_keeps_value_distinct():
    iface = ViInterface(
        terminals=[
            Terminal(
                name="from node",
                direction=TerminalDirection.INPUT,
                lv_type=LvType(LvTypeKind.I32),
            ),
            Terminal(
                name="to node",
                direction=TerminalDirection.INPUT,
                lv_type=LvType(LvTypeKind.I32),
            ),
            Terminal(
                name="Name",
                direction=TerminalDirection.INPUT,
                lv_type=LvType(LvTypeKind.STRING),
            ),
        ]
    )
    body = [
        "    tmp_00b2 = [rc]",
        "    type = 5",
        "    tree_edge = None #输入未连线",
        "    Value = tmp_00b2",
        "    Current_Edge_Index = 0",
        "    circuit_element, Next_Edge_index = Bundel("
        "name, Current_Edge_Index, from_node, to_node, tree_edge, type, Value)",
        "    type = 21",
        "    tree_edge = None #输入未连线",
        "    Value = None #输入未连线",
        "    Current_Edge_Index = Next_Edge_index",
        "    circuit_element, Next_Edge_index = Bundel("
        "name, Current_Edge_Index, from_node, to_node, tree_edge, type, Value)",
        "    return circuit_element, Next_Edge_index",
    ]
    result = run_pipeline(body, interface=iface)
    calls = [ln for ln in result.lines if "Bundel(" in ln]
    assert len(calls) == 2
    # First call: Value is the array temp, not the same as tree_edge (None).
    assert "tmp_00b2" in calls[0] or "[rc]" in calls[0]
    # 5th and 7th args must differ on the first call.
    inside = calls[0].split("Bundel(", 1)[1].rsplit(")", 1)[0]
    args = [a.strip() for a in inside.split(",")]
    assert args[4] != args[6], calls[0]
    # Second call: both unwired — args may both be tree_edge/None after dedupe.
    inside2 = calls[1].split("Bundel(", 1)[1].rsplit(")", 1)[0]
    args2 = [a.strip() for a in inside2.split(",")]
    assert args2[4] in ("None", "tree_edge")
    assert args2[6] in ("None", "tree_edge")
