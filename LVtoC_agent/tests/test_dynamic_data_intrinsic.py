"""Evidence-backed lowering for Advisor's synthetic DDT-to-Array node."""

from __future__ import annotations

import math
import struct
from pathlib import Path

from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.ir.ast_builder import build_ir_from_enriched
from lv_trans.ir.nodes import IrNodeKind, TypedIrNode
from lv_trans.ir.types import LvTypeKind
from lv_trans.parser.pseudocode_parser import PseudocodeParser
from lv_trans.sdk import SDKLibrary
from lv_trans.semantic.enrich import EnrichedVI_AST


def _module_from(pseudo: str):
    vi = Path(r"D:\examples\Write Binary File.vi")
    ast = PseudocodeParser().parse(vi, pseudo)
    return build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        vi,
        "",
        SDKLibrary(),
        pseudo=pseudo,
    )


def test_synthetic_dynamic_data_conversion_becomes_typed_intrinsic():
    module = _module_from(
        'Dynamic_Data_Type=signal\n'
        'Array=vibridge.subvi(BASE_PATH+r"\\examples\\Write Binary File.vi\\2",'
        "Dynamic_Data_Type)[0]\n"
    )
    intrinsic = next(node for node in module.body if node.kind == IrNodeKind.INTRINSIC)

    assert intrinsic.attrs["op"] == "dynamic_data_to_1d_dbl_array"
    assert intrinsic.attrs["input"] == "Dynamic_Data_Type"
    assert intrinsic.attrs["target"] == "Array"
    assert intrinsic.result_type.kind == LvTypeKind.ARRAY
    assert intrinsic.result_type.element_type.kind == LvTypeKind.DBL


def test_numeric_synthetic_subvi_without_wire_evidence_stays_unresolved():
    module = _module_from(
        'result=vibridge.subvi(BASE_PATH+r"\\examples\\Write Binary File.vi\\2",'
        "other_input)[0]\n"
    )
    call = next(node for node in module.body if node.kind == IrNodeKind.CALL)
    assert call.attrs["call_kind"] == "subvi"
    assert call.attrs["resolved"] is False


def test_dynamic_data_intrinsic_accepts_sequence_and_waveform_dict():
    node = TypedIrNode(
        kind=IrNodeKind.INTRINSIC,
        attrs={
            "op": "dynamic_data_to_1d_dbl_array",
            "input": "dynamic",
            "target": "array",
        },
    )
    lines = PythonGenerator._lower_intrinsic(node)
    namespace = {}
    exec(
        "def convert(dynamic):\n"
        + "\n".join(f"    {line}" for line in lines)
        + "\n    return array\n",
        namespace,
    )

    assert namespace["convert"]((1, 2.5)) == [1.0, 2.5]
    assert namespace["convert"]({"Y": [3, 4]}) == [3.0, 4.0]


def test_write_binary_real_advisor_pattern_executes_end_to_end(
    tmp_path,
    monkeypatch,
):
    pseudo = r'''
ctl_Data_Written_to_File=panel.addWaveformGraph(is_indicator=True,label="Data Written to File")
App_Default_Data_Directory=vibridge.subvi(BASE_PATH+r"\vi.lib\Utility\file.llb\Dflt Data Dir.vi",)[0]
Offset=None
Reset_Signal=None
Frequency=None
Amplitude=None
Phase=None
error_in__no_error_=None
Sine,error_out=vibridge.subvi(BASE_PATH+r"\examples\File IO\Binary\Simple Binary\Write Binary File.vi\0",Offset,Reset_Signal,Frequency,Amplitude,Phase,error_in__no_error_)
Dynamic_Data_Type=Sine
Array=vibridge.subvi(BASE_PATH+r"\examples\File IO\Binary\Simple Binary\Write Binary File.vi\2",Dynamic_Data_Type)[0]
base_path,name_or_relative_path=App_Default_Data_Directory,r"Example Binary File.dat"
appended_path=vibridge.func("Build Path",base_path,name_or_relative_path)[0]
deleted_path,cancelled,error_out=vibridge.func("Delete",appended_path,None,None,None,None)
refnum_out,cancelled,error_out=vibridge.func("Open/Create/Replace File",deleted_path,2,2,None,None,None)
refnum_out,cancelled,error_out=vibridge.func("Write to Binary File",refnum_out,Array,2,error_out,None,False)
path,error_out=vibridge.func("Close File",refnum_out,error_out)
error_,code_out,source_out,error_out,message=vibridge.subvi(BASE_PATH+r"\vi.lib\Utility\error.llb\Simple Error Handler.vi",None,None,None,error_out)
Array.connectTo(ctl_Data_Written_to_File.t)
'''
    module = _module_from(pseudo)
    source, _ = PythonGenerator().generate(module, [])
    compile(source, "<WriteBinaryFile>", "exec")
    assert "UNLOWERED" not in source
    assert "import math" in source
    assert "import struct" in source
    assert "import os" in source

    monkeypatch.setenv("LV_TRANS_DATA_DIR", str(tmp_path))
    namespace = {}
    exec(source, namespace)
    values = namespace["WriteBinaryFile"]().run()

    assert len(values) == 100
    expected = [
        6000.0 * math.sin(2.0 * math.pi * index / 100.0)
        for index in range(100)
    ]
    assert max(abs(actual - reference) for actual, reference in zip(values, expected)) < 1e-9
    payload = (tmp_path / "Example Binary File.dat").read_bytes()
    assert len(payload) == 800
    assert struct.unpack("<100d", payload) == tuple(values)
