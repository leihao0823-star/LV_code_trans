"""NamedUnbundle lowers to dict field access with control_map remap."""

from __future__ import annotations

import re
from pathlib import Path

from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.codegen.viscript import translate_viscript_statements
from lv_trans.ir.ast_builder import build_ir_from_enriched
from lv_trans.ir.nodes import IrNodeKind, TypedIrNode
from lv_trans.parser.pseudocode_parser import PseudocodeParser
from lv_trans.sdk.library import SDKLibrary
from lv_trans.semantic.enrich import EnrichedVI_AST


def test_translate_named_unbundle_uses_dict_keys():
    line = "a,b=vicluster.NamedUnbundle(info,['EdgeIndex','ConnectionIndex'])"
    out = translate_viscript_statements(line, {})
    assert out == ['a = info["EdgeIndex"]', 'b = info["ConnectionIndex"]']


def test_translate_named_unbundle_with_index_suffix():
    line = 'ter_00AB=vicluster.NamedUnbundle(info,["EdgeIndex"])[0]'
    out = translate_viscript_statements(line, {})
    assert out == ['ter_00AB = info["EdgeIndex"]']


def test_translate_named_bundle_merges_base_with_ter_values():
    line = 'ter_00B1=vicluster.NamedBundle(ctl_info.t,{"EdgeIndex":ter_0067})'
    out = translate_viscript_statements(
        line, {"ctl_info.t": "fpga_process_info_in", "ctl_info": "fpga_process_info_in"}
    )
    assert out == ['ter_00B1 = {**fpga_process_info_in, "EdgeIndex":ter_0067}']


def test_emit_named_unbundle_index_and_bundle_no_ter_residual(tmp_path: Path):
    """Resistor-style: NamedUnbundle[...][0] + NamedBundle with ter_* values."""
    pseudo = (
        'ctl_FPGA_Process_Info_in=panel.addCluster(label="FPGA Process Info in",is_indicator=False)\n'
        'ctl_FPGA_Process_Info_out=panel.addCluster(label="FPGA Process Info out",is_indicator=True)\n'
        'ter_00AB=vicluster.NamedUnbundle(ctl_FPGA_Process_Info_in.t,["EdgeIndex"])[0]\n'
        "Next_Edge_index=ter_00AB\n"
        "ter_0067=Next_Edge_index\n"
        'ter_00B1=vicluster.NamedBundle(ctl_FPGA_Process_Info_in.t,{"EdgeIndex":ter_0067})\n'
        "ter_00B1.connectTo(ctl_FPGA_Process_Info_out.t)\n"
    )
    vi = tmp_path / "Res.vi"
    vi.write_bytes(b"")
    ast = PseudocodeParser().parse(vi, pseudo)
    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        vi,
        "Inputs:\n  FPGA Process Info in (Cluster)\nOutputs:\n  FPGA Process Info out (Cluster)\n",
        SDKLibrary(),
        pseudo=pseudo,
    )
    src, _ = PythonGenerator().generate(module, [])
    assert "NamedUnbundle" not in src
    assert "{**" in src or '["EdgeIndex"]' in src
    assert not re.search(r"\bter_[0-9A-Fa-f]+\b", src)


def test_cluster_set_substitutes_unavailable_ter_with_none(tmp_path: Path):
    """Unresolved upstream wires in NamedBundle become None, not ter_* residuals."""
    pseudo = (
        'ctl_FPGA_Process_Info_in=panel.addCluster(label="FPGA Process Info in",is_indicator=False)\n'
        'ctl_FPGA_Process_Info_out=panel.addCluster(label="FPGA Process Info out",is_indicator=True)\n'
        'circuit_element,Next_Edge_index=vibridge.subvi(r"D:/missing/Bundel.vi",a,b)\n'
        "ter_0067=Next_Edge_index\n"
        'ter_00B1=vicluster.NamedBundle(ctl_FPGA_Process_Info_in.t,{"EdgeIndex":ter_0067})\n'
        "ter_00B1.connectTo(ctl_FPGA_Process_Info_out.t)\n"
    )
    vi = tmp_path / "Res2.vi"
    vi.write_bytes(b"")
    ast = PseudocodeParser().parse(vi, pseudo)
    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        vi,
        "Inputs:\n  FPGA Process Info in (Cluster)\nOutputs:\n  FPGA Process Info out (Cluster)\n",
        SDKLibrary(),
        pseudo=pseudo,
    )
    src, _ = PythonGenerator().generate(module, [])
    assert not re.search(r"\bter_[0-9A-Fa-f]+\b", src)
    # Unresolved call keeps placeholder assigns → EdgeIndex binds a named wire, not raw ter_*.
    assert "UnavailableRef" not in src
    assert "fpga_process_info_out =" in src or "fpga_process_info_out=" in src
    assert "return fpga_process_info_out" in src
    assert "EdgeIndex" in src



def test_emit_cluster_get_remaps_ctl_and_uses_dict(tmp_path: Path):
    pseudo = (
        'ctl_info=panel.addNumericControl(label="FPGA_Process_Info_in",is_indicator=False)\n'
        "a,b=vicluster.NamedUnbundle(ctl_info.t,['EdgeIndex','ConnectionIndex'])\n"
    )
    vi = tmp_path / "U.vi"
    vi.write_bytes(b"")
    ast = PseudocodeParser().parse(vi, pseudo)
    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        vi,
        "Inputs:\n  FPGA_Process_Info_in (Cluster)\n",
        SDKLibrary(),
        pseudo=pseudo,
    )
    assert any(n.kind == IrNodeKind.CLUSTER_UNBUNDLE for n in module.body)
    src, _ = PythonGenerator().generate(module, [])
    assert 'fpga_process_info_in["EdgeIndex"]' in src
    assert "NamedUnbundle" not in src
    assert "NotImplementedError" not in src
