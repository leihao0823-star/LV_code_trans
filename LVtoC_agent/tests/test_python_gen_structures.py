"""Python 后端结构折叠：For/Case/显式 While + 移位寄存器写回。"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.ir.builder import build_ir


def _generate(pseudo: str, name: str = "Demo") -> str:
    module = build_ir(Path(f"D:/x/{name}.vi"), pseudo, "")
    source, _ = PythonGenerator().generate(module, [])
    compile(source, f"<{name}>", "exec")
    return source


def _load(source: str, function_name: str):
    namespace: dict[str, object] = {}
    exec(source, namespace)
    return namespace[function_name]


def test_fixed_count_for_loop_is_executable():
    source = _generate(
        """\
def Demo(n):
    total = 0
    ForLoop_1=main_diagram.addForLoop(N=n,Label="For Loop")
    with ForLoop_1.diagram as diagram_2:
        total = total + 1
    return total
"""
    )

    import ast
    loop = next(node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.For))
    assert isinstance(loop.target, ast.Name) and loop.target.id.startswith("index_")
    assert ast.dump(loop.iter) == ast.dump(ast.parse("range(int(n))", mode="eval").body)
    assert "UNLOWERED: DiagramControlFlow" not in source
    assert _load(source, "Demo")(4) == 4


def test_indexed_for_infers_count_and_shift_register_writeback():
    source = _generate(
        """\
def ParallelSum(values):
    initial = 0
    ForLoop_79=main_diagram.addForLoop(N=None,Label="Parallel For Loop")
    loopTunnel_95=ForLoop_79.addInput(values,index=True)
    reg_86=ForLoop_79.addShiftRegister(init=initial)
    write_terminal=reg_86.tri
    with ForLoop_79.diagram as diagram_106:
        next_value=reg_86.tli+loopTunnel_95.ti
        next_value.connectTo(write_terminal)
    final=reg_86.tro
    return final
""",
        name="ParallelSum",
    )

    import ast
    loop = next(node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.For))
    assert isinstance(loop.target, ast.Tuple) and len(loop.target.elts) == 2
    index, item = loop.target.elts
    assert index.id.startswith("index_") and item.id.startswith("tunnel_value_")
    assert ast.dump(loop.iter) == ast.dump(ast.parse("enumerate(values)", mode="eval").body)
    assert any(isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == item.id
               for statement in loop.body for node in ast.walk(statement))
    import re
    writeback = re.search(r"(state_\w+) = next_value", source)
    assert writeback
    assert "final = " + writeback.group(1) in source
    assert "next_value = " + writeback.group(1) in source
    assert ".tri" not in source
    assert _load(source, "ParallelSum")([1, 2, 3, 4]) == 10


def test_boolean_case_emits_exclusive_branches():
    source = _generate(
        """\
def Choose(flag):
    result = 0
    CaseStructure_3=main_diagram.addCaseStructure(selector=flag,FrameNames=[False,True])
    with CaseStructure_3.diagrams[0] as diagram_4:
        result = 10
    with CaseStructure_3.diagrams[1] as diagram_5:
        result = 20
    return result
""",
        name="Choose",
    )

    choose = _load(source, "Choose")
    assert "if flag:" in source
    assert "else:" in source
    assert choose(False) == 10
    assert choose(True) == 20


def test_case_input_and_output_tunnels_are_initialized_before_branches():
    source = _generate(
        """\
def TunnelCase(flag, value):
    CaseStructure_8=main_diagram.addCaseStructure(selector=flag,FrameNames=[False,True])
    Tunnel_10=CaseStructure_8.addInput(value)
    Tunnel_20_outputs=[]
    with CaseStructure_8.diagrams[0] as diagram_9:
        Tunnel_20_outputs.append(Tunnel_10.tis[0] - 1)
    with CaseStructure_8.diagrams[1] as diagram_10:
        Tunnel_20_outputs.append(Tunnel_10.tis[1] + 1)
    result=CaseStructure_8.addOutput(Tunnel_20_outputs).to
    return result
""",
        name="TunnelCase",
    )

    tunnel_case = _load(source, "TunnelCase")
    import ast
    tree = ast.parse(source)
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef))
    collection = next(n for n in function.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.List) and not n.value.elts)
    branch = next(n for n in function.body if isinstance(n, ast.If))
    assert collection.lineno < branch.lineno
    appends = [n for n in ast.walk(branch) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "append"]
    assert len(appends) == 2
    assert all(n.func.value.id == collection.targets[0].id for n in appends)
    assert ".tis" not in source
    assert tunnel_case(False, 10) == 9
    assert tunnel_case(True, 10) == 11


def test_indexed_for_output_collects_each_iteration():
    source = _generate(
        """\
def Collect(n):
    ForLoop_4=main_diagram.addForLoop(N=n,Label="For Loop")
    with ForLoop_4.diagram as diagram_5:
        current=ForLoop_4.Counter * 2
        result=ForLoop_4.addOutput(current,index=True).to
    return result
""",
        name="Collect",
    )

    assert "result = []" in source
    assert "result.append(current)" in source
    assert _load(source, "Collect")(4) == [0, 2, 4, 6]


def test_explicit_while_condition_lowers_but_missing_condition_stays_honest():
    explicit = _generate(
        """\
def ExplicitWhile(keep_going):
    WhileLoop_1=main_diagram.addWhileLoop(condition=keep_going)
    with WhileLoop_1.diagram as diagram_2:
        keep_going = False
    return keep_going
""",
        name="ExplicitWhile",
    )
    # LabVIEW While loops are post-tested: `while True:` with a break guard.
    assert "while True:" in explicit
    assert "if not (keep_going):" in explicit
    assert "while keep_going:" not in explicit

    unresolved = _generate(
        """\
def UnknownWhile():
    WhileLoop_2=main_diagram.addWhileLoop()
    with WhileLoop_2.diagram as diagram_3:
        x = 1
    return x
""",
        name="UnknownWhile",
    )
    assert "while True:" not in unresolved
    assert "UNLOWERED: DiagramControlFlow" in unresolved


def test_while_end_terminal_and_shift_register_writeback_execute_once():
    # ``False`` wired to the End terminal with StopIfTrue=False is the exact
    # Advisor evidence of the Shift Register Delay VI: a post-tested loop that
    # always runs the body exactly once, then breaks.
    source = _generate(
        """\
def StopAfterOne():
    WhileLoop_2=main_diagram.addWhileLoop(Label="While Loop")
    WhileLoop_2.StopIfTrue=False
    reg_3=WhileLoop_2.addShiftRegister(init=0)
    write_terminal=reg_3.tri
    with WhileLoop_2.diagram as diagram_4:
        next_value=reg_3.tli+1
        False.connectTo(WhileLoop_2.End)
        next_value.connectTo(write_terminal)
        cosmetic_copy=write_terminal
        reg_3.tli
    final=reg_3.tro
    return final
""",
        name="StopAfterOne",
    )

    assert "while True:" in source
    assert "if not (False):" in source
    import re
    writeback = re.search(r"(state_\w+) = next_value", source)
    assert writeback
    assert "final = " + writeback.group(1) in source
    assert "next_value = " + writeback.group(1) in source
    assert "cosmetic_copy" not in source
    assert not any(line.strip() == "reg_3" for line in source.splitlines())
    assert "WhileLoop_2.End" not in source
    assert _load(source, "StopAfterOne")() == 1


def test_real_waveform_for_loop_data_chain_is_executable():
    source = _generate(
        '''\
def MakeWaveform():
    stamp=vibridge.func("Get Date/Time In Seconds",)[0]
    count=4
    ForLoop_208=main_diagram.addForLoop(N=count,Label="For Loop")
    with ForLoop_208.diagram as diagram_212:
        random_value=vimath.random()
        scaled=random_value*100.0
        samples=ForLoop_208.addOutput(scaled,index=True).to
    wave=viwave.BuildWaveform(None,{"Y":samples,"t0":stamp,"dt":0.2})
    waveform,name,value,error_in=wave,"NI_ChannelName",0,None
    result,replaced,error_out=vibridge.func("Set Waveform Attribute",waveform,name,value,error_in)
    return result
''',
        name="MakeWaveform",
    )

    assert "import random" in source
    assert "import time" in source
    assert "UNLOWERED" not in source
    result = _load(source, "MakeWaveform")()
    assert len(result["Y"]) == 4
    assert result["dt"] == 0.2
    assert result["attributes"]["NI_ChannelName"] == 0


def test_running_average_primitives_execute_without_labview_runtime():
    source = _generate(
        '''\
def RunningStep(a, b, c, d):
    vitime.WaitMs(0)
    total=vilogic.CompoundArithmetic(inputs=(a,b,c,d),mode="Add",invert_output=False,)
    average=total/4.0
    result=vicluster.Bundle(d,average)
    return result
''',
        name="RunningStep",
    )

    assert "import time" in source
    assert "UNLOWERED" not in source
    assert _load(source, "RunningStep")(1.0, 2.0, 3.0, 4.0) == (4.0, 2.5)


def test_file_io_primitives_execute_with_python_file_object(tmp_path):
    source = _generate(
        """\
def WriteData(base, data, byte_order):
    path = vibridge.func("Build Path",base,"sample.bin")[0]
    refnum, cancelled, error = vibridge.func("Open/Create/Replace File",path,2,2,None,None,False)
    refnum, cancelled, error = vibridge.func("Write to Binary File",refnum,data,byte_order,None,None,False)
    path, error = vibridge.func("Close File",refnum,None)
    return path
""",
        name="WriteData",
    )
    write_data = _load(source, "Writedata")()
    result = write_data.run(str(tmp_path), [1.0, 2.0], 2)
    assert result is None
    payload = (tmp_path / "sample.bin").read_bytes()
    assert struct.unpack("<2d", payload) == (1.0, 2.0)
    write_data.run(str(tmp_path), [1.0, 2.0], 0)
    payload = (tmp_path / "sample.bin").read_bytes()
    assert struct.unpack(">2d", payload) == (1.0, 2.0)


def test_documented_normalize_waveform_subvi_executes_end_to_end():
    from lv_trans.ir.nodes import IrNodeKind

    module = build_ir(
        Path("D:/x/NormalizeDemo.vi"),
        "def NormalizeDemo(waveform):\n"
        "    placeholder = 0\n"
        "    return normalized,scale,offset,error_out\n",
        "",
    )
    module.body[0].kind = IrNodeKind.CALL
    module.body[0].attrs = {
        "call_kind": "subvi",
        "subvi_path": r"C:\Program Files (x86)\National Instruments\LabVIEW 2020\vi.lib\Waveform\WDTOps.llb\Normalize Waveform.vi",
        "callee_fn": "",
        "resolved": False,
        "args": "waveform, None",
        "targets": ["normalized", "scale", "offset", "error_out"],
        "indent": 1,
    }
    source, _ = PythonGenerator().generate(module, [])
    compile(source, "<NormalizeDemo>", "exec")

    assert "UNLOWERED: UnresolvedCall" not in source
    normalized, scale, offset, error_out = _load(source, "NormalizeDemo")(
        {"Y": [0.0, 2.0, 4.0], "dt": 0.5, "t0": 10.0}
    )
    assert normalized == {"Y": [-1.0, 0.0, 1.0], "dt": 0.5, "t0": 10.0}
    assert scale == 2.0
    assert offset == 2.0
    assert error_out is None


def test_undefined_advisor_wire_cascades_to_honest_output_failure():
    source = _generate(
        '''\
def BrokenAdvisor(stop):
    ctl_Result=panel.addNumericControl(is_indicator=True,label="Result")
    WhileLoop_1=main_diagram.addWhileLoop(Label="While Loop")
    with WhileLoop_1.diagram as diagram_2:
        value=ter_0046+1
        stop.connectTo(WhileLoop_1.End)
        value.connectTo(ctl_Result.t)
''',
        name="BrokenAdvisor",
    )

    assert "ter_0046" not in source
    assert "UNLOWERED: UnavailableRef" in source
    with pytest.raises(NotImplementedError, match="UnavailableRef"):
        _load(source, "BrokenAdvisor")(False)
