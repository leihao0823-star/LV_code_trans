"""Structured operand coverage for the production Advisor parser."""

from __future__ import annotations

from pathlib import Path

from lv_trans.ast.models import OpKind
from lv_trans.parser import PseudocodeParser


def _ops(pseudo: str):
    return PseudocodeParser().parse(Path("D:/examples/Demo.vi"), pseudo).operations


def test_multiline_subvi_call_preserves_arguments_and_index_suffix():
    operations = _ops(
        '''\
result=vibridge.subvi(
    r"D:\\lib\\Nested.vi",
    source,
    make_value(1, [2, 3]),
)[0]
'''
    )

    call = next(op for op in operations if op.op_kind == OpKind.SUBVI_CALL)
    assert call.result_vars == ["result"]
    assert call.inputs == ["source", "make_value(1, [2, 3])"]
    assert call.attrs["args"] == "source, make_value(1, [2, 3]),"
    assert call.attrs["index_suffix"] == "0"
    assert call.attrs["indent"] == 0


def test_cluster_operations_populate_sources_fields_and_targets():
    operations = _ops(
        '''\
left,right=vicluster.NamedUnbundle(cluster_value,["Left","Right"])
updated=vicluster.NamedBundle(cluster_value,{"Left": left + 1,"Meta": make_meta(1,2)})
'''
    )

    unbundle = next(op for op in operations if op.op_kind == OpKind.NAMED_UNBUNDLE)
    assert unbundle.result_vars == ["left", "right"]
    assert unbundle.inputs == ["cluster_value"]
    assert unbundle.attrs["fields"] == ["Left", "Right"]

    bundle = next(op for op in operations if op.op_kind == OpKind.NAMED_BUNDLE)
    assert bundle.result_vars == ["updated"]
    assert bundle.attrs["base"] == "cluster_value"
    assert bundle.attrs["fields"] == {
        "Left": "left + 1",
        "Meta": "make_meta(1,2)",
    }


def test_connections_and_all_structure_declarations_are_typed():
    operations = _ops(
        '''\
ctl_result.t=ter_001
next_value.connectTo(write_terminal)
ForLoop_1=main_diagram.addForLoop(N=count)
WhileLoop_2=main_diagram.addWhileLoop(condition=keep_going)
CaseStructure_3=main_diagram.addCaseStructure(selector=mode,FrameNames=["A","Default"])
'''
    )

    connections = [op for op in operations if op.op_kind == OpKind.CONNECT_TO]
    assert [(op.attrs["source"], op.attrs["target"]) for op in connections] == [
        ("ter_001", "ctl_result.t"),
        ("next_value", "write_terminal"),
    ]
    structures = [op for op in operations if op.op_kind in {OpKind.FOR_LOOP, OpKind.WHILE_LOOP, OpKind.CASE}]
    assert [op.op_kind for op in structures] == [
        OpKind.FOR_LOOP,
        OpKind.WHILE_LOOP,
        OpKind.CASE,
    ]
    assert [op.attrs["structure_id"] for op in structures] == [
        "ForLoop_1",
        "WhileLoop_2",
        "CaseStructure_3",
    ]


def test_inline_comment_brackets_do_not_merge_following_statement():
    operations = _ops(
        "first=1  # Advisor evidence contains unmatched ([{\n"
        "second=2\n"
    )

    assigns = [op for op in operations if op.op_kind == OpKind.ASSIGN]
    assert [op.result_vars for op in assigns] == [["first"], ["second"]]
