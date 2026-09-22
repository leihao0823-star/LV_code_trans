"""Production Parser→Semantic→IR→Python structure lowering regressions."""

from __future__ import annotations

from pathlib import Path

import pytest

from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.ir.nodes import IrNodeKind, walk_ir_nodes
from lv_trans.pipeline.ir_stage import build_module_from_pseudo
from lv_trans.sdk.library import SDKLibrary


def _generate(tmp_path: Path, name: str, pseudo: str):
    vi_path = tmp_path / f"{name}.vi"
    vi_path.write_bytes(b"")
    module = build_module_from_pseudo(vi_path, pseudo, "", SDKLibrary())
    source, _ = PythonGenerator().generate(module, [])
    compile(source, f"<{name}>", "exec")
    namespace: dict[str, object] = {}
    exec(source, namespace)
    return module, source, namespace[name]


def test_production_for_uses_canonical_inputs_outputs_and_executes(tmp_path: Path):
    module, source, collect = _generate(
        tmp_path,
        "Collect",
        "def Collect(values):\n"
        "    ForLoop_4=main_diagram.addForLoop(N=None,Label=\"For Loop\")\n"
        "    loopTunnel_5=ForLoop_4.addInput(values,index=True)\n"
        "    with ForLoop_4.diagram as diagram_5:\n"
        "        current=loopTunnel_5.ti*2\n"
        "        result=ForLoop_4.addOutput(current,index=True).to\n"
        "    return result\n",
    )

    loop = next(node for node in walk_ir_nodes(module.body) if node.kind == IrNodeKind.FOR)
    assert loop.attrs["inputs"] == [
        {
            "tunnel": "loopTunnel_5",
            "source": "values",
            "indexed": True,
            "source_line": "loopTunnel_5=ForLoop_4.addInput(values,index=True)",
        }
    ]
    assert loop.attrs["outputs"][0]["target"] == "result"
    assert loop.attrs["outputs"][0]["indexed"] is True
    assert "fold_structures" not in source
    assert "addInput" not in source
    assert "addOutput" not in source
    assert ".ti" not in source
    assert collect([1, 2, 3]) == [2, 4, 6]


def test_production_nested_for_case_executes_without_structure_api_leaks(tmp_path: Path):
    _module, source, choose_many = _generate(
        tmp_path,
        "ChooseMany",
        "def ChooseMany(n, flag):\n"
        "    result=0\n"
        "    ForLoop_1=main_diagram.addForLoop(N=n,Label=\"For Loop\")\n"
        "    with ForLoop_1.diagram as diagram_2:\n"
        "        CaseStructure_3=diagram_2.addCaseStructure(selector=flag,FrameNames=[False,True])\n"
        "        with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "            result=result+1\n"
        "        with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "            result=result+2\n"
        "    return result\n",
    )

    import ast
    loop = next(node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.For))
    branch = next(node for node in loop.body if isinstance(node, ast.If))
    assert isinstance(loop.target, ast.Name) and loop.target.id.startswith("index_")
    assert isinstance(branch.test, ast.Name) and branch.test.id == "flag"
    assert loop.lineno < branch.lineno
    assert "CaseStructure_3" not in source
    assert "main_diagram" not in source
    assert choose_many(3, False) == 3
    assert choose_many(3, True) == 6


def test_production_while_shift_register_uses_typed_writeback(tmp_path: Path):
    module, source, stop_after_one = _generate(
        tmp_path,
        "StopAfterOne",
        "def StopAfterOne(stop):\n"
        "    WhileLoop_2=main_diagram.addWhileLoop(Label=\"While Loop\")\n"
        "    reg_3=WhileLoop_2.addShiftRegister(init=0)\n"
        "    write_terminal=reg_3.tri\n"
        "    with WhileLoop_2.diagram as diagram_3:\n"
        "        current=reg_3.tli+1\n"
        "        current.connectTo(write_terminal)\n"
        "        stop.connectTo(WhileLoop_2.End)\n"
        "        stop=True\n"
        "    final=reg_3.tro\n"
        "    return final\n",
    )

    writeback = next(
        node for node in walk_ir_nodes(module.body)
        if node.kind == IrNodeKind.SHIFT_REGISTER and node.attrs.get("phase") == "writeback"
    )
    assert writeback.attrs["register"] == "reg_3"
    assert writeback.attrs["value"] == "current"
    from lv_trans.codegen.readability_plan import prepare_codegen
    register_name = prepare_codegen(module, []).name_plan.mapping("python")["reg_3"]
    assert register_name + " = current" in source
    assert "final = " + register_name in source
    assert not any(token in source for token in (".tli", ".tri", ".tro", "addShiftRegister"))
    assert stop_after_one(False) == 1


def test_production_missing_while_condition_degrades_honestly(tmp_path: Path):
    _module, source, unknown_while = _generate(
        tmp_path,
        "UnknownWhile",
        "def UnknownWhile():\n"
        "    WhileLoop_2=main_diagram.addWhileLoop()\n"
        "    with WhileLoop_2.diagram as diagram_3:\n"
        "        value=1\n"
        "    return value\n",
    )

    assert "while True:" not in source
    assert "UNLOWERED: DiagramControlFlow" in source
    with pytest.raises(NotImplementedError, match="DiagramControlFlow"):
        unknown_while()


def test_production_while_is_post_tested_not_pre_tested(tmp_path: Path):
    """LabVIEW While Loops always run the body at least once.

    Regression: a while with condition ``False`` (e.g. ``False`` wired to End)
    used to lower to ``while False:`` and execute zero iterations.
    """
    module, source, run_once = _generate(
        tmp_path,
        "StopAfterOne",
        "def StopAfterOne():\n"
        "    WhileLoop_2=main_diagram.addWhileLoop(Label=\"While Loop\")\n"
        "    WhileLoop_2.StopIfTrue=False\n"
        "    reg_3=WhileLoop_2.addShiftRegister(init=0)\n"
        "    write_terminal=reg_3.tri\n"
        "    with WhileLoop_2.diagram as diagram_3:\n"
        "        current=reg_3.tli+1\n"
        "        current.connectTo(write_terminal)\n"
        "        False.connectTo(WhileLoop_2.End)\n"
        "    final=reg_3.tro\n"
        "    return final\n",
    )

    loop = next(node for node in walk_ir_nodes(module.body) if node.kind == IrNodeKind.WHILE)
    assert loop.attrs["condition"] == "False"
    assert loop.attrs["stop_if_true"] is False
    assert "while True:" in source
    assert "if not (False):" in source
    from lv_trans.codegen.readability_plan import prepare_codegen
    register_name = prepare_codegen(module, []).name_plan.mapping("python")["reg_3"]
    assert register_name + " = current" in source
    assert "final = " + register_name in source
    assert run_once() == 1


def test_production_unavailable_shift_initializer_degrades_honestly(tmp_path: Path):
    """An omitted stacked shift-register initializer must not emit bare names.

    Advisor left ``ter_0053`` undefined for the Shift Register Delay VI; the
    initializer ``init=ter_0053`` must degrade the structure instead of
    generating ``reg_75 = ter_0053``.
    """
    _module, source, _unknown = _generate(
        tmp_path,
        "Delay",
        "def Delay():\n"
        "    WhileLoop_498=main_diagram.addWhileLoop(Label=\"While Loop\")\n"
        "    reg_75=WhileLoop_498.addShiftRegister(init=ter_0053)\n"
        "    with WhileLoop_498.diagram as diagram_65:\n"
        "        reg_75.tli\n"
        "    return 0\n",
    )

    assert "reg_75 = ter_0053" not in source
    assert "UNLOWERED" in source
