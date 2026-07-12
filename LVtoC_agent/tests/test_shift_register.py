"""移位寄存器（Shift Register）第一增量降级：init 提取 + tli/tro 读。

依据 `docs/移位寄存器状态建模设计.md`。第一增量只做初值与读端子，
`.tri` 写语义（跨迭代累加）推迟到第二增量（语料不足，不做猜测）。
"""

from lv_trans.codegen.viscript import translate_viscript_statements


def test_add_shift_register_init_extracts_value():
    """reg_N = <Loop>.addShiftRegister(init=X) → reg_N = X（循环前初始化）。"""
    out = translate_viscript_statements(
        "reg_63 = WhileLoop_146.addShiftRegister(init=ter_0047)", {}
    )
    assert out == ["reg_63 = ter_0047"]


def test_add_shift_register_init_no_spaces():
    """pseudo 常无 = 周围空格；仍须正确提取。"""
    out = translate_viscript_statements(
        "reg_5=ForLoop_1.addShiftRegister(init=0)", {}
    )
    assert out == ["reg_5 = 0"]


def test_tli_read_lowers_to_reg():
    """reg_N.tli（读上一轮）→ reg_N。"""
    out = translate_viscript_statements("ter_0045 = reg_63.tli", {})
    assert out == ["ter_0045 = reg_63"]


def test_tro_read_lowers_to_reg():
    """reg_N.tro（循环后最终值）→ reg_N。"""
    out = translate_viscript_statements("final = reg_63.tro", {})
    assert out == ["final = reg_63"]


def test_tri_write_alias_suppressed():
    """.tri 是写端子句柄，无可读值 → 抑制（不发射 `X = reg_N.tri`）。

    回归防护：增量-1 把 reg_N 降级为具体初值(如 0.0)后，若不抑制，
    `ter_X = reg_N.tri` 经 SSA 内联会变成 `0.0.tri` 非法 Python
    （NI Parallel For Loop Reduction 语料实测）。写回语义属增量-2。
    """
    assert translate_viscript_statements("ter_0044 = reg_63.tri", {}) == []
    # 不得泄漏任何 .tri 到输出
    out = translate_viscript_statements("ter_0058 = reg_86.tri", {})
    assert not any(".tri" in line for line in out)
