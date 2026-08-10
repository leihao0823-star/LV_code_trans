"""C 端结构发射测试（设计文档步骤3）：For/Case 折叠节点 → 真实 C 块。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.codegen.c_gen import CGenerator
from lv_trans.ir.builder import build_ir


def _gen(pseudo: str) -> str:
    module = build_ir(Path("D:/x/Demo.vi"), pseudo, "")
    _, source = CGenerator().generate(module, [])
    return source


def test_for_loop_with_resolved_count():
    src = _gen(
        "def demo(n):\n"
        '    ForLoop_1=main_diagram.addForLoop(N=n,Label="For Loop",size=(1,1),position=(0,0))\n'
        "    with ForLoop_1.diagram as diagram_2:\n"
        "        acc = 0\n"
        "        acc = acc + 1\n"
    )
    assert "for (int i_forloop_1 = 0; i_forloop_1 < (int)(n); i_forloop_1++) {" in src
    assert "double acc = 0;" in src
    assert src.count("{") == src.count("}")


def test_for_loop_unresolved_count_todo_block():
    src = _gen(
        "def demo(x):\n"
        '    ForLoop_1=main_diagram.addForLoop(N=None,Label="For Loop",size=(1,1),position=(0,0))\n'
        "    with ForLoop_1.diagram as diagram_2:\n"
        "        y = x\n"
    )
    assert "TODO: loop count unresolved" in src
    assert src.count("{") == src.count("}")


def test_while_end_terminal_emits_real_c_condition():
    src = _gen(
        "def demo(stop):\n"
        '    WhileLoop_2=main_diagram.addWhileLoop(Label="While Loop")\n'
        "    with WhileLoop_2.diagram as diagram_3:\n"
        "        stop.connectTo(WhileLoop_2.End)\n"
        "        value = 1\n"
    )
    assert "TODO: while-loop stop condition unresolved" not in src
    assert "while (1) {" in src
    assert "break;" in src
    assert "while (!(stop)) {" not in src
    assert "WhileLoop_2.End" not in src


def test_while_shift_register_emits_init_read_and_writeback():
    src = _gen(
        "def demo(stop):\n"
        '    WhileLoop_2=main_diagram.addWhileLoop(Label="While Loop")\n'
        "    reg_3=WhileLoop_2.addShiftRegister(init=0)\n"
        "    write_terminal=reg_3.tri\n"
        "    with WhileLoop_2.diagram as diagram_3:\n"
        "        vitime.WaitMs(0)\n"
        '        current=vilogic.CompoundArithmetic(inputs=(reg_3.tli,1),mode="Add",invert_output=False,)\n'
        "        current.connectTo(write_terminal)\n"
        "        stop.connectTo(WhileLoop_2.End)\n"
        "    final=reg_3.tro\n"
    )
    assert "double reg_3 = 0;" in src
    assert "lv_wait_ms((unsigned long)(0));" in src
    assert "double current = ((reg_3) + (1));" in src
    assert "reg_3 = current;" in src
    assert "double final = reg_3;" in src
    assert ".tri" not in src
    assert ".tli" not in src
    assert ".tro" not in src


def test_shift_register_output_compiles_with_msvc(tmp_path: Path):
    """Compile the generated state loop when a local VS C toolchain exists."""
    vs_root = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft Visual Studio"
    vcvars = next(vs_root.glob("*/*/VC/Auxiliary/Build/vcvars64.bat"), None)
    cl = next(vs_root.glob("*/*/VC/Tools/MSVC/*/bin/Hostx64/x64/cl.exe"), None)
    if vcvars is None or cl is None:
        pytest.skip("MSVC x64 toolchain is not installed")

    module = build_ir(
        Path("D:/x/Demo.vi"),
        "def demo(stop):\n"
        '    WhileLoop_2=main_diagram.addWhileLoop(Label="While Loop")\n'
        "    reg_3=WhileLoop_2.addShiftRegister(init=0)\n"
        "    write_terminal=reg_3.tri\n"
        "    with WhileLoop_2.diagram as diagram_3:\n"
        "        vitime.WaitMs(0)\n"
        '        current=vilogic.CompoundArithmetic(inputs=(reg_3.tli,1),mode="Add",invert_output=False,)\n'
        "        current.connectTo(write_terminal)\n"
        "        stop.connectTo(WhileLoop_2.End)\n",
        "",
    )
    header, source = CGenerator().generate(module, [])
    (tmp_path / "Demo.h").write_text(header, encoding="utf-8")
    source_path = tmp_path / "Demo.c"
    source_path.write_text(source, encoding="utf-8")

    env_script = tmp_path / "msvc_env.bat"
    env_script.write_text(f'@call "{vcvars}" >nul\n@set\n', encoding="utf-8")
    env_dump = subprocess.run(
        ["cmd.exe", "/d", "/c", str(env_script)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout
    env = os.environ.copy()
    env.update(
        line.split("=", 1) for line in env_dump.splitlines() if "=" in line
    )
    result = subprocess.run(
        [str(cl), "/nologo", "/W4", "/WX", "/c", str(source_path), f"/Fo{tmp_path / 'Demo.obj'}"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_wait_and_compound_arithmetic_emit_real_c():
    src = _gen(
        "def demo(a, b, c):\n"
        "    vitime.WaitMs(0)\n"
        '    total=vilogic.CompoundArithmetic(inputs=(a,b,c),mode="Add",invert_output=False,)\n'
        "    sample=vimath.random()\n"
        "    result=total+sample\n"
    )
    assert "lv_wait_ms((unsigned long)(0));" in src
    assert "double total = ((a) + (b) + (c));" in src
    assert "double sample = ((double)rand() / (double)RAND_MAX);" in src
    assert "vitime." not in src
    assert "CompoundArithmetic" not in src


def test_boolean_case_to_if_else():
    src = _gen(
        "def demo(flag):\n"
        "    CaseStructure_3=main_diagram.addCaseStructure(selector=flag,FrameNames=[False,True])\n"
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        a = 1\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        a = 2\n"
    )
    assert "if (flag) {" in src
    assert "} else {" in src
    # True 分支在前
    assert src.index("a = 2") < src.index("a = 1")
    assert src.count("{") == src.count("}")


def test_numeric_frames_else_if_chain():
    src = _gen(
        "def demo(mode):\n"
        "    CaseStructure_3=main_diagram.addCaseStructure(selector=mode,FrameNames=[0,1,2])\n"
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        r = 10\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        r = 20\n"
        "    with CaseStructure_3.diagrams[2] as diagram_6:\n"
        "        r = 30\n"
    )
    assert "if (mode == 0) {" in src
    assert "} else if (mode == 1) {" in src
    assert "} else if (mode == 2) {" in src
    assert src.count("{") == src.count("}")


def test_string_frames_emit_real_strcmp_branches():
    # 现在字符串帧降为 strcmp if-else-if 链（此前整块注释）；分支内容为真实 C
    src = _gen(
        "def demo(name):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=name,FrameNames=["idle","run"])\n'
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        s = 1\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        s = 2\n"
    )
    assert "TODO case on" not in src
    assert 'strcmp(name, "idle")' in src
    assert "double s = 1;" in src  # 真实语句，非注释
    assert "/* double s = 1; */" not in src


def test_loop_tunnels_lowered_to_array_writes():
    src = _gen(
        "def demo(n):\n"
        '    ForLoop_1=main_diagram.addForLoop(N=n,Label="L",size=(1,1),position=(0,0))\n'
        "    with ForLoop_1.diagram as diagram_2:\n"
        "        x = Tunnel_100.tis[1]\n"
        "        Tunnel_200.append(x*2)\n"
    )
    # tis 读提升为带 TODO 的变量；append 降级为循环体数组写
    assert "double tunnel_100_in_1 = 0; /* TODO: wire from outer scope */" in src
    assert "double tunnel_200[(int)(n)];" in src
    assert "double x = tunnel_100_in_1;" in src
    assert "tunnel_200[i_forloop_1] = x*2;" in src
    assert "Tunnel_" not in src  # 无残留
    assert src.count("{") == src.count("}")


def test_case_tunnel_lowered_to_scalar():
    src = _gen(
        "def demo(flag):\n"
        "    CaseStructure_3=main_diagram.addCaseStructure(selector=flag,FrameNames=[False,True])\n"
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        Tunnel_300.append(1.0)\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        Tunnel_300.append(2.0)\n"
    )
    assert "double tunnel_300 = 0;" in src
    assert "tunnel_300 = 1.0;" in src
    assert "tunnel_300 = 2.0;" in src
    assert src.count("double tunnel_300") == 1  # 只提升一次
    assert "Tunnel_" not in src


def test_unresolved_count_keeps_append_visible():
    src = _gen(
        "def demo(x):\n"
        '    ForLoop_1=main_diagram.addForLoop(N=None,Label="L",size=(1,1),position=(0,0))\n'
        "    with ForLoop_1.diagram as diagram_2:\n"
        "        Tunnel_400.append(x)\n"
    )
    # 尺寸未知不生成数组，保持可见
    assert "tunnel_400[" not in src
    assert "Tunnel_400.append(x)" in src


def test_string_frames_to_strcmp_chain():
    src = _gen(
        "def demo(name):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=name,FrameNames=["idle","run"])\n'
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        s = 1\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        s = 2\n"
    )
    assert 'if (strcmp(name, "idle") == 0) {' in src
    assert '} else if (strcmp(name, "run") == 0) {' in src
    assert "TODO case on" not in src
    assert src.count("{") == src.count("}")


def test_integer_range_frames_emit_comparisons_not_strcmp():
    # LabVIEW 整数范围帧（..-2 / N / 3..）→ 整数比较，非 strcmp（NI Case Structure 语料发现）
    src = _gen(
        "def demo(k):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=k,FrameNames=["..-2","-1","1","3.."])\n'
        "    with CaseStructure_3.diagrams[0] as d0:\n        r = 1\n"
        "    with CaseStructure_3.diagrams[1] as d1:\n        r = 2\n"
        "    with CaseStructure_3.diagrams[2] as d2:\n        r = 3\n"
        "    with CaseStructure_3.diagrams[3] as d3:\n        r = 4\n"
    )
    assert "if (k <= -2) {" in src
    assert "} else if (k == -1) {" in src
    assert "} else if (k >= 3) {" in src
    assert "strcmp" not in src  # 整数选择器不得用 strcmp
    assert src.count("{") == src.count("}")


def test_int_multivalue_list_and_default_frames():
    # 真实 NI 语料：逗号多值列表 + 范围 + Default（引号感知解析 + OR 条件 + else）
    src = _gen(
        "def demo(k):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=k,FrameNames=[" ..-2 "," -1, 1, 3 "," 0, 2, 4..9 "," Default "])\n'
        "    with CaseStructure_3.diagrams[0] as d0:\n        r = 1\n"
        "    with CaseStructure_3.diagrams[1] as d1:\n        r = 2\n"
        "    with CaseStructure_3.diagrams[2] as d2:\n        r = 3\n"
        "    with CaseStructure_3.diagrams[3] as d3:\n        r = 9\n"
    )
    assert "if (k <= -2) {" in src
    assert "(k == -1 || k == 1 || k == 3)" in src
    assert "(k == 0 || k == 2 || (k >= 4 && k <= 9))" in src
    assert "} else {" in src  # Default → else
    assert "strcmp" not in src
    assert src.count("{") == src.count("}")


def test_bounded_range_frame():
    src = _gen(
        "def demo(k):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=k,FrameNames=["1..3","5"])\n'
        "    with CaseStructure_3.diagrams[0] as d0:\n        r = 1\n"
        "    with CaseStructure_3.diagrams[1] as d1:\n        r = 2\n"
    )
    assert "if ((k >= 1 && k <= 3)) {" in src
    assert "} else if (k == 5) {" in src


def test_string_frames_with_empty_frame_still_strcmp():
    # 含空帧 '' 的字符串 Case 不应落 TODO；空帧作字面空串匹配（NI Case Structure 语料发现）
    src = _gen(
        "def demo(sel):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=sel,FrameNames=["apple","lemon",""])\n'
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n        r = 1\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n        r = 2\n"
        "    with CaseStructure_3.diagrams[2] as diagram_6:\n        r = 3\n"
    )
    assert 'strcmp(sel, "apple")' in src
    assert 'strcmp(sel, "")' in src  # 空帧 → 字面空串匹配
    assert "TODO case on" not in src
    assert src.count("{") == src.count("}")


def test_string_frames_default_maps_to_else():
    src = _gen(
        "def demo(name):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=name,FrameNames=["on","Default"])\n'
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        s = 1\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        s = 9\n"
    )
    assert 'if (strcmp(name, "on") == 0) {' in src
    assert "} else {" in src
    assert "Default" not in src  # Default 帧不再作为字符串比较
    assert src.count("{") == src.count("}")


def test_string_frames_tunnel_lowered_in_strcmp_branches():
    """字符串帧改用 strcmp 链后，分支内隧道也正常降低（提升+标量写）。"""
    src = _gen(
        "def demo(name):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=name,FrameNames=["idle","run"])\n'
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        Tunnel_500.append(1.0)\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        Tunnel_500.append(2.0)\n"
    )
    assert "double tunnel_500 = 0;" in src  # 提升一次
    assert "tunnel_500 = 1.0;" in src
    assert "tunnel_500 = 2.0;" in src
    assert 'strcmp(name, "idle")' in src
    assert "Tunnel_500.append" not in src  # 无残留
    assert src.count("{") == src.count("}")


def test_unmatched_decl_stays_comment_not_invalid_c():
    """声明无配对with块（提取不完整）：不得发射含图API/关键字实参的非法C。"""
    src = _gen(
        "def f(n):\n"
        '    ForLoop_1=main_diagram.addForLoop(N=n,Label="L",size=(1,1),position=(0,0))\n'
        "    y = 1\n"
    )
    assert "double ForLoop_1" not in src
    assert "addForLoop" not in src or "/*" in [l.strip()[:2] for l in src.splitlines() if "addForLoop" in l][0]
    assert "double y = 1;" in src


def test_diagram_ref_stays_comment():
    src = _gen("def f(x):\n    y = diagram_2.someApi(x)\n")
    assert "double y = diagram_2" not in src
    assert any("diagram_2.someApi" in l and l.strip().startswith("/*") for l in src.splitlines())


def test_nested_case_inside_for():
    src = _gen(
        "def demo(n, flag):\n"
        '    ForLoop_1=main_diagram.addForLoop(N=n,Label="L",size=(1,1),position=(0,0))\n'
        "    with ForLoop_1.diagram as diagram_2:\n"
        "        CaseStructure_9=diagram_2.addCaseStructure(selector=flag,FrameNames=[False,True])\n"
        "        with CaseStructure_9.diagrams[0] as diagram_3:\n"
        "            v = 1\n"
        "        with CaseStructure_9.diagrams[1] as diagram_7:\n"
        "            v = 2\n"
    )
    assert "for (int i_forloop_1" in src
    assert "if (flag) {" in src
    assert src.index("for (") < src.index("if (flag)")
    assert src.count("{") == src.count("}")
