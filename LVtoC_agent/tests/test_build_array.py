"""build_array concatenate semantics — flatten slices into 1D lists."""

from __future__ import annotations

from lv_trans.codegen.viscript import translate_viscript_statements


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
