"""Typed value/wire lowering independent of either target-language emitter."""
from __future__ import annotations

from pathlib import Path
import sys

from lv_trans.ir.dataflow import lower_module_dataflow
from lv_trans.ir.nodes import walk_ir_nodes
from lv_trans.ir.serialize import module_from_dict, module_to_dict
from lv_trans.ir.type_codec import array_type, terminal_to_dict
from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection
from lv_trans.pipeline.ir_stage import build_module_from_pseudo
from lv_trans.sdk import SDKLibrary


def _module(pseudo, prototype='result=vibridge.subvi("Calculation.vi", values)[0]', sdk=None):
    info = '#Function Prototype#\n```python\n' + prototype + '\n```'
    module = build_module_from_pseudo(Path('Calculation.vi'), pseudo, info, sdk or SDKLibrary())
    return lower_module_dataflow(module, sdk)


def _panel(dtype='double'):
    return (
        'ctl_values=panel.addArray(label="values",is_indicator=False,dim=1,dtype="' + dtype + '")\n'
        'ctl_result=panel.addNumericControl(label="result",is_indicator=True,dtype="double")\n'
    )


def test_inline_numeric_constant_is_an_output_value_not_scaffolding():
    module = _module(_panel() + 'main_diagram.NumericConstant(0.000000,dtype="double").t.connectTo(ctl_result.t)\n')
    assert module.dataflow_status == 'complete', module.dataflow_diagnostics
    value = module.execution_outputs['result']
    assert value['op'] == 'literal'
    assert value['literal'] == '0.000000'
    assert value['type']['kind'] == 'DBL'
    assert module_to_dict(module_from_dict(module_to_dict(module))) == module_to_dict(module)


def test_auto_indexed_for_and_shift_state_are_typed():
    module = _module(_panel() + '''\
source=ctl_values.t
initial=0.000000
ForLoop_1=main_diagram.addForLoop(N=None)
inputTunnel=ForLoop_1.addInput(source,index=True)
reg_1=ForLoop_1.addShiftRegister(init=initial)
write=reg_1.tri
with ForLoop_1.diagram as diagram_1:
    value=inputTunnel.ti+reg_1.tli
    value.connectTo(write)
final=reg_1.tro
final.connectTo(ctl_result.t)
''')
    assert module.dataflow_status == 'complete', module.dataflow_diagnostics
    loop = next(n for n in module.body if n.attrs.get('role') == 'structure')
    assert loop.attrs['bounds'][0]['op'] == 'array_length'
    assert loop.attrs['states'][0]['initial']['type']['kind'] == 'DBL'
    writes = [n for n in walk_ir_nodes(loop.children) if n.attrs.get('operation') == 'next_state']
    assert len(writes) == 1
    assert writes[0].attrs['expression']['type']['kind'] == 'DBL'
    assert module.execution_outputs['result']['type']['kind'] == 'DBL'
    assert all(n.attrs.get('disposition') for n in walk_ir_nodes(module.body))


def test_for_explicit_bound_and_multiple_indexed_inputs_preserve_constraints():
    pseudo = _panel() + '''\
ctl_other=panel.addArray(label="other",is_indicator=False,dim=1,dtype="double")
ctl_n=panel.addNumericControl(label="n",is_indicator=False,dtype="I32")
ForLoop_1=main_diagram.addForLoop(N=ctl_n.t)
a=ForLoop_1.addInput(ctl_values.t,index=True)
b=ForLoop_1.addInput(ctl_other.t,index=True)
reg_1=ForLoop_1.addShiftRegister(init=0.000000)
write=reg_1.tri
with ForLoop_1.diagram as diagram_1:
    value=a.ti+b.ti+reg_1.tli
    value.connectTo(write)
final=reg_1.tro
final.connectTo(ctl_result.t)
'''
    module = _module(pseudo, 'result=vibridge.subvi("Calculation.vi", values, other, n)[0]')
    assert module.dataflow_status == 'complete', module.dataflow_diagnostics
    loop = next(n for n in module.body if n.attrs.get('role') == 'structure')
    assert [item['op'] for item in loop.attrs['bounds']] == ['symbol', 'array_length', 'array_length']


def test_array_concat_stack_and_elementwise_arithmetic_have_distinct_operations():
    pseudo = '''\
ctl_a=panel.addArray(label="a",is_indicator=False,dim=1,dtype="I32")
ctl_b=panel.addArray(label="b",is_indicator=False,dim=1,dtype="I32")
ctl_concat=panel.addArray(label="concat",is_indicator=True,dim=1,dtype="I32")
ctl_stack=panel.addArray(label="stack",is_indicator=True,dim=2,dtype="I32")
x=viarray.build_array(ctl_a.t,ctl_b.t)
y=viarray.stack_array(ctl_a.t,ctl_b.t)
x.connectTo(ctl_concat.t)
y.connectTo(ctl_stack.t)
'''
    module = _module(pseudo, 'vibridge.subvi("Calculation.vi",)')
    assert module.dataflow_status == 'complete', module.dataflow_diagnostics
    values = [n.attrs['expression'] for n in module.body if 'expression' in n.attrs and n.attrs.get('operation') != 'output_wire']
    assert [value['op'] for value in values] == ['array_concat', 'array_stack']
    assert [value['type']['rank'] for value in values] == [1, 2]
    assert module.terminals == []

    module = _module(_panel() + '''\
x=ctl_values.t*2.000000
y=x+1.000000
''', 'vibridge.subvi("Calculation.vi",)')
    binary = [n.attrs.get('expression', {}) for n in module.body]
    assert [value.get('operator') for value in binary] == ['*', '+']
    assert all(value['type']['kind'] == 'Array' for value in binary)


def test_resolved_scalar_subvi_slot_is_not_an_array_index(tmp_path):
    sdk = SDKLibrary()
    child = str(tmp_path / 'Child.vi')
    array = array_type(LvType(LvTypeKind.DBL))
    sdk.add_converted_vi(child, {
        'interface_status': 'declared', 'function_name': 'Child', 'output_slots': {'result': 0},
        'params': [terminal_to_dict(Terminal('values', TerminalDirection.INPUT, array))],
        'returns': [terminal_to_dict(Terminal('result', TerminalDirection.OUTPUT, LvType(LvTypeKind.DBL)))],
    }, 'def Child(values):\n    return 0.0\n')
    module = _module(_panel() + 'x=vibridge.subvi(r"' + child + '",ctl_values.t)[0]\nx.connectTo(ctl_result.t)\n', sdk=sdk)
    assert module.dataflow_status == 'complete', module.dataflow_diagnostics
    call = next(n for n in module.body if 'call_expression' in n.attrs)
    assert call.attrs['call_expression']['generated_slot'] == 0
    assert call.attrs['call_expression']['return_arity'] == 1
    assert call.attrs['call_expression']['types'][0]['kind'] == 'DBL'


def _generated(module, subvis=()):
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.codegen import generate_from_ir

    source, header, quality, lowering = generate_from_ir(module, list(subvis), TargetLanguage.PYTHON)
    assert header is None
    assert lowering.status == 'SUCCESS', lowering.to_dict()
    assert quality['readability']['contract']['status'] == 'passed'
    namespace = {}
    exec(compile(source, '<generated-dataflow-test>', 'exec'), namespace)
    return namespace, source


def test_generated_placeholder_constant_and_sequential_sum_are_executed():
    import math

    placeholder = _module(_panel() + 'main_diagram.NumericConstant(0.000000,dtype="double").t.connectTo(ctl_result.t)\n')
    namespace, source = _generated(placeholder)
    for values in ([], [1.5], [-3.5, 7.25, -1.5], [math.inf, math.nan]):
        assert namespace['Calculation'](values) == 0.0
    assert 'NumericConstant' not in source

    summation = _module(_panel() + '''\
source=ctl_values.t
ForLoop_1=main_diagram.addForLoop(N=None)
inputTunnel=ForLoop_1.addInput(source,index=True)
reg_1=ForLoop_1.addShiftRegister(init=0.000000)
write=reg_1.tri
with ForLoop_1.diagram as diagram_1:
    value=inputTunnel.ti+reg_1.tli
    value.connectTo(write)
final=reg_1.tro
final.connectTo(ctl_result.t)
''')
    namespace, _ = _generated(summation)
    for values in ([], [1.5], [-3.5, 7.25, -1.5], [1e16, 1.0, -1e16]):
        original = list(values)
        expected = 0.0
        for value in values:
            expected = value + expected
        assert namespace['Calculation'](values) == expected
        assert values == original


def test_generated_panel_adapter_rectangular_padding_and_empty_inputs():
    import copy

    module = _module('''\
ctl_a=panel.addArray(label="a",is_indicator=False,dim=1,dtype="I32",data=[1])
ctl_b=panel.addArray(label="b",is_indicator=False,dim=1,dtype="I32",data=[2,3,4])
ctl_c=panel.addArray(label="c",is_indicator=False,dim=1,dtype="I32",data=[5,6,7])
ctl_concat=panel.addArray(label="concat",is_indicator=True,dim=1,dtype="I32")
ctl_stack=panel.addArray(label="stack",is_indicator=True,dim=2,dtype="I32")
x=viarray.build_array(ctl_a.t,ctl_b.t,ctl_c.t)
y=viarray.stack_array(ctl_a.t,ctl_b.t,ctl_c.t)
x.connectTo(ctl_concat.t)
y.connectTo(ctl_stack.t)
''', 'vibridge.subvi("Calculation.vi",)')
    namespace, _ = _generated(module)
    for inputs in ([[], [], []], [[1], [2, 3, 4], [5, 6, 7]], [[-2, 3], [], [4]], [[1, 2], [3, 4], [5, 6]]):
        original = copy.deepcopy(inputs)
        width = max(map(len, inputs))
        expected_stack = [list(row) + [0] * (width - len(row)) for row in inputs]
        expected_concat = [value for row in inputs for value in row]
        assert namespace['Calculation_panel'](*inputs) == (expected_concat, expected_stack)
        assert inputs == original
    assert namespace['Calculation']() is None
    assert module.terminals == []
    assert module.panel_defaults == {'a': [1], 'b': [2, 3, 4], 'c': [5, 6, 7]}


def test_generated_simultaneous_shift_updates_do_not_read_new_state():
    pseudo = '''\
ctl_n=panel.addNumericControl(label="n",is_indicator=False,dtype="I32")
ctl_a=panel.addNumericControl(label="a",is_indicator=True,dtype="I32")
ctl_b=panel.addNumericControl(label="b",is_indicator=True,dtype="I32")
ForLoop_1=main_diagram.addForLoop(N=ctl_n.t)
reg_1=ForLoop_1.addShiftRegister(init=1)
reg_2=ForLoop_1.addShiftRegister(init=2)
write_a=reg_1.tri
write_b=reg_2.tri
with ForLoop_1.diagram as diagram_1:
    prior_b=reg_2.tli
    prior_a=reg_1.tli
    prior_b.connectTo(write_a)
    prior_a.connectTo(write_b)
a=reg_1.tro
b=reg_2.tro
a.connectTo(ctl_a.t)
b.connectTo(ctl_b.t)
'''
    module = _module(pseudo, 'a,b=vibridge.subvi("Calculation.vi", n)')
    namespace, _ = _generated(module)
    assert namespace['Calculation'](0) == (1, 2)
    assert namespace['Calculation'](-2) == (1, 2)
    assert namespace['Calculation'](1) == (2, 1)
    assert namespace['Calculation'](2) == (1, 2)


def test_generated_parent_calls_actual_scalar_child_without_slot_index(tmp_path, monkeypatch):
    from types import ModuleType
    from lv_trans.ir.ast_builder import subvis_from_sdk

    child = _module(_panel() + 'main_diagram.NumericConstant(0.000000,dtype="double").t.connectTo(ctl_result.t)\n')
    child.vi_path = str(tmp_path / 'Child.vi')
    child.vi_name = 'Child'
    child_namespace, child_source = _generated(child)
    imported = ModuleType('generated_child')
    imported.__dict__.update(child_namespace)
    monkeypatch.setitem(sys.modules, 'generated_child', imported)
    sdk = SDKLibrary()
    metadata = module_to_dict(child)
    metadata.update(function_name='Child', source_file=str(tmp_path / 'generated_child.py'))
    sdk.add_converted_vi(child.vi_path, metadata, child_source)
    parent = _module(_panel() + 'value=vibridge.subvi(r"' + child.vi_path + '",ctl_values.t)[0]\nvalue.connectTo(ctl_result.t)\n', sdk=sdk)
    namespace, source = _generated(parent, subvis_from_sdk(sdk, parent.callees))
    assert 'Child(values)[0]' not in source
    for values in ([], [1.0], [-3.0, 2.0]):
        assert namespace['Calculation'](values) == 0.0


def test_subvi_result_does_not_rebind_same_named_public_input(tmp_path, monkeypatch):
    from types import ModuleType
    from lv_trans.ir.ast_builder import subvis_from_sdk

    panel = ('ctl_values=panel.addNumericControl(label="values",is_indicator=False,dtype="double")\n'
             'ctl_result=panel.addNumericControl(label="result",is_indicator=True,dtype="double")\n')
    child = _module(panel + 'x=ctl_values.t*2.0\nx.connectTo(ctl_result.t)\n')
    child.vi_path = str(tmp_path / 'Child.vi')
    child.vi_name = 'Child'
    child_namespace, child_source = _generated(child)
    imported = ModuleType('generated_child')
    imported.__dict__.update(child_namespace)
    monkeypatch.setitem(sys.modules, 'generated_child', imported)
    sdk = SDKLibrary()
    metadata = module_to_dict(child)
    metadata.update(function_name='Child', source_file=str(tmp_path / 'generated_child.py'))
    sdk.add_converted_vi(child.vi_path, metadata, child_source)
    parent = _module(panel + 'values=vibridge.subvi(r"' + child.vi_path + '",ctl_values.t)[0]\n'
                     + 'x=values+ctl_values.t\nx.connectTo(ctl_result.t)\n', sdk=sdk)
    namespace, _ = _generated(parent, subvis_from_sdk(sdk, parent.callees))
    for value in (-2.0, 0.0, 1.5):
        assert namespace['Calculation'](value) == value * 3.0


def test_root_query_with_comment_is_only_consumed_for_resolved_dependencies(tmp_path):
    sdk = SDKLibrary()
    child = str(tmp_path / 'Child.vi')
    sdk.add_converted_vi(child, {
        'interface_status': 'declared', 'function_name': 'Child',
        'params': [terminal_to_dict(Terminal('values', TerminalDirection.INPUT, array_type(LvType(LvTypeKind.DBL))))],
        'returns': [terminal_to_dict(Terminal('result', TerminalDirection.OUTPUT, LvType(LvTypeKind.DBL)))],
    }, 'def Child(values):\n    return 0.0\n')
    pseudo = (_panel() + 'BASE_PATH = vipath.getLabVIEWPath( ) # installation metadata\n'
              + 'value=vibridge.subvi(r"' + child + '",ctl_values.t)[0]\n'
              + 'value.connectTo(ctl_result.t)\n')
    module = _module(pseudo, sdk=sdk)
    assert module.dataflow_status == 'complete', module.dataflow_diagnostics
    root = next(n for n in module.body if n.attrs.get('target') == 'BASE_PATH')
    assert root.attrs['disposition']['status'] == 'consumed'
    assert 'never executed' in root.attrs['disposition']['reason']
    assert module_to_dict(lower_module_dataflow(module, sdk)) == module_to_dict(module)
    unresolved = _module(pseudo)
    assert unresolved.dataflow_status == 'unsupported'
    assert any('statically resolved dependency identity' in item['detail'] for item in unresolved.dataflow_diagnostics)
    not_metadata = _module(_panel() + 'BASE_PATH=vipath.getLabVIEWPath()\nx=BASE_PATH+1\nx.connectTo(ctl_result.t)\n')
    assert not_metadata.dataflow_status == 'unsupported'
    malicious = _module(pseudo.replace('getLabVIEWPath( )', 'getLabVIEWPath(__import__("os").system("forbidden"))'), sdk=sdk)
    assert malicious.dataflow_status == 'unsupported'


def test_unused_unknown_input_is_not_a_complete_execution_abi():
    module = _module(_panel('vendor-type') + 'main_diagram.NumericConstant(0.0,dtype="double").t.connectTo(ctl_result.t)\n')
    assert module.dataflow_status == 'unsupported'
    assert any('execution ABI type remains unproven: values' in item['detail'] for item in module.dataflow_diagnostics)


def test_parameter_binding_is_distinct_from_a_same_named_local():
    pseudo = '''\
ctl_values=panel.addArray(label="values",is_indicator=False,dim=1,dtype="double")
ctl_result=panel.addArray(label="result",is_indicator=True,dim=1,dtype="double")
values=ctl_values.t*2.0
result=values+ctl_values.t
result.connectTo(ctl_result.t)
'''
    module = _module(pseudo)
    namespace, _ = _generated(module)
    original = [1.5, -2.0]
    assert namespace['Calculation'](original) == [4.5, -6.0]
    assert original == [1.5, -2.0]
    before = module_to_dict(module)
    assert module_to_dict(lower_module_dataflow(module)) == before


def test_unknown_element_and_missing_wire_cannot_report_complete():
    module = _module(_panel('vendor-type') + 'x=ctl_values.t*2.0\nx.connectTo(ctl_result.t)\n')
    assert module.dataflow_status == 'unsupported'
    assert any('known numeric' in item['detail'] for item in module.dataflow_diagnostics)
    assert any('unbound execution output' in item['detail'] for item in module.dataflow_diagnostics)


def test_generated_waveform_matches_independent_oracle_and_fixed_1904_clock():
    import math

    pseudo = '''\
ctl_offset=panel.addNumericControl(label="offset",is_indicator=False,dtype="double")
ctl_t0=panel.addNumericControl(label="t0",is_indicator=False,dtype="double")
ctl_cycles=panel.addNumericControl(label="cycles",is_indicator=False,dtype="double")
ctl_amplitude=panel.addNumericControl(label="amplitude",is_indicator=False,dtype="double")
ctl_dt=panel.addNumericControl(label="dt",is_indicator=False,dtype="double")
ctl_points=panel.addNumericControl(label="points",is_indicator=False,dtype="I32")
ctl_wave=panel.addWaveformData(label="wave",is_indicator=True)
negative=ctl_t0.t<0
step=ctl_cycles.t/ctl_points.t
CaseStructure_1=main_diagram.addCaseStructure(selector=negative,FrameNames=[False,True])
inputTunnel=CaseStructure_1.addInput(ctl_t0.t)
output_values=[]
with CaseStructure_1.diagrams[0] as diagram_1:
    number=inputTunnel.tis[0]
    timestamp=vibridge.func("To Time Stamp",number)[0]
    output_values.append(timestamp)
with CaseStructure_1.diagrams[1] as diagram_2:
    timestamp=vibridge.func("Get Date/Time In Seconds",)[0]
    output_values.append(timestamp)
t0=CaseStructure_1.addOutput(output_values).to
angular_step=step*6.28319
ForLoop_1=main_diagram.addForLoop(N=ctl_points.t)
loopInput=ForLoop_1.addInput(angular_step,index=False)
with ForLoop_1.diagram as diagram_3:
    index=ForLoop_1.Counter
    angle=loopInput.ti*index
    value=vimath.sin(angle)
    sine_values=ForLoop_1.addOutput(value,index=True).to
scaled=sine_values*ctl_amplitude.t
shifted=scaled+ctl_offset.t
wave=viwave.BuildWaveform(None,{"t0":t0,"dt":ctl_dt.t,"Y":shifted})
wave.connectTo(ctl_wave.t)
'''
    module = _module(pseudo, 'wave=vibridge.subvi("Calculation.vi", offset,t0,cycles,amplitude,dt,points)[0]')
    namespace, source = _generated(module)
    fixed_clock = {'seconds': 2082844800, 'fraction': 1 << 63}
    namespace['_lv_clock'] = lambda: dict(fixed_clock)
    for points in (-3, 0, 1, 9):
        for t0 in (-1.0, 0.0, 1904.25):
            actual = namespace['Calculation'](1.5, t0, 2.0, -0.75, 0.125, points)
            expected_y = [math.sin((2.0 / points * 6.28319) * index) * -0.75 + 1.5 for index in range(max(0, points))]
            whole = math.floor(t0)
            expected_t0 = fixed_clock if t0 < 0 else {'seconds': whole, 'fraction': int((t0 - whole) * (1 << 64))}
            assert actual['t0'] == expected_t0
            assert actual['dt'] == 0.125
            assert len(actual['Y']) == len(expected_y)
            assert all(math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-12) for a, b in zip(actual['Y'], expected_y))
    assert '6.28319' in source
    actual = namespace['Calculation'](0.0, 0.0, math.inf, 1.0, 1.0, 3)
    assert all(math.isnan(value) for value in actual['Y'])
    assert namespace['_lv_timestamp'](-0.25) == {'seconds': -1, 'fraction': 3 * (1 << 62)}


def test_case_timestamp_merge_and_waveform_types():
    pseudo = '''\
ctl_t0=panel.addNumericControl(label="t0",is_indicator=False,dtype="double")
ctl_y=panel.addArray(label="y",is_indicator=False,dim=1,dtype="double")
ctl_wave=panel.addWaveformData(label="wave",is_indicator=True)
selector=ctl_t0.t<0
CaseStructure_1=main_diagram.addCaseStructure(selector=selector,FrameNames=[False,True])
inputTunnel=CaseStructure_1.addInput(ctl_t0.t)
output_values=[]
with CaseStructure_1.diagrams[0] as diagram_1:
    seconds=inputTunnel.tis[0]
    timestamp=vibridge.func("To Time Stamp",seconds)[0]
    output_values.append(timestamp)
with CaseStructure_1.diagrams[1] as diagram_2:
    timestamp=vibridge.func("Get Date/Time In Seconds",)[0]
    output_values.append(timestamp)
t0=CaseStructure_1.addOutput(output_values).to
wave=viwave.BuildWaveform(None,{"t0":t0,"dt":1.000000,"Y":ctl_y.t})
wave.connectTo(ctl_wave.t)
'''
    module = _module(pseudo, 'wave=vibridge.subvi("Calculation.vi", t0, y)[0]')
    assert module.dataflow_status == 'complete', module.dataflow_diagnostics
    values = [n.attrs.get('expression', {}) for n in walk_ir_nodes(module.body)]
    assert {'timestamp', 'clock', 'waveform'} <= {value.get('op') for value in values}
    assert module.execution_outputs['wave']['type']['kind'] == 'Waveform'

    incomplete = pseudo.replace('    output_values.append(timestamp)\n', '', 1)
    module = _module(incomplete, 'wave=vibridge.subvi("Calculation.vi", t0, y)[0]')
    assert module.dataflow_status == 'unsupported'
    assert any('every branch' in item['detail'] for item in module.dataflow_diagnostics)


def test_generated_i32_arithmetic_wraps_each_operation():
    panel = '''\
ctl_values=panel.addArray(label="values",is_indicator=False,dim=1,dtype="I32")
ctl_result=panel.addNumericControl(label="result",is_indicator=True,dtype="I32")
'''
    cases = [(2147483647, 1), (-2147483648, 1), (65536, 65536), (-2147483648, -1)]
    for operator in ('+', '-', '*'):
        module = _module(panel + 'x=ctl_values.t[0]' + operator + 'ctl_values.t[1]\nx.connectTo(ctl_result.t)\n')
        namespace, _ = _generated(module)
        for left, right in cases:
            mathematical = {'+': left + right, '-': left - right, '*': left * right}[operator]
            expected = (mathematical + (1 << 31)) % (1 << 32) - (1 << 31)
            values = [left, right]
            assert namespace['Calculation'](values) == expected
            assert values == [left, right]


def test_typed_local_names_are_snake_case_without_renaming_public_inputs():
    pseudo = _panel() + 'Array=ctl_values.t\nNumeric=Array[0]*2.0\nNumeric.connectTo(ctl_result.t)\n'
    module = _module(pseudo)
    before = module_to_dict(module)
    namespace, source = _generated(module)
    assert namespace['Calculation']([1.5]) == 3.0
    assert 'def Calculation(values:' in source
    assert 'Array =' not in source and 'Numeric =' not in source
    assert module_to_dict(module) == before


def test_generated_i32_array_and_unary_boundaries():
    import pytest

    panel = '''\
ctl_values=panel.addArray(label="values",is_indicator=False,dim=1,dtype="I32")
ctl_result=panel.addArray(label="result",is_indicator=True,dim=1,dtype="I32")
'''
    namespace, _ = _generated(_module(panel + 'x=ctl_values.t+1\nx.connectTo(ctl_result.t)\n'))
    values = [2147483647, -2147483648]
    assert namespace['Calculation'](values) == [-2147483648, -2147483647]
    assert values == [2147483647, -2147483648]
    assert namespace['Calculation']([]) == []

    scalar_panel = panel.replace('ctl_result=panel.addArray(label="result",is_indicator=True,dim=1,dtype="I32")',
                                 'ctl_result=panel.addNumericControl(label="result",is_indicator=True,dtype="I32")')
    namespace, _ = _generated(_module(scalar_panel + 'x=-ctl_values.t[0]\nx.connectTo(ctl_result.t)\n'))
    assert namespace['Calculation']([-2147483648]) == -2147483648

    namespace, _ = _generated(_module(panel.replace('dtype="I32"', 'dtype="double"')
                                      + 'x=ctl_values.t+[1.0]\nx.connectTo(ctl_result.t)\n'))
    with pytest.raises(ValueError, match='matching dimensions'):
        namespace['Calculation']([1.0, 2.0])


# Explicit source support is independent of real VI/runner/oracle qualification.
import pytest


def _source_ledger_text(boolean=False):
    output = ('ctl_result=panel.addBooleanControl(label="result",is_indicator=True)\n'
              if boolean else
              'ctl_result=panel.addNumericControl(label="result",is_indicator=True,dtype="I32")\n')
    return ('# source ledger fixture: no VI execution\n'
            'ctl_x=panel.addNumericControl(label="x",is_indicator=False,dtype="I32")\n'
            + output + ('value=ctl_x.t>0\n' if boolean else 'value=ctl_x.t+1\n')
            + 'value.connectTo(ctl_result.t)\n')


def _source_ledger_module(source=None):
    from lv_trans.ir.source_ledger import SourceTextProfile, source_text_support
    source = _source_ledger_text() if source is None else source
    with source_text_support(SourceTextProfile()):
        return _module(source, 'result=vibridge.subvi("Calculation.vi", x)[0]')


@pytest.mark.parametrize("boolean", [False, True])
@pytest.mark.parametrize("target", ["python", "c"])
def test_source_ledger_actual_backends_cover_source_and_final_bytes(boolean, target):
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.codegen import generate_from_ir
    from lv_trans.ir.source_ledger import check_result, source_plan
    module = _source_ledger_module(_source_ledger_text(boolean))
    source, header, quality, lowering = generate_from_ir(module, [], TargetLanguage(target))
    check_result(module, quality, source, header)
    receipt = quality["source_operation_ledger"]
    assert receipt["records"] == source_plan(module.pseudo_source)["records"]
    assert len(receipt["emitted_operation_ids"]) == 2
    assert receipt["qualification"] == "text-completeness-only"
    assert lowering.status == "SUCCESS"
    if target == "c":
        assert ("lv_i32_add" in source) if not boolean else ("> 0" in source)
        assert quality["abi"] == "lv-typed-values-v1"
        assert "lv_i32_add" in header
    else:
        namespace = {}
        exec(compile(source, "<isolated-generated-function>", "exec"), namespace)
        assert namespace["Calculation"](2147483647) == (True if boolean else -2147483648)


@pytest.mark.parametrize("extra", [
    "VI.unrecognised_effect()", "from os import system", "x=unknown()",
    "value=value", "value=1", "value=ctl_x.t/2", "value=-1",
    "value=ctl_x.t and True", "value=ctl_x.t<False", "pass",
    "value=1; other=2", "value=(\n1)", "value=ctl_result.t",
])
def test_source_ledger_rejects_unknown_duplicate_and_unrepresented_effects(extra):
    from lv_trans.ir.source_ledger import SourceLedgerError
    source = _source_ledger_text().replace("value.connectTo", extra + "\nvalue.connectTo")
    with pytest.raises(SourceLedgerError):
        _source_ledger_module(source)


@pytest.mark.parametrize("mutation", ["drop", "duplicate", "type", "operator", "output", "new_effect", "source"])
def test_source_ledger_revalidates_real_ir_after_passes(mutation):
    from lv_trans.codegen import generate_from_ir
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.ir.source_ledger import SourceLedgerError
    module = _source_ledger_module()
    if mutation == "drop":
        module.body.pop(0)
    elif mutation == "duplicate":
        module.body.append(module.body[0])
    elif mutation == "type":
        module.body[0].attrs["expression"]["type"]["kind"] = "DBL"
    elif mutation == "operator":
        module.body[0].attrs["expression"]["operator"] = "-"
    elif mutation == "output":
        module.execution_outputs["result"]["name"] = "x"
    elif mutation == "new_effect":
        module.body[0].attrs["call_expression"] = {}
    else:
        module.pseudo_source += "# changed\n"
    with pytest.raises(SourceLedgerError):
        generate_from_ir(module, [], TargetLanguage.PYTHON)


@pytest.mark.parametrize("target", ["python", "c"])
def test_source_ledger_detects_actual_emitter_omission(monkeypatch, target):
    from lv_trans.codegen import generate_from_ir
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.ir.source_ledger import SourceLedgerError
    emitter = TypedPythonEmitter if target == "python" else TypedCEmitter
    monkeypatch.setattr(emitter, "nodes", lambda *args: None)
    with pytest.raises(SourceLedgerError, match="omitted/duplicated"):
        generate_from_ir(_source_ledger_module(), [], TargetLanguage(target))


@pytest.mark.parametrize("target", ["python", "c"])
def test_source_ledger_rejects_post_emission_format_rewrite(monkeypatch, target):
    from lv_trans.codegen import generate_from_ir
    from lv_trans.codegen import readability_plan
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.ir.source_ledger import SourceLedgerError
    original = readability_plan.format_source
    def changed(source, target):
        source, diagnostic = original(source, target)
        return source + "\n", diagnostic
    monkeypatch.setattr(readability_plan, "format_source", changed)
    with pytest.raises(SourceLedgerError, match="bytes changed"):
        generate_from_ir(_source_ledger_module(), [], TargetLanguage(target))


def test_source_ledger_codec_loss_cannot_claim_profile_and_scope_resets():
    from lv_trans.ir.source_ledger import SourceTextProfile, SourceLedgerError, source_text_support, active_profile
    from lv_trans.codegen import generate_from_ir
    from lv_trans.bridge.agent import TargetLanguage
    module = _source_ledger_module()
    decoded = module_from_dict(module_to_dict(module))
    assert active_profile() is None
    with source_text_support(SourceTextProfile()):
        with pytest.raises(SourceLedgerError, match="bound IR"):
            generate_from_ir(decoded, [], TargetLanguage.PYTHON)
    assert active_profile() is None


def test_source_ledger_legacy_unknown_statement_remains_separate_compatibility_domain():
    source = _source_ledger_text().replace("value.connectTo", "VI.unrecognised_effect()\nvalue.connectTo")
    module = _module(source, 'result=vibridge.subvi("Calculation.vi", x)[0]')
    assert module.dataflow_status == "complete"
    assert not hasattr(module, "_source_text_profile")


def test_source_ledger_real_single_consumer_and_unknown_source_block(tmp_path):
    from lv_trans.ai.service import AiRuntime
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.ir.source_ledger import SourceTextProfile
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.ai.client import AiClient, AiConfig
    runtime = AiRuntime(False, False, False, AiClient(AiConfig(enabled=False)))
    app = compose_conversion(ai_runtime=runtime, source_text_profile=SourceTextProfile())
    pipeline = SingleVIPipeline(output_dir=tmp_path / "valid", ai_runtime=runtime,
                                conversion_application=app, use_llm_codegen=False)
    vi = tmp_path / "Calculation.vi"
    vi.write_bytes(b"inert source identity; never a real VI")
    fence = chr(96) * 3
    info = '#Function Prototype#\n' + fence + 'python\nresult=vibridge.subvi("Calculation.vi", x)[0]\n' + fence
    result = pipeline.run(vi, pseudo=_source_ledger_text(), subvi_info=info, emit_c=True)
    assert not result.errors, result.errors
    assert result.source_file and Path(result.source_file).is_file()
    assert result.validation["artifacts"]["c"]["abi"] == "lv-typed-values-v1"
    bad = SingleVIPipeline(output_dir=tmp_path / "invalid", ai_runtime=runtime,
                           conversion_application=app.child(), use_llm_codegen=False)
    text = _source_ledger_text().replace("value.connectTo", "VI.unrecognised_effect()\nvalue.connectTo")
    from lv_trans.ir.source_ledger import SourceLedgerError
    with pytest.raises(SourceLedgerError, match="unknown source call"):
        bad.run(vi, pseudo=text, subvi_info=info, emit_c=True)
    assert not list((tmp_path / "invalid").rglob(Path(result.source_file).name))
    assert not list((tmp_path / "invalid").rglob("*.c"))


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("literal", ["99", "__import__('os').system('no')", "True", "1+0"])
def test_source_ledger_literal_spelling_is_not_an_unchecked_emitter_escape(target, literal):
    from lv_trans.codegen import generate_from_ir
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.ir.source_ledger import SourceLedgerError
    module = _source_ledger_module()
    module.body[0].attrs["expression"]["args"][1]["literal"] = literal
    with pytest.raises(SourceLedgerError, match="literal"):
        generate_from_ir(module, [], TargetLanguage(target))


def test_source_ledger_bound_module_cannot_downgrade_when_actual_pass_loses_profile(monkeypatch):
    from lv_trans.codegen import readability_plan, generate_from_ir
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.ir.source_ledger import SourceLedgerError
    monkeypatch.setattr(readability_plan, "optimize",
                        lambda module: module_from_dict(module_to_dict(module)))
    with pytest.raises(SourceLedgerError, match="bound IR"):
        generate_from_ir(_source_ledger_module(), [], TargetLanguage.PYTHON)


@pytest.mark.parametrize("target", ["python", "c"])
def test_source_ledger_rejects_external_generated_dependencies(target):
    from lv_trans.codegen import generate_from_ir
    from lv_trans.bridge.agent import TargetLanguage
    with pytest.raises(ValueError, match="external generated dependencies"):
        generate_from_ir(_source_ledger_module(), [object()], TargetLanguage(target))


def _source_ledger_two_outputs():
    return _source_ledger_text().replace(
        "value=ctl_x.t+1",
        'ctl_second=panel.addNumericControl(label="second",is_indicator=True,dtype="I32")\nvalue=ctl_x.t+1'
    ) + "value.connectTo(ctl_second.t)\n"


def _source_ledger_two_output_module():
    from lv_trans.ir.source_ledger import SourceTextProfile, source_text_support
    with source_text_support(SourceTextProfile()):
        return _module(_source_ledger_two_outputs(),
                       'result,second=vibridge.subvi("Calculation.vi", x)')


def test_source_ledger_actual_c_cannot_hide_one_omitted_output(monkeypatch):
    from lv_trans.codegen import generate_from_ir
    from lv_trans.codegen.typed_c import TypedCEmitter
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.ir.source_ledger import SourceLedgerError
    original = TypedCEmitter.emit
    def emit(self, line, *args):
        if line.startswith("*out_result ="):
            return
        return original(self, line, *args)
    monkeypatch.setattr(TypedCEmitter, "emit", emit)
    with pytest.raises(SourceLedgerError, match="output projection emitted no assignment"):
        generate_from_ir(_source_ledger_two_output_module(), [], TargetLanguage.C)


@pytest.mark.parametrize("change", ["terminals", "output_slots"])
def test_source_ledger_preserves_actual_connector_order_and_slots(change):
    from lv_trans.codegen import generate_from_ir
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.ir.source_ledger import SourceLedgerError
    module = _source_ledger_two_output_module()
    if change == "terminals":
        module.terminals.reverse()
    else:
        module.output_slots["result"] = 1
    with pytest.raises(SourceLedgerError, match="interface order/slot"):
        generate_from_ir(module, [], TargetLanguage.PYTHON)


@pytest.mark.parametrize("target", ["python", "c"])
def test_source_ledger_actual_assignment_cannot_be_replaced_by_other_emission(monkeypatch, target):
    from lv_trans.codegen import generate_from_ir
    from lv_trans.codegen.typed_python import TypedPythonEmitter
    from lv_trans.codegen.typed_c import TypedCEmitter
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.ir.source_ledger import SourceLedgerError
    kind = TypedPythonEmitter if target == "python" else TypedCEmitter
    original = kind.emit
    def emit(self, line, *args):
        if line.startswith("value ="):
            return original(self, "# omitted" if target == "python" else "(void)0;", *args)
        return original(self, line, *args)
    monkeypatch.setattr(kind, "emit", emit)
    with pytest.raises(SourceLedgerError, match="emitted no assignment"):
        generate_from_ir(_source_ledger_module(), [], TargetLanguage(target))


@pytest.mark.parametrize("change", ["repair", "disk"])
def test_source_ledger_single_final_recording_rejects_changed_bytes(tmp_path, monkeypatch, change):
    from lv_trans.ai.service import AiRuntime
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.ir.source_ledger import SourceTextProfile, SourceLedgerError
    from lv_trans.pipeline import single_vi
    runtime = AiRuntime(False, False, False, AiClient(AiConfig(enabled=False)))
    app = compose_conversion(ai_runtime=runtime, source_text_profile=SourceTextProfile())
    pipeline = single_vi.SingleVIPipeline(output_dir=tmp_path / "output", ai_runtime=runtime,
                                         conversion_application=app, use_llm_codegen=False)
    vi = tmp_path / "Calculation.vi"
    vi.write_bytes(b"inert")
    fence = chr(96) * 3
    info = '#Function Prototype#\n' + fence + 'python\nresult=vibridge.subvi("Calculation.vi", x)[0]\n' + fence
    if change == "repair":
        monkeypatch.setattr(single_vi, "exec_python_file", lambda *a, **k: dict(run_ok=False, error="controlled"))
        monkeypatch.setattr(single_vi, "try_auto_fix", lambda source, result: source + "\n")
    else:
        original = pipeline._validate_single_artifacts
        def validate(work):
            original(work)
            with Path(work.out_path).open("ab") as stream:
                stream.write(b"\n")
        monkeypatch.setattr(pipeline, "_validate_single_artifacts", validate)
    with pytest.raises(SourceLedgerError, match="bytes changed"):
        pipeline.run(vi, pseudo=_source_ledger_text(), subvi_info=info, run_exec=change == "repair")


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("failure", ["", "unknown", "write"])
def test_source_ledger_actual_batch_uses_real_frontend_and_codegen(tmp_path, monkeypatch, target, failure):
    from lv_trans.ai.service import resolve_ai_runtime
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.composition.conversion import compose_conversion
    from lv_trans.ir.source_ledger import SourceTextProfile
    from lv_trans.batch.orchestrator import BatchConverter
    from lv_trans.bridge.agent import ConversionResult, TargetLanguage
    from test_batch_resume import FakeAgent
    class TextAgent(FakeAgent):
        def extract(self, task):
            self.calls.append(task)
            text = _source_ledger_text()
            if failure == "unknown":
                text = text.replace("value.connectTo", "VI.unrecognised_effect()\nvalue.connectTo")
            fence = chr(96) * 3
            info = '#Function Prototype#\n' + fence + 'python\nresult=vibridge.subvi("Calculation.vi", x)[0]\n' + fence
            return ConversionResult(vi_path=str(task.vi_path), target=task.target.value,
                                    pseudo_code=text, subvi_info=info)
    monkeypatch.setenv("LV_AGENT_PARSE_WORKERS", "1")
    root = tmp_path / "vis"
    root.mkdir()
    (root / "Calculation.vi").write_bytes(b"inert; not a real VI")
    runtime = resolve_ai_runtime(AiClient(AiConfig(enabled=False)), use_ai=False)
    app = compose_conversion(ai_runtime=runtime, source_text_profile=SourceTextProfile())
    converter = BatchConverter(agent=TextAgent(), ai_runtime=runtime, max_retries=1, resume=True)
    converter.bind_conversion_application(app)
    if failure == "write":
        write = converter._write_sources
        def corrupt(*args):
            path, header = write(*args)
            path.write_bytes(path.read_bytes() + b"\n")
            return path, header
        monkeypatch.setattr(converter, "_write_sources", corrupt)
    result = converter.convert_folder(root, TargetLanguage(target), tmp_path / "output")
    assert result.total == 1
    if failure:
        assert result.failed == 1
        assert ("unknown source call" if failure == "unknown" else "bytes changed") in result.items[0].message
        assert not result.items[0].source_file
    else:
        assert result.failed == 0, result.items[0].message
        item = result.items[0]
        assert item.source_file and Path(item.source_file).is_file()
        assert item.producer != "reused"
        if target == "c":
            assert "lv_i32_add" in Path(item.source_file).read_text(encoding="utf-8")


def test_source_ledger_c_output_requires_actual_expression_staging(monkeypatch):
    from lv_trans.codegen import generate_from_ir
    from lv_trans.codegen.typed_c import TypedCEmitter
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.ir.source_ledger import SourceLedgerError
    original = TypedCEmitter.emit
    def emit(self, line, *args):
        if line.startswith("lv_output_") and " = value;" in line:
            return
        return original(self, line, *args)
    monkeypatch.setattr(TypedCEmitter, "emit", emit)
    with pytest.raises(SourceLedgerError, match="staging"):
        generate_from_ir(_source_ledger_two_output_module(), [], TargetLanguage.C)


@pytest.mark.parametrize("target", ["python", "c"])
def test_source_ledger_rejects_cross_component_receipt_with_identical_source(target):
    from lv_trans.codegen import generate_from_ir
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.ir.source_ledger import SourceTextProfile, SourceLedgerError, source_text_support, check_result
    module = _source_ledger_module()
    fence = chr(96) * 3
    info = '#Function Prototype#\n' + fence + 'python\nresult=vibridge.subvi("Other.vi", x)[0]\n' + fence
    with source_text_support(SourceTextProfile()):
        other = build_module_from_pseudo(Path("Other.vi"), module.pseudo_source, info, SDKLibrary())
    source, header, quality, _ = generate_from_ir(other, [], TargetLanguage(target))
    check_result(other, quality, source, header)
    with pytest.raises(SourceLedgerError, match="missing/stale source accounting"):
        check_result(module, quality, source, header)


@pytest.mark.parametrize("literal", ["1_0", "0o12", "0b1010", "0xA"])
@pytest.mark.parametrize("target", ["python", "c"])
def test_source_ledger_i32_python_spellings_have_valid_canonical_c_emission(literal, target):
    from lv_trans.codegen import generate_from_ir
    from lv_trans.bridge.agent import TargetLanguage
    module = _source_ledger_module(_source_ledger_text().replace("ctl_x.t+1", "ctl_x.t+" + literal))
    source, header, quality, _ = generate_from_ir(module, [], TargetLanguage(target))
    if target == "c":
        assert "lv_i32_add(x, 10)" in source
    else:
        namespace = {}
        exec(compile(source, "<isolated-literal-function>", "exec"), namespace)
        assert namespace["Calculation"](1) == 11
