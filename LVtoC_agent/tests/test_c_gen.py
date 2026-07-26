"""M4 C后端：返回类型推断、块结构重建、Python→C表达式翻译。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.codegen.c_gen import CGenerator, py_expr_to_c
from lv_trans.ir.builder import build_ir


PSEUDO = """\
def demo(x, n):
    y = 0
    if x > 0 and True:
        y = x ** 2
    for i in range(n):
        y = y + i
    while y > 100:
        y = y - 1
    return y
"""


def _gen(pseudo: str = PSEUDO):
    module = build_ir(Path("D:/proj/Demo.vi"), pseudo, "")
    return CGenerator().generate(module, [])


# ---------- py_expr_to_c ----------

def test_expr_keywords():
    assert py_expr_to_c("a and not b or True") == "a && !b || true"
    assert py_expr_to_c("x is None") == "x is NULL"  # is 保留原样，NULL 已翻


def test_expr_power():
    assert py_expr_to_c("x ** 2") == "pow(x, 2)"
    assert py_expr_to_c("(a + b) ** n") == "pow((a + b), n)"


def test_expr_word_boundary_safe():
    # 变量名包含 and/or/not 子串时不受影响
    assert py_expr_to_c("android + sandbox") == "android + sandbox"
    assert py_expr_to_c("Trueish") == "Trueish"


# ---------- CGenerator ----------

def test_return_type_inferred_not_void():
    header, source = _gen()
    assert "double Demo(" in header
    assert "double Demo(" in source
    assert "void Demo(" not in header


def test_void_when_no_return():
    header, source = _gen("def go(x):\n    y = x\n")
    assert "void Demo(" in header
    assert "return" not in source


def test_control_flow_blocks():
    _, source = _gen()
    assert "if (x > 0 && true) {" in source
    assert "for (int i = 0; i < n; i++) {" in source
    assert "while (y > 100) {" in source
    assert source.count("{") == source.count("}")


def test_power_translated_in_body():
    _, source = _gen()
    assert "pow(x, 2)" in source
    assert "**" not in source


def test_first_assign_declares_variable():
    _, source = _gen()
    assert "double y = 0;" in source
    # 再次赋值不重复声明
    assert source.count("double y") == 1


def test_params_not_redeclared():
    _, source = _gen("def f(x):\n    x = x + 1\n    return x\n")
    assert "double x = x" not in source
    assert "x = x + 1;" in source


def test_range_two_and_three_args():
    _, source = _gen("def f(n):\n    for k in range(2, n):\n        n = n + k\n")
    assert "for (int k = 2; k < n; k++) {" in source
    _, source3 = _gen("def f(n):\n    for k in range(0, n, 2):\n        n = n + k\n")
    assert "for (int k = 0; k < n; k += 2) {" in source3


def test_math_header_included():
    header, _ = _gen()
    assert "#include <math.h>" in header


def test_vistring_string_length_maps_to_strlen():
    assert py_expr_to_c("vistring.string_length(Content_Out)") == "strlen(Content_Out)"
    assert py_expr_to_c("vistring.string_length(s)") == "strlen(s)"
    # 其余 vistring 无安全C等价，保持可见（不生成非法C）
    assert "vistring.match_pattern" in py_expr_to_c("vistring.match_pattern(s, p)")


def test_math_functions_mapped_to_c():
    # 真实转换产物（starsim IR）中的表达式形态；ctl_X.t 端子取值剥离 .t
    assert py_expr_to_c("vimath.abs(ctl_Phase_shift.t)") == "fabs(ctl_Phase_shift)"
    assert py_expr_to_c("vimath.sin(ter_00C5)") == "sin(ter_00C5)"
    assert py_expr_to_c("math.atan2(y, x)") == "atan2(y, x)"
    assert py_expr_to_c("math.min(a, b) + math.max(c, d)") == "fmin(a, b) + fmax(c, d)"
    assert py_expr_to_c("abs(x)") == "fabs(x)"


def test_math_constants_and_unknown_kept():
    assert py_expr_to_c("2 * math.pi * f") == "2 * M_PI * f"
    # 未知函数保留原样，不静默生成错误C
    assert py_expr_to_c("vimath.reciprocal(x)") == "vimath.reciprocal(x)"
    # fabs 等已是C名称的不受 abs( 替换误伤
    assert py_expr_to_c("fabs(x)") == "fabs(x)"


def test_m_pi_guard_in_header():
    header, _ = _gen()
    assert "#ifndef M_PI" in header


def test_vilogic_select_to_ternary():
    assert (
        py_expr_to_c("vilogic.Select(ctl_s2delta_.t, ter_012B, 1.000000)")
        == "((ctl_s2delta_) ? (ter_012B) : (1.000000))"
    )
    # 嵌套/复杂参数不强行翻译，保留可见
    assert "vilogic.Select" in py_expr_to_c("vilogic.Select(f(a, b), x, y)")


def test_viarray_index_array_mapped():
    # 真实语料形态：尾随 None 是未接线端子
    assert py_expr_to_c("viarray.index_array(ter_194F,3,None)") == "ter_194F[3]"
    assert py_expr_to_c("viarray.index_array(arr, i)") == "arr[i]"
    # 索引未接线（None）不强行翻译
    assert "index_array" in py_expr_to_c("viarray.index_array(a,None,None)")


def test_vilogic_bool01_mapped():
    assert py_expr_to_c("vilogic.BoolTo_0_1(flag)") == "((flag) ? 1 : 0)"


def test_assign_build_array_declares_c_array():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.ASSIGN,
        attrs={"target": "ter_0054", "value": "viarray.build_array(ter_0063,ter_0037)"},
    )
    lines = _emit(node)
    assert lines == ["    double ter_0054[] = {ter_0063,ter_0037};"]


def test_assign_unmapped_viapi_stays_comment():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.ASSIGN,
        attrs={"target": "n", "value": "viarray.array_size(arr)"},
    )
    lines = _emit(node)
    assert lines == ["    /* n = viarray.array_size(arr) */"]


def test_named_unbundle_multi_target():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    # 真实语料行（MachineCluster）
    node = TypedIrNode(
        IrNodeKind.RAW,
        attrs={
            "text": (
                'ter_2176,ter_21B6=vicluster.NamedUnbundle('
                'ctl_MachineCluster.t,["MachineType","Num Of Val"])'
            )
        },
    )
    lines = _emit(node)
    assert lines == [
        "    double ter_2176 = ctl_MachineCluster.MachineType;",
        "    double ter_21B6 = ctl_MachineCluster.Num_Of_Val;",  # 空格字段名净化，.t 剥离
    ]


def test_named_bundle_field_assigns():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.RAW,
        attrs={"text": 'ter_0D47=vicluster.NamedBundle(Constant_ter_0C75,{"A":ter_0AE2})'},
    )
    lines = _emit(node)
    assert "    ter_0D47 = Constant_ter_0C75;" in lines
    assert "    ter_0D47.A = ter_0AE2;" in lines


def test_named_unbundle_count_mismatch_stays_comment():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.RAW,
        attrs={"text": 'a,b,c=vicluster.NamedUnbundle(src,["OnlyOne"])'},
        source_line='a,b,c=vicluster.NamedUnbundle(src,["OnlyOne"])',
    )
    lines = _emit(node)
    assert lines == ['    /* a,b,c=vicluster.NamedUnbundle(src,["OnlyOne"]) */']


def test_assign_node_named_unbundle_single_target():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.ASSIGN,
        attrs={"target": "ter_0063", "value": 'vicluster.NamedUnbundle(ctl_In.t,["Kp"])'},
    )
    lines = _emit(node)
    assert lines == ["    double ter_0063 = ctl_In.Kp;"]


def test_subvi_call_resolved_and_unresolved():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    resolved = TypedIrNode(
        IrNodeKind.CALL,
        attrs={"call_kind": "subvi", "callee_fn": "get_dbl", "resolved": True, "args": "arr, key"},
    )
    assert _emit(resolved) == ["    get_dbl(arr, key);"]

    # 真实语料形态：未解析子VI不能崩溃（此前 KeyError 'callee'）
    unresolved = TypedIrNode(
        IrNodeKind.CALL,
        attrs={
            "call_kind": "subvi",
            "subvi_path": "D:\\lib\\StarSim_File_GetDBL.vi",
            "callee_fn": "",
            "resolved": False,
            "args": "NameValueArr",
        },
    )
    lines = _emit(unresolved)
    assert lines == ["    /* unresolved subvi call: StarSim_File_GetDBL(NameValueArr) */"]


def test_raw_assign_lowered_to_c():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.RAW,
        attrs={"text": "ter_015C=vilogic.Select(ctl_s2delta_.t,ter_012B,1.000000)"},
    )
    lines = _emit(node)
    assert lines == [
        "    double ter_015C = ((ctl_s2delta_) ? (ter_012B) : (1.000000));"
    ]


def test_raw_without_c_equivalent_stays_comment():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.RAW,
        attrs={"text": "arr = viarray.BuildArray(a, b)"},
        source_line="arr = viarray.BuildArray(a, b)",
    )
    lines = _emit(node)
    assert lines == ["    /* arr = viarray.BuildArray(a, b) */"]


def test_scaffold_lines_filtered_from_c_body():
    pseudo = (
        "def demo(x):\n"
        '    ctl_btn = panel.addControl(data=True,className="Push Button",label="go")\n'
        "    y = x + 1\n"
        "    return y\n"
    )
    _, source = _gen(pseudo)
    assert "addControl" not in source
    assert "y = x + 1" in source.replace("double y = x + 1;", "y = x + 1")


# ---------- cluster / array 节点 ----------

def _emit(node):
    from lv_trans.ir.nodes import IrModule as _M  # noqa: F401
    gen = CGenerator()
    return gen._emit_node_c(node, "    ", set())


def test_cluster_unbundle_emits_field_access():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.CLUSTER_UNBUNDLE,
        attrs={"source": "cfg", "fields": ["kp", "ki"], "targets": ["kp", "ki"]},
    )
    lines = _emit(node)
    assert lines == ["    double kp = cfg.kp;", "    double ki = cfg.ki;"]


def test_cluster_build_emits_field_assigns():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.CLUSTER_BUILD,
        attrs={"base": "old", "fields": {"kp": "1.5", "en": "True"}, "targets": ["out"]},
    )
    lines = _emit(node)
    assert "    out = old;" in lines
    assert "    out.kp = 1.5;" in lines
    assert "    out.en = true;" in lines


def test_array_build_literal_declares_c_array():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.ARRAY_BUILD,
        attrs={"target": "gains", "value": "[1.0, 2.0, x]"},
    )
    lines = _emit(node)
    assert lines == ["    double gains[] = {1.0, 2.0, x};"]


def test_array_index_emits_assignment():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.ARRAY_INDEX,
        attrs={"target": "v", "value": "gains[0]"},
    )
    lines = _emit(node)
    assert lines == ["    double v = gains[0];"]


def test_cluster_fallback_to_comment_when_attrs_incomplete():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.CLUSTER_UNBUNDLE,
        attrs={"source": "cfg", "fields": ["a", "b"], "targets": ["x"]},  # 数量不匹配
        source_line="x = unbundle(cfg)",
    )
    lines = _emit(node)
    assert lines == ["    /* x = unbundle(cfg) */"]


def test_shift_register_refs_commented_not_leaked():
    """移位寄存器/循环对象引用无C等价，须注释而非泄漏非法C（NI Shift Registers 语料发现）。"""
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode
    # WhileLoop_N.addShiftRegister(init=...) 含 Python 关键字参数，非法C
    n1 = TypedIrNode(IrNodeKind.ASSIGN,
                     attrs={"target": "reg_63", "value": "WhileLoop_146.addShiftRegister(init=ter_0047)"})
    assert _emit(n1) == ["    /* reg_63 = WhileLoop_146.addShiftRegister(init=ter_0047) */"]
    # reg_N.tri/.tro 对标量做成员访问，非法
    n2 = TypedIrNode(IrNodeKind.ASSIGN, attrs={"target": "ter_0044", "value": "reg_63.tri"})
    assert _emit(n2)[0].strip().startswith("/*")


def test_running_average_expressions_lower_to_c():
    from lv_trans.codegen.c_gen import py_expr_to_c

    assert py_expr_to_c("vimath.random()") == "((double)rand() / (double)RAND_MAX)"
    assert py_expr_to_c(
        'vilogic.CompoundArithmetic(inputs=(a,b,c),mode="Add",invert_output=False,)'
    ) == "((a) + (b) + (c))"
    assert py_expr_to_c(
        'vilogic.CompoundArithmetic(inputs=(a,b),mode="And",invert_output=True,)'
    ) == "(!((a) && (b)))"
