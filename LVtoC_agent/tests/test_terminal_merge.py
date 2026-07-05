"""Terminal merge — align interface with pseudo panel controls."""

from __future__ import annotations

from lv_trans.ast.models import ControlNode, VI_AST
from lv_trans.graph.interface_parser import parse_interface
from lv_trans.graph.terminal_merge import control_to_lv_type, merge_terminals
from lv_trans.ir.ast_builder import build_ir_from_enriched
from lv_trans.ir.types import LvTypeKind, TerminalDirection
from lv_trans.parser.pseudocode_parser import PseudocodeParser
from lv_trans.sdk.library import SDKLibrary
from lv_trans.semantic.enrich import EnrichedVI_AST


def _parse(vi: str, pseudo: str) -> VI_AST:
    return PseudocodeParser().parse(vi, pseudo)


def test_merge_adds_missing_second_output():
    pseudo = (
        'ctl_fpga=panel.addNumericControl(label="FPGA_Process_Info_out",is_indicator=True)\n'
        'ctl_sys=panel.addNumericControl(label="System_Info_out",is_indicator=True)\n'
        "ter_a=1\n"
        "ter_b=2\n"
        "ter_a.connectTo(ctl_fpga.t)\n"
        "ter_b.connectTo(ctl_sys.t)\n"
    )
    subvi = "Outputs:\n  System_Info_out (Double)\n"
    ast = _parse("CreateElement.vi", pseudo)
    merged = merge_terminals(parse_interface(subvi).terminals, ast, pseudo=pseudo)
    outs = [t for t in merged if t.direction == TerminalDirection.OUTPUT]
    assert len(outs) == 2
    names = {t.name for t in outs}
    assert "FPGA_Process_Info_out" in names
    assert "System_Info_out" in names


def test_cluster_info_not_float():
    pseudo = (
        'ctl_in=panel.addNumericControl(label="FPGA_Process_Info",is_indicator=False)\n'
        "a,b=vicluster.NamedUnbundle(ctl_in.t,['EdgeIndex','ConnectionIndex'])\n"
    )
    ctl = ControlNode(ctl_name="ctl_in", label="FPGA_Process_Info", is_indicator=False)
    lv = control_to_lv_type(ctl, pseudo)
    assert lv.kind == LvTypeKind.CLUSTER


def test_name_is_string():
    ctl = ControlNode(ctl_name="ctl_name", label="Name", is_indicator=False)
    assert control_to_lv_type(ctl, "").kind == LvTypeKind.STRING


def test_codegen_signature_matches_dual_outputs(tmp_path):
    pseudo = (
        'ctl_fpga=panel.addNumericControl(label="FPGA_Process_Info_out",is_indicator=True)\n'
        'ctl_sys=panel.addNumericControl(label="System_Info_out",is_indicator=True)\n'
        'ctl_name=panel.addNumericControl(label="Name",is_indicator=False)\n'
        'ctl_info=panel.addNumericControl(label="FPGA_Process_Info",is_indicator=False)\n'
        "ter_a=ctl_name.t\n"
        "ter_b=ctl_info.t\n"
        "ter_a.connectTo(ctl_fpga.t)\n"
        "ter_b.connectTo(ctl_sys.t)\n"
    )
    subvi = (
        "Inputs:\n  Name (Double)\n  FPGA_Process_Info (Double)\n"
        "Outputs:\n  System_Info_out (Double)\n"
    )
    vi = tmp_path / "CreateElement.vi"
    vi.write_bytes(b"")
    ast = _parse(str(vi), pseudo)
    enriched = EnrichedVI_AST(ast=ast, var_semantics={})
    module = build_ir_from_enriched(enriched, vi, subvi, SDKLibrary(), pseudo=pseudo)

    from lv_trans.codegen.python_gen import PythonGenerator

    src, _ = PythonGenerator().generate(module, [])
    assert "fpga_process_info_out" in src
    assert "system_info_out" in src
    assert "name: str" in src
    assert "fpga_process_info: dict" in src
    assert "-> tuple[dict, dict]" in src or "-> tuple[" in src
    assert "fpga_process_info_out, system_info_out" in src
    assert "return" in src
