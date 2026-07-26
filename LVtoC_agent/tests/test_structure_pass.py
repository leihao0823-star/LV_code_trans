"""结构折叠 pass 测试（设计文档步骤1）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.ir.builder import build_ir
from lv_trans.ir.nodes import IrNodeKind
from lv_trans.ir.structure_pass import fold_structures


FOR_PSEUDO = """\
def demo(n):
    ForLoop_1=main_diagram.addForLoop(N=ter_0E3A,Label="For Loop",size=(355,134),position=(10,20))
    with ForLoop_1.diagram as diagram_2:
        x = Tunnel_100.tis[1]
        Tunnel_200.append(x)
    y = 1
"""

CASE_PSEUDO = """\
def demo(sel):
    CaseStructure_3=main_diagram.addCaseStructure(selector=ter_S,FrameNames=[False,True],size=(1,1))
    with CaseStructure_3.diagrams[0] as diagram_4:
        a = 1
    with CaseStructure_3.diagrams[1] as diagram_5:
        a = 2
        b = 3
"""

NESTED_PSEUDO = """\
def demo(n):
    ForLoop_1=main_diagram.addForLoop(N=n,Label="For Loop",size=(1,1),position=(0,0))
    with ForLoop_1.diagram as diagram_2:
        CaseStructure_9=diagram_2.addCaseStructure(selector=flag,FrameNames=[False,True])
        with CaseStructure_9.diagrams[1] as diagram_7:
            z = 5
"""

WHILE_PSEUDO = """\
def demo(stop):
    WhileLoop_2=main_diagram.addWhileLoop(Label="While Loop")
    with WhileLoop_2.diagram as diagram_3:
        value = 1
        stop.connectTo(WhileLoop_2.End)
"""


def _fold(pseudo: str):
    module = build_ir(Path("D:/x/Demo.vi"), pseudo, "")
    return fold_structures(module.body)


def test_for_loop_folded_with_children():
    body = _fold(FOR_PSEUDO)
    fors = [n for n in body if n.kind == IrNodeKind.FOR and n.attrs.get("role") == "structure"]
    assert len(fors) == 1
    loop = fors[0]
    assert loop.attrs["count"] == "ter_0E3A"
    assert len(loop.children) == 1  # 一个 diagram 分支
    branch = loop.children[0]
    assert branch.attrs["role"] == "branch"
    assert len(branch.children) == 2  # tis 读 + append
    # 声明行不再以未折叠节点形式存在（结构节点自身保留 source_line 便于溯源）
    assert not any(
        "addForLoop" in str(n.source_line or "")
        for n in body
        if n.attrs.get("role") != "structure"
    )
    assert not any(str(n.attrs.get("text", "")).startswith("with ") for n in body)
    # 结构外的语句原样保留
    assert any(n.kind == IrNodeKind.ASSIGN and n.attrs.get("target") == "y" for n in body)


def test_case_folded_with_two_branches():
    body = _fold(CASE_PSEUDO)
    cases = [n for n in body if n.kind == IrNodeKind.CASE and n.attrs.get("role") == "structure"]
    assert len(cases) == 1
    case = cases[0]
    assert case.attrs["selector"] == "ter_S"
    assert case.attrs["frames"] == ["False", "True"]
    assert [b.attrs["branch"] for b in case.children] == [0, 1]
    assert [b.attrs["frame"] for b in case.children] == ["False", "True"]
    assert len(case.children[0].children) == 1
    assert len(case.children[1].children) == 2


def test_nested_case_inside_for():
    body = _fold(NESTED_PSEUDO)
    loop = next(n for n in body if n.kind == IrNodeKind.FOR)
    branch = loop.children[0]
    inner_cases = [n for n in branch.children if n.kind == IrNodeKind.CASE]
    assert len(inner_cases) == 1
    assert inner_cases[0].children[0].attrs["branch"] == 1
    assert inner_cases[0].children[0].children[0].attrs.get("target") == "z"


def test_no_structures_passthrough():
    body = _fold("def f(x):\n    y = x + 1\n    return y\n")
    assert [n.kind for n in body] == [IrNodeKind.ASSIGN, IrNodeKind.RETURN]


def test_while_end_terminal_becomes_continue_condition():
    body = _fold(WHILE_PSEUDO)
    loop = next(n for n in body if n.kind == IrNodeKind.WHILE)
    assert loop.attrs["condition"] == "not (stop)"
    assert loop.attrs["condition_source"] == "end_terminal"
    assert loop.attrs["stop_if_true"] is True
    assert not any(".End" in str(n.source_line or "") for n in loop.children[0].children)


def test_while_continue_if_true_mode_is_not_inverted():
    body = _fold(
        """\
def demo(keep_going):
    WhileLoop_4=main_diagram.addWhileLoop()
    WhileLoop_4.StopIfTrue=False
    with WhileLoop_4.diagram as diagram_5:
        keep_going.connectTo(WhileLoop_4.End)
        value = 1
"""
    )
    loop = next(n for n in body if n.kind == IrNodeKind.WHILE)
    assert loop.attrs["condition"] == "keep_going"
    assert loop.attrs["stop_if_true"] is False


def test_missing_indent_is_safe_noop():
    from lv_trans.ir.nodes import TypedIrNode

    nodes = [
        TypedIrNode(IrNodeKind.ASSIGN, attrs={
            "target": "ForLoop_1",
            "value": "main_diagram.addForLoop(N=3,Label=\"x\")",
        }),
        TypedIrNode(IrNodeKind.RAW, attrs={"text": "with ForLoop_1.diagram as diagram_2:"}),
        TypedIrNode(IrNodeKind.ASSIGN, attrs={"target": "x", "value": "1"}),
    ]
    folded = fold_structures(nodes)
    # 缺 indent 不折叠、不丢节点
    assert len(folded) == 3
