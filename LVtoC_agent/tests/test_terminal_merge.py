"""Terminal merge — align interface with pseudo panel controls."""

from __future__ import annotations

from pathlib import Path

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


def test_internal_connect_to_does_not_create_phantom_output():
    pseudo = (
        'ctl_result=panel.addNumericControl(label="Result",is_indicator=True)\n'
        "reg_1=ForLoop_1.addShiftRegister(init=0)\n"
        "write_terminal=reg_1.tri\n"
        "next_value.connectTo(write_terminal)\n"
        "next_value.connectTo(ctl_result.t)\n"
    )
    ast = _parse("Reduction.vi", pseudo)
    merged = merge_terminals([], ast, pseudo=pseudo)
    outs = [t.name for t in merged if t.direction == TerminalDirection.OUTPUT]
    assert outs == ["Result"]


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


def test_string_control_type_wins_over_numeric_dtype():
    ctl = ControlNode(
        ctl_name="ctl_conn",
        label="connection",
        control_type="String",
        is_indicator=False,
        dtype="double",
    )
    assert control_to_lv_type(ctl, "").kind == LvTypeKind.STRING


def test_short_label_r_does_not_steal_info_cluster_type():
    """Regression: label 'R' must not fuzzy-match inside FPGA_Process_Info_in."""
    pseudo = (
        'ctl_r=panel.addNumericControl(label="R",is_indicator=False,dtype="double")\n'
        'ctl_info=panel.addNumericControl(label="FPGA_Process_Info_in",is_indicator=False)\n'
        'ctl_name=panel.addNumericControl(label="Name",is_indicator=False)\n'
        'ctl_sys=panel.addNumericControl(label="System_Info_in",is_indicator=False)\n'
        'ctl_out=panel.addNumericControl(label="System_Info_out",is_indicator=True)\n'
        'ctl_fpga_out=panel.addNumericControl(label="FPGA_Process_Info_out",is_indicator=True)\n'
        "a,b=vicluster.NamedUnbundle(ctl_info.t,['EdgeIndex','ConnectionIndex'])\n"
        "ter_a.connectTo(ctl_out.t)\n"
        "ter_b.connectTo(ctl_fpga_out.t)\n"
    )
    subvi = (
        "Inputs:\n  R (Double)\n  FPGA_Process_Info_in (Double)\n"
        "  Name (Double)\n  System_Info_in (Double)\n"
        "Outputs:\n  System_Info_out (Double)\n"
    )
    ast = _parse("Resistor.vi", pseudo)
    merged = merge_terminals(parse_interface(subvi).terminals, ast, pseudo=pseudo)
    import re

    by_name = {re.sub(r"[^a-z0-9]", "", t.name.lower()): t for t in merged}
    assert by_name["r"].lv_type.kind == LvTypeKind.DBL
    assert by_name["fpgaprocessinfoin"].lv_type.kind == LvTypeKind.CLUSTER
    assert by_name["name"].lv_type.kind == LvTypeKind.STRING
    assert by_name["systeminfoin"].lv_type.kind == LvTypeKind.CLUSTER


def test_generic_cluster_name_does_not_steal_array_of_cluster_input():
    pseudo = (
        'ctl_Cluster=tab.pages[0].addCluster(is_indicator=False,label="Cluster")\n'
        'ctl_Array_of_Cluster=tab.pages[1].addArray(is_indicator=False,'
        'label="Array of Cluster",dim=1,dtype={"x": 0.0})\n'
    )
    subvi = "Inputs:\n  Cluster (Cluster)\n"
    merged = merge_terminals(
        parse_interface(subvi).terminals,
        _parse("Sine.vi", pseudo),
        pseudo=pseudo,
    )
    inputs = [t for t in merged if t.direction == TerminalDirection.INPUT]
    assert [t.name for t in inputs] == ["Cluster", "Array of Cluster"]
    assert inputs[0].lv_type.kind == LvTypeKind.CLUSTER
    assert inputs[1].lv_type.kind == LvTypeKind.ARRAY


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
    # 输出别名仍出现在 connector-pane docstring 中
    assert "fpga_process_info_out" in src
    assert "system_info_out" in src
    assert "name: str" in src
    assert "fpga_process_info: dict" in src
    assert "-> tuple[dict, dict]" in src or "-> tuple[" in src
    assert "from __future__ import annotations" in src
    exec(src, {})  # Python 3.8 must not evaluate built-in tuple[...] eagerly.
    # Keep ordered output aliases; verify the connector values, not an inline pass.
    assert "return system_info_out, fpga_process_info_out" in src
    namespace = {}
    exec(src, namespace)
    assert namespace["CreateElement"]("input_name", {"value": 42}) == ({"value": 42}, "input_name")


def test_return_bindings_follow_connector_order_not_diagram_wire_order():
    from lv_trans.codegen.viscript import return_value_from_body
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode
    from lv_trans.ir.types import LvType, Terminal, TerminalDirection

    terminals = [
        Terminal(name=name, direction=TerminalDirection.OUTPUT, lv_type=LvType())
        for name in ("Scale", "Offset", "Initial Waveform", "Normalized Waveform")
    ]
    body = [
        TypedIrNode(IrNodeKind.RAW, source_line=line, attrs={"text": line})
        for line in (
            "initial.connectTo(ctl_Initial_Waveform.t)",
            "normalized.connectTo(ctl_Normalized_Waveform.t)",
            "offset_value.connectTo(ctl_Offset.t)",
            "scale_value.connectTo(ctl_Scale.t)",
        )
    ]
    control_map = {
        "ctl_Scale": "scale",
        "ctl_Offset": "offset",
        "ctl_Initial_Waveform": "initial_waveform",
        "ctl_Normalized_Waveform": "normalized_waveform",
    }

    assert return_value_from_body(body, control_map, terminals) == (
        "scale, offset, initial_waveform, normalized_waveform"
    )


def test_direct_input_to_output_wire_returns_input_value():
    from lv_trans.codegen.viscript import return_value_from_body
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode
    from lv_trans.ir.types import LvType, Terminal

    terminals = [
        Terminal(name="X In", direction=TerminalDirection.INPUT, lv_type=LvType()),
        Terminal(name="X Out", direction=TerminalDirection.OUTPUT, lv_type=LvType()),
    ]
    body = [
        TypedIrNode(
            IrNodeKind.RAW,
            source_line="ctl_X_In.t.connectTo(ctl_X_Out.t)",
            attrs={"text": "ctl_X_In.t.connectTo(ctl_X_Out.t)"},
        )
    ]
    control_map = {
        "ctl_X_In": "x_in",
        "ctl_X_In.t": "x_in",
        "ctl_X_Out": "x_out",
        "ctl_X_Out.t": "x_out",
    }
    assert return_value_from_body(body, control_map, terminals) == "x_in"


def test_add_control_string_classname_is_str():
    """vi_advisor emits panel.addControl(..., className='String Control')."""
    pseudo = (
        'ctl_Name=panel.addControl(data="",className="String Control (modern)",'
        'position=(1,1),is_indicator=False,label="Name")\n'
    )
    subvi = "Inputs:\n  Name (Double)\n"
    ast = _parse("Name.vi", pseudo)
    merged = merge_terminals(parse_interface(subvi).terminals, ast, pseudo=pseudo)
    name = next(t for t in merged if "name" in t.name.lower())
    assert name.lv_type.kind == LvTypeKind.STRING


def test_call_example_string_control_upgrades_dbl():
    subvi = '''#Function Prototype#
```python
out=vibridge.subvi(r"x.vi",Name)
```

#Call Example#
```python
ctl_Name=panel.addControl(data="",className="String Control (modern)",is_indicator=False,label="Name")
```
'''
    iface = parse_interface(subvi)
    name = next(t for t in iface.terminals if "name" in t.name.lower())
    assert name.lv_type.kind == LvTypeKind.STRING


def test_pane_order_resolves_ctl_to_label_and_keeps_pane_order():
    """Pane emits ctl ids, terminals are labels — resolve before ranking.

    Regression: ``ctl_n_delay__0_`` normalizes to ``ctln_delay0`` while the
    terminal label ``n delay (0)`` normalizes to ``ndelay0``, so the old
    rank never matched and parameters fell back to alphabetical order.
    """
    pseudo = (
        'ctl_n_delay__0_=panel.addNumericControl(label="n delay (0)")\n'
        'ctl_input=panel.addNumericControl(label="input")\n'
        'ctl_output=panel.addNumericControl(label="output",is_indicator=True)\n'
    )
    ast = _parse("Shift Register Delay.vi", pseudo)
    ast.connector_pane_order = ["ctl_n_delay__0_.t", "ctl_input.t", "ctl_output.t"]
    subvi = "Inputs:\n  n delay (0) (I32)\n  input (Double)\nOutputs:\n  output (Double)\n"
    merged = merge_terminals(parse_interface(subvi).terminals, ast, pseudo=pseudo)
    inputs = [t for t in merged if t.direction == TerminalDirection.INPUT]
    assert [t.name for t in inputs] == ["n delay (0)", "input"]


def test_declared_empty_connector_keeps_separate_panel_execution_interface():
    pseudo = (
        'ctl_array=panel.addArray(label="Array",is_indicator=False,dim=1,dtype="int")\n'
        'ctl_output=panel.addArray(label="Output",is_indicator=True,dim=2,dtype="int")\n'
    )
    ast = _parse("Build Array.vi", pseudo)
    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        Path("Build Array.vi"),
        '#Function Prototype#\n```python\nvibridge.subvi(BASE_PATH+r"\\examples\\Build Array.vi",)\n```',
        SDKLibrary(), pseudo=pseudo,
    )
    assert module.interface_status == "declared"
    assert module.terminals == module.pseudo_params == []
    assert [t.name for t in module.panel_terminals] == ["Array", "Output"]
    assert module.panel_terminals[0].lv_type.element_type.kind == LvTypeKind.I32
    assert module.panel_terminals[1].lv_type.rank == 2
    assert module.control_bindings == {"ctl_array": "Array", "ctl_output": "Output"}


def test_authoritative_connector_is_not_extended_or_reordered_by_panel():
    pseudo = (
        'ctl_beta=panel.addNumericControl(label="beta",is_indicator=False,dtype="double")\n'
        'ctl_alpha=panel.addNumericControl(label="alpha",is_indicator=False,dtype="double")\n'
        'ctl_debug=panel.addNumericControl(label="debug",is_indicator=True,dtype="double")\n'
    )
    iface = parse_interface('#Function Prototype#\n```python\nvibridge.subvi("Child.vi", alpha, beta)\n```')
    merged = merge_terminals(iface.terminals, _parse("Child.vi", pseudo), pseudo=pseudo, authoritative=True)
    assert [t.name for t in merged] == ["alpha", "beta"]
    assert [t.lv_type.kind for t in merged] == [LvTypeKind.DBL, LvTypeKind.DBL]


def test_failed_interface_cannot_enter_codegen():
    import pytest
    from lv_trans.codegen.readability_plan import prepare_codegen
    from lv_trans.ir.nodes import IrModule

    module = IrModule("Bad.vi", "Bad", "function", interface_status="failed", interface_diagnostics=["invalid prototype"])
    with pytest.raises(ValueError, match="invalid connector interface: invalid prototype"):
        prepare_codegen(module, [])


def test_real_base_path_prototype_recovers_connector_types_and_slots():
    info = '''#Function Prototype#
```python
Numeric = vibridge.subvi(BASE_PATH+r"\\examples\\Test - SubVI Add.vi", Array)[0]
```
#Call Example#
```python
ctl_Array = panel.addArray(data=[], label="Array", dim=1, dtype="double", is_indicator=False)
ctl_Numeric = panel.addNumericControl(data=0.0, label="Numeric", dtype="double", is_indicator=True)
```
'''
    iface = parse_interface(info)
    assert iface.declaration_status == "declared"
    assert not iface.diagnostics
    assert [(t.name, t.direction.value) for t in iface.terminals] == [
        ("Array", "input"), ("Numeric", "output")
    ]
    assert iface.terminals[0].lv_type.element_type.kind == LvTypeKind.DBL
    assert iface.terminals[0].lv_type.rank == 1
    assert iface.output_slots == {"Numeric": 0}


def test_multiline_prototype_preserves_input_and_output_order():
    iface = parse_interface('''#Function Prototype#
```python
second, first = vibridge.subvi(
    BASE_PATH + r'\\examples\\Child.vi', beta, alpha,
)
```
''')
    assert iface.declaration_status == "declared"
    assert [t.name for t in iface.terminals] == ["beta", "alpha", "second", "first"]
    assert iface.output_slots == {"second": 0, "first": 1}


def test_declared_empty_connector_is_not_missing_or_failed():
    iface = parse_interface('''#Function Prototype#
```python
vibridge.subvi(BASE_PATH+r"\\examples\\Arrays\\Build Array.vi",)
```
#Call Example#
```python
ctl_Array = panel.addArray(label="Array", dim=1, dtype="I32")
```
''')
    assert iface.declaration_status == "declared"
    assert iface.terminals == []
    assert iface.output_slots == {}
    assert parse_interface("").declaration_status == "missing"
    broken = parse_interface('#Function Prototype#\n```python\nresult=vibridge.subvi(\n```')
    assert broken.declaration_status == "failed"
    assert broken.diagnostics


def test_interface_parser_never_evaluates_path_or_argument_calls(tmp_path):
    marker = tmp_path / "must-not-exist"
    info = '#Function Prototype#\n```python\nout=vibridge.subvi(__import__("pathlib").Path(%r).touch(), Array)\n```' % str(marker)
    iface = parse_interface(info)
    assert not marker.exists()
    assert iface.declaration_status == "failed"
    assert iface.terminals == []
    assert iface.diagnostics


def test_unknown_panel_dtype_stays_unknown_and_waveform_is_typed():
    iface = parse_interface('''#Function Prototype#
```python
wave = vibridge.subvi('x.vi', Array)
```
#Call Example#
```python
ctl_Array = panel.addArray(label='Array', dim=2, dtype='vendor-type')
ctl_wave = panel.addWaveformData(label='wave', is_indicator=True)
```
''')
    array, wave = [t.lv_type for t in iface.terminals]
    assert array.kind == LvTypeKind.ARRAY
    assert array.element_type.element_type.kind == LvTypeKind.UNKNOWN
    assert array.rank == 2
    assert wave.kind == LvTypeKind.WAVEFORM
