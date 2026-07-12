"""SSA-style singleton inlining across reassignments (type=5 then type=21)."""

from __future__ import annotations

from lv_trans.graph.interface_parser import ViInterface
from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection
from lv_trans.quality.inline_singletons import inline_singletons
from lv_trans.quality.pipeline import run_pipeline
from lv_trans.quality.stmt import parse_lines


def test_fold_multiuse_none_literal():
    """Cap: tree_edge=None used in both Bundel calls should fold away."""
    stmts = parse_lines(
        [
            "    tree_edge = None",
            "    a = Bundel(name, tree_edge, 5, val)",
            "    b = Bundel(name, tree_edge, 21, tree_edge)",
        ]
    )
    out = inline_singletons(stmts)
    text = "\n".join(f"{','.join(s.targets)} = {s.expr}" for s in out)
    assert "tree_edge = None" not in text
    assert "tree_edge" not in text
    assert "None" in text


def test_string_key_original_type_does_not_block_type_inline():
    stmts = parse_lines(
        [
            "    type = 21",
            "    a = Bundel(name, type, None)",
            '    info = {**base, "original type": 2, "G": g}',
        ]
    )
    out = inline_singletons(stmts)
    text = "\n".join(f"{s.targets}={s.expr}" for s in out)
    assert "['type']=21" not in text
    assert "Bundel(name, 21, None)" in text.replace(" ", "") or ", 21," in text


def test_inline_reassigned_type_literals():
    stmts = parse_lines(
        [
            "    type = 5",
            "    a = Bundel(name, type, val)",
            "    type = 21",
            "    b = Bundel(name, type, None)",
        ]
    )
    out = inline_singletons(stmts)
    text = "\n".join(
        f"{','.join(s.targets)} = {s.expr}" if s.targets else s.expr for s in out
    )
    assert "type = 5" not in text
    assert "type = 21" not in text
    assert "Bundel(name, 5, val)" in text.replace(" ", "") or "Bundel(name, 5," in text
    assert "Bundel(name, 21," in text or "Bundel(name, 21, None)" in text.replace(" ", "")


def test_cap_pipeline_inlines_type_and_edge_index():
    iface = ViInterface(
        terminals=[
            Terminal(
                name="Name",
                direction=TerminalDirection.INPUT,
                lv_type=LvType(LvTypeKind.STRING),
            ),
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
        ]
    )
    body = [
        "    tmp_25d0 = process_info_in[\"EdgeIndex\"]",
        "    tmp_00b2 = [rc]",
        "    type = 5",
        "    tree_edge = None",
        "    Current_Edge_Index = tmp_25d0",
        "    circuit_element, Next_Edge_index = Bundel("
        "name, Current_Edge_Index, from_node, to_node, tree_edge, type, tmp_00b2)",
        "    tmp_006c = circuit_element",
        "    type = 21",
        "    Current_Edge_Index = Next_Edge_index",
        "    circuit_element, Next_Edge_index = Bundel("
        "name, Current_Edge_Index, from_node, to_node, tree_edge, type, tree_edge)",
        "    tmp_00e6 = circuit_element",
        "    arr = [base, tmp_006c, tmp_00e6]",
        "    return arr",
    ]
    result = run_pipeline(body, interface=iface)
    joined = "\n".join(result.lines)
    assert "type = 5" not in joined
    assert "type = 21" not in joined
    calls = [ln for ln in result.lines if "Bundel(" in ln]
    assert len(calls) == 2
    assert ", 5," in calls[0].replace(" ", "") or ", 5," in calls[0]
    assert ", 21," in calls[1].replace(" ", "") or ", 21," in calls[1]
    # Still keep distinct components (first saved temp != second live value).
    arr = next(ln for ln in result.lines if "arr" in ln and "[" in ln)
    inside = arr.split("[", 1)[1].rsplit("]", 1)[0]
    parts = [p.strip() for p in inside.split(",")]
    assert parts[1] != parts[2]
    assert parts[1] != "circuit_element"
