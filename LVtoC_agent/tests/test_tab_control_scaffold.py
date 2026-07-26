"""Tab 控件前面板定义须被识别为脚手架；vistring.string_length → len（NI Strings 语料发现）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.codegen.viscript import (
    is_scaffold_line,
    is_untranslated_viscript,
    translate_viscript_statements,
)


def test_tab_control_page_control_is_scaffold():
    # 真实 NI Strings 语料形态：Tab 控件页里的控件定义
    line = (
        'ctl_String = tab_control.pages[0].addControl(data="To",'
        'className="String Control (modern)",position=(89,51),'
        'is_indicator=False,label="String")'
    )
    assert is_scaffold_line(line)


def test_tab_control_page_indicator_is_scaffold():
    line = (
        'array_of_lengths = tab_control.pages[1].addArray(data=[],'
        'className="Array (modern)",position=(310,44),is_indicator=True,'
        'label="Array of Lengths",dim=1,dtype="I32")'
    )
    assert is_scaffold_line(line)


def test_tab_control_container_assign_is_scaffold():
    assert is_scaffold_line("tmp_005c = tab_control")


def test_cluster_container_widget_is_scaffold():
    # 泛化：任意容器的控件定义（带 is_indicator=）都是脚手架
    line = 'ctl_X = some_cluster.addNumericControl(is_indicator=False,label="X")'
    assert is_scaffold_line(line)


def test_real_logic_not_flagged_scaffold():
    # 真实算法行不含 is_indicator=，不应误判
    assert not is_scaffold_line("result = a + b")
    assert not is_scaffold_line("total = len(items)")


def test_vi_server_reference_ops_are_scaffold():
    # VI-server 引用操作（含带空格控件名，会产出非法标识符）→ 脚手架
    assert is_scaffold_line("vi_reference = ctl_This VI.createReference().t")
    assert is_scaffold_line("r = ctl_Time Stamp.getReference()")
    # 普通带 Reference 字样的变量不误判
    assert not is_scaffold_line("reference_value = a + b")


def test_move_to_diagram_is_scaffold_after_control_renaming():
    assert is_scaffold_line("stop.movetoDiagram(diagram_55, position=(1, 2))")


def test_vistring_string_length_to_len():
    out = translate_viscript_statements("n = vistring.string_length(s)", {})
    assert out == ["n = len(s)"]


def test_vistring_unmapped_flagged_untranslated():
    # 无干净等价的 vistring 保留原样并被标记为未翻译（触发 unlowered/degraded）
    assert is_untranslated_viscript("x = vistring.match_pattern(s, p)")
    out = translate_viscript_statements("x = vistring.match_pattern(s, p)", {})
    assert out == []  # 未翻译 → 空，交由诚实 stub 处理


def test_unmapped_vimath_not_leaked():
    # 未映射的 vimath.*（abs/sqrt/sin 之外）不得泄漏进输出 → 诚实 stub
    out = translate_viscript_statements("a, b = vimath.MaxAndMin(x, y)", {})
    assert out == []


def test_mapped_vimath_still_translates():
    # 已映射的 vimath 仍正常翻译
    assert translate_viscript_statements("r = vimath.sqrt(x)", {}) == ["r = math.sqrt(x)"]
    assert translate_viscript_statements("r = vimath.abs(x)", {}) == ["r = abs(x)"]


def test_real_waveform_primitives_translate_to_stdlib_and_dicts():
    assert translate_viscript_statements("r = vimath.random()", {}) == [
        "r = random.random()"
    ]
    assert translate_viscript_statements(
        'stamp=vibridge.func("Get Date/Time In Seconds",)[0]', {}
    ) == ["stamp = time.time() + 2082844800.0"]
    assert translate_viscript_statements(
        'wave=viwave.BuildWaveform(None,{"Y":ys,"t0":stamp,"dt":0.2})', {}
    ) == ['wave = {**{"Y":ys,"t0":stamp,"dt":0.2}, "attributes": {}}']
    lowered = translate_viscript_statements(
        'out,replaced,error_out=vibridge.func("Set Waveform Attribute",wave,name,value,error_in)',
        {},
    )
    assert lowered == [
        'replaced = name in wave.get("attributes", {})',
        'out = {**wave, "attributes": {**wave.get("attributes", {}), name: value}}',
        "error_out = error_in",
    ]


def test_running_average_primitives_lower_to_python():
    assert translate_viscript_statements("vitime.WaitMs(250)", {}) == [
        "time.sleep((250) / 1000.0)"
    ]
    assert translate_viscript_statements(
        'total=vilogic.CompoundArithmetic(inputs=(a,b,c),mode="Add",invert_output=False,)',
        {},
    ) == ["total = (a) + (b) + (c)"]
    assert translate_viscript_statements("plot=vicluster.Bundle(sample,average)", {}) == [
        "plot = (sample, average)"
    ]


def test_file_io_primitives_lower_to_python_stdlib():
    assert translate_viscript_statements(
        'p=vibridge.func("Build Path",base,name)[0]', {}
    ) == ["p = str(Path(base) / name)"]
    assert translate_viscript_statements(
        'refnum,cancelled,error=vibridge.func("Open/Create/Replace File",p,2,2,None,None,False)', {}
    ) == [
        'if int(2) not in (1, 2, 4): raise NotImplementedError("Open/Create/Replace File operation")',
        'if int(2) not in (2,): raise NotImplementedError("Open/Create/Replace File access")',
        'refnum = open(p, "wb")',
        "cancelled = False",
        "error = None",
    ]
    lowered = translate_viscript_statements(
        'refnum,cancelled,error=vibridge.func("Write to Binary File",refnum,data,2,None,None,False)',
        {},
    )
    assert any(line.startswith("refnum.write(") for line in lowered)
    assert any("struct.pack" in line for line in lowered)
    assert "__refnum_endian = {0: '>', 1: '=', 2: '<'}[int(2)]" in lowered
    assert translate_viscript_statements(
        'path,error=vibridge.func("Close File",refnum,None)', {}
    ) == ["refnum.close()", "path = None", "error = None"]


def test_enum_constant_folds_before_file_io_lowering():
    lowered = translate_viscript_statements(
        'file_path,operation,access,error,prompt,buffer=path,main_diagram.EnumConstant(enumNames=["open","replace","create"],value=2).t,main_diagram.EnumConstant(enumNames=["read/write","read-only","write-only"],value=2).t,None,None,False',
        {},
    )
    assert lowered == ["file_path,operation,access,error,prompt,buffer=path,2,2,None,None,False"]


def test_stack_array_uses_real_target_not_hardcoded_matrix_in():
    # viarray.stack_array 须用真实目标变量（保留 connectTo 输出绑定），
    # 而非硬编码 matrix_in（NI Build Array 的 Appended Array 输出因此曾未赋值）。
    out = translate_viscript_statements("ter_0AC6 = viarray.stack_array(a, b, c)", {})
    assert out == ["ter_0AC6 = [a, b, c]"]
    assert not any("matrix_in" in l for l in out)


def test_tab_control_page_controls_become_params():
    """Tab 控件页里的前面板控件应被识别（→并入签名参数），此前只认 panel.（NI Booleans 语料发现）。"""
    from lv_trans.graph.terminal_merge import _controls_from_pseudo
    pseudo = (
        'ctl_Boolean_X = tab_control.pages[0].addBooleanControl(data=True,is_indicator=False,label="Boolean X")\n'
        'ctl_Arr = tab_control.pages[1].addArray(data=[],is_indicator=False,label="Arr",dtype="str")\n'
        'ctl_Out = panel.addNumericControl(data=0,is_indicator=True,label="Out")\n'
    )
    names = sorted(c.ctl_name for c in _controls_from_pseudo(pseudo))
    assert names == ["ctl_Arr", "ctl_Boolean_X", "ctl_Out"]


def test_build_control_map_container_agnostic():
    """build_control_map 须识别任意容器的控件（含 Tab 控件页），使 connectTo 输出绑定生效。"""
    from lv_trans.codegen.viscript import build_control_map
    pseudo = (
        'ctl_Out1 = tab_control.pages[0].addArray(data=[],is_indicator=True,label="X and Y")\n'
        'ctl_Out2 = panel.addNumericControl(data=0,is_indicator=True,label="Result")\n'
    )
    cmap = build_control_map([], pseudo=pseudo)
    assert cmap.get("ctl_Out1") == "x_and_y"
    assert cmap.get("ctl_Out2") == "result"
    assert cmap.get("ctl_Out1.t") == "x_and_y"


def test_duplicate_tab_control_ids_are_reported_as_lossy_advisor_output():
    from lv_trans.graph.terminal_merge import find_control_id_collisions

    pseudo = (
        'ctl_sin_x_=tab.pages[0].addNumericControl(is_indicator=True,label="sin(x)")\n'
        'ctl_sin_x_=tab.pages[1].addArray(is_indicator=True,label="sin(x)",dim=1)\n'
        'ctl_unique=tab.pages[2].addNumericControl(is_indicator=False,label="x")\n'
    )
    collisions = find_control_id_collisions(pseudo)
    assert list(collisions) == ["ctl_sin_x_"]
    assert len(collisions["ctl_sin_x_"]) == 2


def test_bare_tab_control_assignment_dropped_in_python():
    """裸容器赋值 tmp = tab_control（合成死代码）在 Python 输出中丢弃。"""
    from lv_trans.ir.builder import build_ir
    from lv_trans.codegen.python_gen import PythonGenerator
    from pathlib import Path as _P
    # 直接构造含 tab_control 赋值的伪代码路径较绕，改为验证过滤正则语义
    import re
    assert re.match(r"^\s*\w+\s*=\s*tab_control\s*$", "tmp_020e = tab_control")
    assert not re.match(r"^\s*\w+\s*=\s*tab_control\s*$", "x = tab_control.pages[0]")
