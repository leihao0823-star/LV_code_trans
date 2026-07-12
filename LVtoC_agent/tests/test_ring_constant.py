"""RingConstant / NumericConstant lower to literal values."""

from __future__ import annotations

import re
from pathlib import Path

from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.codegen.viscript import fold_diagram_constants, translate_viscript_statements
from lv_trans.ir.ast_builder import build_ir_from_enriched
from lv_trans.ir.nodes import IrNodeKind
from lv_trans.parser.pseudocode_parser import PseudocodeParser
from lv_trans.sdk.library import SDKLibrary
from lv_trans.semantic.enrich import EnrichedVI_AST


def test_translate_ring_constant_value():
    line = (
        'type=main_diagram.RingConstant(ringNames=["a","resistor"],'
        'ringValues=[0,5],value=5,dtype="U16").t'
    )
    assert translate_viscript_statements(line, {}) == ["type = 5"]


def test_translate_numeric_constant_value():
    line = 'x=main_diagram.NumericConstant(value=3.14,dtype="double").t'
    assert translate_viscript_statements(line, {}) == ["x = 3.14"]


def test_fold_ring_constant_inside_named_bundle_value():
    inner = (
        'main_diagram.RingConstant(ringNames=["a","capacitor"],'
        'ringValues=[0,2],value=2,dtype="U16")'
    )
    assert fold_diagram_constants(inner) == "2"


def test_named_bundle_with_nested_ring_constant(tmp_path: Path):
    pseudo = (
        'ctl_info=panel.addCluster(label="L_Is_Info",is_indicator=False)\n'
        'ctl_out=panel.addCluster(label="Out",is_indicator=True)\n'
        'ter_x=vicluster.NamedBundle(ctl_info.t,{"original type":'
        'main_diagram.RingConstant(ringNames=["a","capacitor"],'
        'ringValues=[0,2],value=2,dtype="U16"),"Edge Index":3})\n'
        "ter_x.connectTo(ctl_out.t)\n"
    )
    vi = tmp_path / "Nest.vi"
    vi.write_bytes(b"")
    ast = PseudocodeParser().parse(vi, pseudo)
    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        vi,
        "Inputs:\n  L_Is_Info (Cluster)\nOutputs:\n  Out (Cluster)\n",
        SDKLibrary(),
        pseudo=pseudo,
    )
    src, _ = PythonGenerator().generate(module, [])
    assert "RingConstant" not in src
    assert '"original type": 2' in src or '"original type":2' in src


def test_unresolved_subvi_keeps_placeholder_assigns(tmp_path: Path):
    pseudo = (
        'ctl_a=panel.addNumericControl(label="A",is_indicator=False,dtype="I32")\n'
        'ctl_out=panel.addNumericControl(label="Out",is_indicator=True,dtype="I32")\n'
        'x,y=vibridge.subvi(r"D:/missing/Bundel.vi",ctl_a.t)\n'
        "z=y\n"
        "z.connectTo(ctl_out.t)\n"
    )
    vi = tmp_path / "Miss.vi"
    vi.write_bytes(b"")
    ast = PseudocodeParser().parse(vi, pseudo)
    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        vi,
        "Inputs:\n  A (I32)\nOutputs:\n  Out (I32)\n",
        SDKLibrary(),
        pseudo=pseudo,
    )
    src, _ = PythonGenerator().generate(module, [])
    assert "UnresolvedCall" in src
    assert "None" in src
    assert "UnavailableRef" not in src


def test_nested_panel_addring_is_scaffold(tmp_path: Path):
    from lv_trans.codegen.viscript import is_scaffold_line

    assert is_scaffold_line(
        '_=ctl_Swtich_Is_Info.panel.addRing(ringNames=["a"],ringValues=[1],label="original type")'
    )


def test_connectto_name_used_in_named_bundle_fields(tmp_path: Path):
    """Unbundle wire connected to indicator must remap later NamedBundle uses."""
    pseudo = (
        'ctl_info=panel.addCluster(label="Info",is_indicator=False)\n'
        'ctl_sw=panel.addNumericControl(label="switch index",is_indicator=True,dtype="I32")\n'
        'ctl_out=panel.addCluster(label="Out",is_indicator=True)\n'
        'ctl_swinfo=panel.addCluster(label="Swtich Is Info",is_indicator=False)\n'
        'ter_ce={"edge index":1,"from node ":2,"to node":3}\n'
        'ter_0B96,ter_0CF8,ter_0D45=vicluster.NamedUnbundle(ter_ce,["edge index","from node ","to node"])\n'
        "ter_0B96.connectTo(ctl_sw.t)\n"
        'ter_bund=vicluster.NamedBundle(ctl_swinfo.t,{"Edge Index":ter_0B96,"from node":ter_0CF8})\n'
        "ter_bund.connectTo(ctl_out.t)\n"
    )
    vi = tmp_path / "Sw.vi"
    vi.write_bytes(b"")
    ast = PseudocodeParser().parse(vi, pseudo)
    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        vi,
        "Inputs:\n  Info (Cluster)\n  Swtich Is Info (Cluster)\n"
        "Outputs:\n  switch index (I32)\n  Out (Cluster)\n",
        SDKLibrary(),
        pseudo=pseudo,
    )
    src, _ = PythonGenerator().generate(module, [])
    assert not re.search(r"\bter_[0-9A-Fa-f]+\b", src)
    assert "switch_index" in src
    assert '"Edge Index": switch_index' in src or '"Edge Index":switch_index' in src


def test_cluster_set_none_base_emits_plain_dict():
    """Unavailable NamedBundle base must not emit ``{**None, ...}``."""
    from lv_trans.codegen.python_gen import PythonGenerator
    from lv_trans.ir.nodes import TypedIrNode

    node = TypedIrNode(
        kind=IrNodeKind.CLUSTER_BUILD,
        attrs={
            "targets": ["out"],
            "base": "Constant_x",
            "fields": {"A": "1", "B": "2"},
        },
        source_line='out=vicluster.NamedBundle(Constant_x,{"A":1,"B":2})',
    )
    lines = PythonGenerator._emit_cluster_set(
        node, "    ", {}, unavailable={"Constant_x"}, output_bindings={}
    )
    assert lines is not None
    assert "{**None" not in lines[0]
    assert lines[0] == '    out = {"A": 1, "B": 2}'


def test_emit_ring_constant_not_diagram_api(tmp_path: Path):
    pseudo = (
        'ctl_out=panel.addNumericControl(label="Out",is_indicator=True,dtype="I32")\n'
        'type=main_diagram.RingConstant(ringNames=["resistor"],ringValues=[5],value=5,dtype="U16").t\n'
        "type.connectTo(ctl_out.t)\n"
    )
    vi = tmp_path / "Ring.vi"
    vi.write_bytes(b"")
    ast = PseudocodeParser().parse(vi, pseudo)
    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        vi,
        "Outputs:\n  Out (I32)\n",
        SDKLibrary(),
        pseudo=pseudo,
    )
    assert not any(
        n.kind == IrNodeKind.UNSUPPORTED_INTRINSIC and "Ring" in (n.source_line or "")
        for n in module.body
    )
    src, _ = PythonGenerator().generate(module, [])
    assert "DiagramAPI" not in src
    # Tick 37 内联：稳定字面量常量 5 直接折进使用处（return 5），
    # 而非保留 type = 5 中间赋值。核心意图仍是 RingConstant 降为值 5 而非 DiagramAPI stub。
    assert "type = 5" in src or "out = 5" in src or "return 5" in src
