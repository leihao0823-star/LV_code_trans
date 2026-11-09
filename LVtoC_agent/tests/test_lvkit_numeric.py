"""Offline regression of the experimental rules against native numeric values."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from lv_trans.experimental import numeric_semantics as num
from lv_trans.experimental.lvkit_numeric_codegen import (
    SavedNumericTypes,
    narrow_assignments,
    numeric_generation,
)

pytestmark = pytest.mark.unit

NATIVE = json.loads((Path(__file__).parent / "fixtures" /
                     "lvkit_numeric_native.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("row", NATIVE["cases"])
def test_saved_numeric_paths_against_native_values(row):
    """Compose only the saved numeric path; full VI emission is tested live."""
    value, native, module = row["input"], row["native"], row["module"]
    if module.endswith("zpulse"):
        fixed = num.fixed_value(num.sgl(value / 180), 24, 1, True, "floor", "saturate")
        bits = num.number_to_bools(2, 8) + num.number_to_bools(
            num.fixed_bits(fixed, 24, 1, True), 24)
        assert [num.bools_to_number(bits, 32, True)] == native["array"]
        assert num.fixed_value(fixed, 32, 1, True, "nearest_even", "saturate") == native["z_pulse_start_angle"]
    elif module.endswith("dgree_to_1"):
        divided = (value - 360 if value >= 180 else value) / 180
        assert num.fixed_value(divided, 16, 1, True, "nearest_even", "saturate") == native["output_11"]
    elif module.endswith("hall_theta"):
        # The native UVW is an oracle for bit packing, not a test of Hall's selector.
        high = num.fixed_bits(value, 16, 1, True)
        packed = num.join_numbers(high, native["uvw"], 16)
        assert [num.integer_bits_value(packed, 32, True)] == native["array"]
    else:
        for label in ("limit_max", "limit_min"):
            quotient = num.sgl(value[label] / value["scale"])
            added = num.sgl(quotient + 10)
            assert num.sgl(3276.75 * added) == native[label + "_out"]


def test_sgl_narrows_at_producer_before_dbl_multiply():
    body = ast.parse("q = x / scale\na = q + 10\nresult = 3276.75 * a").body
    body = narrow_assignments(body, {"q": "_num.sgl()", "a": "_num.sgl()"})
    tree = ast.fix_missing_locations(ast.Module(body=body, type_ignores=[]))
    namespace = {"_num": num, "x": -16.0, "scale": 1.600000023841858}
    exec(compile(tree, "<numeric regression>", "exec"), namespace)
    assert namespace["result"] == 0.0
    assert 3276.75 * (-16.0 / namespace["scale"] + 10) != 0.0


def test_sgl_divide_before_fixed_point_retains_negative_boundary():
    body = narrow_assignments(ast.parse("q = x / 180").body, {
        "q": "_num.fixed_value(_num.sgl(__numeric_input__), 24, 1, True, 'floor', 'saturate')"})
    tree = ast.fix_missing_locations(ast.Module(body=body, type_ignores=[]))
    namespace = {"_num": num, "x": -179.99899291992188}
    exec(compile(tree, "<numeric regression>", "exec"), namespace)
    assert num.fixed_bits(namespace["q"], 24, 1, True) == -8388561


def test_scalar_replacements_continue_and_out_of_bounds_do_not_extend():
    source = [0, 0, 0, 0]
    assert num.replace_scalars_1d(source, [(1, 4), (None, 5), (8, 9), (None, 7)]) == [0, 4, 5, 0]
    assert num.replace_scalars_1d(source, [(None, 1), (None, 2), (None, 3)]) == [1, 2, 3, 0]
    assert source == [0, 0, 0, 0]


def test_bit_width_is_declared_and_high_word_is_first():
    assert num.join_numbers(-1, 0, 16) == 0xFFFF0000
    assert num.number_to_bools(-1, 24) == [True] * 24
    assert num.bools_to_number([True] * 40, 32, True) == -1
    assert num.bools_to_number([False] * 32 + [True], 32, False) == 0


@pytest.mark.parametrize("rounding,expected", [("floor", -1), ("nearest_even", 0)])
def test_negative_half_lsb_modes_differ(rounding, expected):
    assert num.fixed_raw(-0.5 / 32768, 16, 1, True, rounding, "saturate") == expected


@pytest.mark.parametrize("value,width,mode,overflow", [
    (float("nan"), 16, "floor", "saturate"),
    (float("inf"), 16, "floor", "saturate"),
    (1, 64, "floor", "saturate"),
    (1, 16, "unknown", "saturate"),
    (1, 16, "floor", "unknown"),
])
def test_unqualified_numeric_inputs_fail_explicitly(value, width, mode, overflow):
    with pytest.raises(ValueError):
        num.fixed_raw(value, width, 1, True, mode, overflow)


@pytest.mark.parametrize("value", [0.1, 1.0])
def test_fixed_bit_cast_requires_representable_value(value):
    with pytest.raises(ValueError):
        num.fixed_bits(value, 16, 1, True)


def test_saved_type_slice_quantizers_and_signed_constants(tmp_path):
    main = tmp_path / "main.xml"
    diagram = tmp_path / "diagram.xml"
    main.write_text('''<RSRC><DTHP><Section><TypeDescSlice IndexShift="20"/></Section></DTHP>
<VCTP><Section><TypeDesc Type="Boolean"/><TypeDesc Type="FixedPoint"
DataVersion="1" DataEncoding="1" Field1E="16" Field20="1"/>
<TopLevel><TypeDesc Index="22" FlatTypeID="1"/></TopLevel></Section></VCTP></RSRC>''', encoding="utf-8")
    text = '''<heap><SL__term class="term" uid="119"><dco><typeDesc>TypeID(3)</typeDesc>
<quantize>131</quantize><overflow>130</overflow><ConstValue>FFFFFFFFFFFF8000</ConstValue>
</dco></SL__term></heap>'''
    diagram.write_text(text, encoding="utf-8")
    saved = SavedNumericTypes.read(main, diagram)
    assert saved.fixed == {"119": (16, 1, True)}
    assert saved.quantizers == {"119": ("nearest_even", "saturate")}
    assert saved.constants == {"119": -1.0}
    diagram.write_text(text.replace("131", "132"), encoding="utf-8")
    with pytest.raises(ValueError, match="Unqualified saved quantization"):
        SavedNumericTypes.read(main, diagram)


def test_generator_hooks_restore_after_exception_and_reject_missing_evidence(monkeypatch):
    """Exercise the opt-in adapter's boundary without installing optional lvkit."""
    import importlib.metadata
    import sys

    original = lambda node, ctx: None
    constant = lambda ctx, value: "0"
    context_type = type("CodeGenContext", (), {"constant_expression": constant})
    primitive = SimpleNamespace(generate=original)
    nodes = SimpleNamespace(primitive=primitive, compound=SimpleNamespace(),
                            _PRIM_CODEGEN={"aReplace": original})
    for name, value in {
        "lvkit": SimpleNamespace(),
        "lvkit.codegen": SimpleNamespace(nodes=nodes),
        "lvkit.codegen.nodes": nodes,
        "lvkit.codegen.context": SimpleNamespace(CodeGenContext=context_type),
        "lvkit.codegen.fragment": SimpleNamespace(CodeFragment=SimpleNamespace),
    }.items():
        monkeypatch.setitem(sys.modules, name, value)
    monkeypatch.setattr(importlib.metadata, "version", lambda package: "0.8.12")
    node = SimpleNamespace(prim_id=5561, terminals=[
        SimpleNamespace(id="vi::in", direction="input", index=0),
        SimpleNamespace(id="vi::out", direction="output", index=2)])
    with pytest.raises(ValueError, match="lacks saved quantization evidence"):
        with numeric_generation(SavedNumericTypes()):
            with pytest.raises(RuntimeError, match="exclusive worker"):
                with numeric_generation(SavedNumericTypes()):
                    pass
            primitive.generate(node, SimpleNamespace(resolve=lambda key: "x"))
    assert primitive.generate is original
    assert context_type.constant_expression is constant
    assert nodes._PRIM_CODEGEN["aReplace"] is original
    monkeypatch.setattr(importlib.metadata, "version", lambda package: "0.9.0")
    with pytest.raises(ValueError, match="only for lvkit 0.8.12"):
        with numeric_generation(SavedNumericTypes()):
            pass
