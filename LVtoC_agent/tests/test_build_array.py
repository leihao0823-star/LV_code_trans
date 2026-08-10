"""build_array concatenate semantics — flatten slices into 1D lists."""

from __future__ import annotations

from lv_trans.codegen.viscript import (
    is_scaffold_line,
    translate_viscript_statements,
)
from lv_trans.quality.pipeline import run_pipeline


def test_build_array_flattens_slice():
    line = "para_out=viarray.build_array(a,para[1:5],b)"
    out = translate_viscript_statements(line, {})
    assert out == ["para_out = [a, *para[1:5], b]"]


def test_build_array_scalars_unchanged():
    line = "xs=viarray.build_array(1,2,3)"
    out = translate_viscript_statements(line, {})
    assert out == ["xs = [1, 2, 3]"]


def test_build_array_list_literal_unpacked():
    line = "xs=viarray.build_array(0,[1,2],3)"
    out = translate_viscript_statements(line, {})
    assert out == ["xs = [0, *[1,2], 3]"]


def test_dfig_inverse_matrix_rows_are_algorithm_not_scaffold():
    line = (
        "ter_0565,ter_056E="
        "viarray.index_array(inverse_matrix,"
        "(0,None,ter_056E,1,None),(1,None))"
    )

    assert is_scaffold_line(line) is False
    assert translate_viscript_statements(line, {}) == [
        "ter_0565 = inverse_matrix[0]",
        "ter_056E = inverse_matrix[1]",
    ]


def test_array_subset_uses_start_plus_length():
    assert translate_viscript_statements(
        "ter_0256=viarray.array_subset(para,(1,5))",
        {},
    ) == ["ter_0256=para[1:1+5]"]


def test_replace_array_subset_1d_and_2d():
    # 1D element replacement
    out_1d = translate_viscript_statements(
        "ter_05DE=viarray.replace_array_subset(ctl_Original_1D_Array.t,(ctl_Element_Index.t),ctl_New_Element.t)",
        {},
    )
    assert out_1d == [
        "ter_05DE = [x for x in ctl_Original_1D_Array.t]",
        "ter_05DE[int(ctl_Element_Index.t)] = ctl_New_Element.t",
    ]

    # 2D element replacement
    out_2d_elem = translate_viscript_statements(
        "ter_07F2=viarray.replace_array_subset(ctl_Original_2D_Array.t,(ctl_Row_Index.t,ctl_Column_Index.t),ctl_New_Element.t)",
        {},
    )
    assert out_2d_elem == [
        "ter_07F2 = [row[:] for row in ctl_Original_2D_Array.t]",
        "ter_07F2[int(ctl_Row_Index.t)][int(ctl_Column_Index.t)] = ctl_New_Element.t",
    ]

    # 2D row replacement
    out_2d_row = translate_viscript_statements(
        "ter_0942=viarray.replace_array_subset(ctl_Original_2D_Array.t,(ctl_Row_Index.t,None),ctl_Original_1D_Array.t)",
        {},
    )
    assert out_2d_row == [
        "ter_0942 = [row[:] for row in ctl_Original_2D_Array.t]",
        "ter_0942[int(ctl_Row_Index.t)] = list(ctl_Original_1D_Array.t)",
    ]

    # 2D column replacement
    out_2d_col = translate_viscript_statements(
        "ter_0979=viarray.replace_array_subset(ctl_Original_2D_Array.t,(None,ctl_Column_Index.t),ctl_Original_1D_Array.t)",
        {},
    )
    assert out_2d_col == [
        "ter_0979 = [row[:] for row in ctl_Original_2D_Array.t]",
        "for r_idx in range(min(len(ter_0979), len(ctl_Original_1D_Array.t))):",
        "    ter_0979[r_idx][int(ctl_Column_Index.t)] = ctl_Original_1D_Array.t[r_idx]",
    ]


def test_dfig_output_has_no_ter_residual_and_flattens_subset():
    result = run_pipeline(
        [
            "ter_0565 = inverse_matrix[0]",
            "ter_056E = inverse_matrix[1]",
            "ter_0256 = para[1:1+5]",
            "ter_059A, ter_05A0 = ter_0565[0], ter_0565[1]",
            "ter_0580 = ter_056E[1]",
            (
                "para_out = [para[0], ter_0256, ter_059A, "
                "ter_05A0, ter_0580]"
            ),
            "return para_out",
        ]
    )
    source = "\n".join(result.lines)

    assert "ter_" not in source
    assert "*para[1:1+5]" in source
    assert "inverse_matrix[0]" in source
    assert "inverse_matrix[1]" in source
