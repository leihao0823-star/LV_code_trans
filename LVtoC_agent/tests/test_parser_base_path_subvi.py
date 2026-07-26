"""Regression coverage for vi_advisor's BASE_PATH+r'...' subVI form."""

from __future__ import annotations

from pathlib import Path

from lv_trans.ir.ast_builder import build_ir_from_enriched
from lv_trans.parser.pseudocode_parser import PseudocodeParser
from lv_trans.pipeline.subvi_cache import infer_signature_from_call
from lv_trans.sdk import SDKLibrary
from lv_trans.semantic.enrich import EnrichedVI_AST


def test_base_path_subvi_is_recorded_and_arguments_are_parsed():
    pseudo = '''\
BASE_PATH=vipath.getLabVIEWPath() #BASE_PATH: C:\\Program Files (x86)\\National Instruments\\LabVIEW 2020
result,error_out=vibridge.subvi(BASE_PATH+r"\\vi.lib\\Waveform\\WDTOps.llb\\Normalize Waveform.vi",wave,error_in)
'''
    ast = PseudocodeParser().parse(Path("D:/examples/Caller.vi"), pseudo)

    expected = (
        r"C:\Program Files (x86)\National Instruments\LabVIEW 2020"
        r"\vi.lib\Waveform\WDTOps.llb\Normalize Waveform.vi"
    )
    assert ast.subvi_dependencies == [expected]
    op = next(op for op in ast.operations if op.attrs.get("callee_path"))
    assert op.attrs["callee_path"] == expected

    signature = infer_signature_from_call(expected, op.result_vars, op.source_line)
    assert [p.name for p in signature.params] == ["wave", "error_in"]

    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        Path("D:/examples/Caller.vi"),
        "",
        SDKLibrary(),
        pseudo=pseudo,
    )
    call = next(node for node in module.body if node.attrs.get("call_kind") == "subvi")
    assert call.attrs["subvi_path"] == expected
    assert call.attrs["args"] == "wave,error_in"
