"""Typed C algorithms are compiled, linked and called against independent oracles."""
from pathlib import Path

import pytest

from lv_trans.bridge.agent import TargetLanguage
from lv_trans.codegen import generate_from_ir
from lv_trans.ir.ast_builder import subvis_from_sdk
from lv_trans.ir.serialize import module_to_dict
from lv_trans.pipeline.ir_stage import build_module_from_pseudo
from lv_trans.sdk import SDKLibrary
from test_c_typed_runtime import compile_and_run


def _module(pseudo, prototype='result=vibridge.subvi("Calculation.vi", values)[0]', sdk=None, path=None):
    info = '#Function Prototype#\n```python\n' + prototype + '\n```'
    module = build_module_from_pseudo(path or Path('Calculation.vi'), pseudo, info, sdk or SDKLibrary())
    assert module.dataflow_status == 'complete', module.dataflow_diagnostics
    return module


def _generated(module, subvis=()):
    source, header, quality, lowering = generate_from_ir(module, list(subvis), TargetLanguage.C)
    assert lowering.status == 'SUCCESS', lowering.to_dict()
    assert quality['readability']['contract']['violations'] == []
    assert quality['readability']['contract']['status'] == 'not_verified'
    assert quality['abi'] == 'lv-typed-values-v1'
    return source, header


def _panel():
    return '''\
ctl_values=panel.addArray(label="values",is_indicator=False,dim=1,dtype="double")
ctl_result=panel.addNumericControl(label="result",is_indicator=True,dtype="double")
'''


@pytest.mark.parametrize('indexed', [False, True])
def test_legacy_scalar_subvi_outputs_compile_and_run(tmp_path, indexed):
    from lv_trans.ai.client import AiClient, AiConfig
    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.types.naming import vi_to_function_name

    child, parent = tmp_path / 'ChildScalar.vi', tmp_path / 'ParentScalar.vi'
    for path in (child, parent):
        path.write_bytes(b'offline VI placeholder')
    panel = ('ctl_Input=panel.addNumericControl(label="Input",is_indicator=False,dtype="double")\n'
             'ctl_Output=panel.addNumericControl(label="Output",is_indicator=True,dtype="double")\n')
    child_panel = panel + 'ctl_Other=panel.addNumericControl(label="Other",is_indicator=True,dtype="double")\n'
    child_info = '#Function Prototype#\n```python\nOutput,Other=vibridge.subvi(r"' + str(child) + '",Input)\n```'
    child_pseudo = child_panel + ('first=ctl_Input.t+1\nfirst.connectTo(ctl_Output.t)\n'
                                  'second=ctl_Input.t*2\nsecond.connectTo(ctl_Other.t)\n')
    call = 'vibridge.subvi(r"' + str(child) + '",ctl_Input.t)'
    parent_pseudo = panel + ('value=' + call + '[1]\n' if indexed else
                            'first,second=' + call + '\nvalue=first+second\n')
    parent_pseudo += 'value.connectTo(ctl_Output.t)\n'
    parent_info = '#Function Prototype#\n```python\nOutput=vibridge.subvi(r"' + str(parent) + '",Input)[0]\n```'
    pipeline = SingleVIPipeline(output_dir=tmp_path / 'generated', ai_client=AiClient(AiConfig()), use_ai=False)
    generated = [pipeline.run(path, pseudo=pseudo, subvi_info=info, use_fixture=False, emit_c=True)
                 for path, pseudo, info in [(child, child_pseudo, child_info),
                                           (parent, parent_pseudo, parent_info)]]
    files = {}
    for result in generated:
        assert not result.errors
        artifact = result.validation['artifacts']['c']
        assert artifact['lowering'] == 'NOT_VERIFIED'
        assert artifact['compile'] == artifact['runtime'] == 'not_run'
        assert artifact['behavior'] == 'not_verified'
        for key in ('source_file', 'header_file'):
            path = Path(artifact[key])
            files[path.name] = path.read_text(encoding='utf-8')
    function = vi_to_function_name(parent, TargetLanguage.C)
    expected = 'values[i]*2' if indexed else 'values[i]*3+1'
    compile_and_run('''#include "%s.h"
int main(void) {
    double values[] = {-3.0, 0.0, 1.5};
    for (int i = 0; i < 3; ++i) {
        double output = 0;
        %s(values[i], &output);
        if (output != %s) return 1;
    }
    return 0;
}
''' % (function, function, expected), files)
    metadata = pipeline.sdk.get_converted_function(str(child))
    assert metadata['c_call_contract']['abi'] == 'legacy-scalar-v1'
    assert 'c' not in metadata['target_abis']


def _legacy_scalar_call(tmp_path):
    from lv_trans.ir.nodes import IrModule, IrNodeKind, TypedIrNode
    from lv_trans.ir.type_codec import terminal_to_dict, type_to_dict
    from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection
    from lv_trans.registry import ConvertedVI

    typ = LvType(LvTypeKind.DBL)
    pin = Terminal('Input', TerminalDirection.INPUT, typ)
    outputs = [Terminal(name, TerminalDirection.OUTPUT, typ) for name in ('Output', 'Other')]
    callee = tmp_path / 'Callee.vi'
    contract = dict(abi='legacy-scalar-v1', vi_path=str(callee), symbol='Callee', mode='function',
                    return_type='void', terminals=[terminal_to_dict(t) for t in [outputs[0], pin, outputs[1]]])
    call = TypedIrNode(IrNodeKind.CALL, attrs=dict(call_kind='subvi', subvi_path=str(callee),
        callee_fn='python_alias', resolved=True, args='ctl_Input.t', index_suffix='1', targets=['value'],
        c_call_contract=contract, call_expression=dict(c_abi='legacy-scalar-v1', args=[dict(type=type_to_dict(typ))],
            return_arity=2, generated_slot=1, all_return_types=[type_to_dict(typ), type_to_dict(typ)],
            types=[type_to_dict(typ)])))
    module = IrModule(str(tmp_path / 'Caller.vi'), 'Caller', 'function', terminals=[pin, outputs[0]],
        body=[call, TypedIrNode(IrNodeKind.RAW, attrs=dict(text='value.connectTo(ctl_Output.t)'))])
    record = ConvertedVI(str(callee), 'Callee', 'python_alias', 'python', 'unused.py', header_file='Callee.h')
    return module, record, call


def test_legacy_c_call_uses_declared_order_symbol_and_collision_free_temporaries(tmp_path):
    from lv_trans.codegen.c_gen import CGenerator
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    module, record, call = _legacy_scalar_call(tmp_path)
    module.body.insert(0, TypedIrNode(IrNodeKind.ASSIGN, attrs=dict(target='lv_call_result_1', value='1.0')))
    call.attrs['args'] = 'ctl_Input.t+lv_call_result_1'
    header, source = CGenerator().generate(module, [record])
    assert 'python_alias(' not in source
    assert 'lv_call_result_1_value' in source
    compile_and_run('''#include "Caller.h"
int main(void) {
    double output = 0;
    Caller(3.0, &output);
    return output != 8.0;
}
''', {'Caller.h': header, 'Caller.c': source,
      'Callee.h': 'void Callee(double *output, double input, double *other);\n',
      'Callee.c': 'void Callee(double *output, double input, double *other) {*output=input+1; *other=input*2;}\n'})


@pytest.mark.parametrize('damage', ['missing', 'path', 'symbol', 'mode', 'nonvoid', 'abi', 'inout',
    'composite', 'duplicate_pin', 'numeric_name', 'arg_shape', 'arity', 'bool_slot', 'slot', 'types',
    'args', 'input_type', 'public_target', 'header'])
def test_legacy_c_subvi_rejects_unproven_call_contract(tmp_path, damage):
    from lv_trans.codegen.c_gen import CGenerator

    module, record, node = _legacy_scalar_call(tmp_path)
    contract, call = node.attrs['c_call_contract'], node.attrs['call_expression']
    if damage == 'missing': node.attrs.pop('c_call_contract')
    elif damage == 'path': contract['vi_path'] = str(tmp_path / 'elsewhere' / 'Callee.vi')
    elif damage == 'symbol': contract['symbol'] = 'python_alias'
    elif damage == 'mode': contract['mode'] = 'object'
    elif damage == 'nonvoid': contract['return_type'] = 'double'
    elif damage == 'abi': contract['abi'] = 'lv-typed-values-v1'
    elif damage == 'inout': contract['terminals'][0]['direction'] = 'input_output'
    elif damage == 'composite': contract['terminals'][0]['type_details']['kind'] = 'Array'
    elif damage == 'duplicate_pin': contract['terminals'][1]['name'] = 'Output'
    elif damage == 'numeric_name': contract['terminals'][1]['name'] = 1
    elif damage == 'arg_shape': call['args'] = [1]
    elif damage == 'arity': call['return_arity'] = 1
    elif damage == 'bool_slot': call['generated_slot'] = True
    elif damage == 'slot': call['generated_slot'] = 2
    elif damage == 'types': call['types'] = []
    elif damage == 'args': call['args'] = []
    elif damage == 'input_type': call['args'][0]['type']['kind'] = 'I32'
    elif damage == 'public_target': node.attrs['targets'] = ['input']
    else: record.header_file = 'Unrelated.h'
    generator = CGenerator()
    _, source = generator.generate(module, [record])
    assert 'UNLOWERED: SubVI lacks a compatible scalar C call contract' in source
    assert 'Callee(' not in source
    assert generator.last_lowering_report.has_unlowered


def test_c_generated_inline_constant_and_sequential_sum():
    placeholder = _module(_panel() + 'main_diagram.NumericConstant(0.000000,dtype="double").t.connectTo(ctl_result.t)\n')
    source, header = _generated(placeholder)
    compile_and_run(r'''
#include "Calculation.h"
#define CHECK(condition) do { if (!(condition)) return __LINE__; } while (0)
int main(void) {
    double values[] = {NAN, INFINITY, -2.0};
    lv_array_dbl input = {values, 3, 1, {3}, false};
    double result = -1.0;
    CHECK(Calculation(&input, &result) == LV_OK && result == 0.0);
    CHECK(isnan(values[0]) && isinf(values[1]) && values[2] == -2.0);
    input.data = NULL; input.length = 0; input.dimensions[0] = 0;
    CHECK(Calculation(&input, &result) == LV_OK && result == 0.0);
    input.length = 1;
    CHECK(Calculation(&input, &result) == LV_SHAPE_ERROR && result == 0.0);
    return 0;
}
''', {'Calculation.h': header, 'Calculation.c': source})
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
    source, header = _generated(summation)
    compile_and_run(r'''
#include "Calculation.h"
#define CHECK(condition) do { if (!(condition)) return __LINE__; } while (0)
int main(void) {
    double cases[4][3] = {{0, 0, 0}, {1.5, 0, 0}, {-3.5, 7.25, -1.5}, {1e16, 1.0, -1e16}};
    size_t lengths[] = {0, 1, 3, 3};
    for (size_t item = 0; item < 4; ++item) {
        lv_array_dbl input = {cases[item], lengths[item], 1, {lengths[item]}, false};
        double expected = 0.0, result = -1.0;
        for (size_t index = 0; index < lengths[item]; ++index) expected = cases[item][index] + expected;
        CHECK(Calculation(&input, &result) == LV_OK && result == expected);
    }
    return 0;
}
''', {'Calculation.h': header, 'Calculation.c': source})


_BUILD_ARRAY = '''\
ctl_a=panel.addArray(label="a",is_indicator=False,dim=1,dtype="I32",data=[1])
ctl_b=panel.addArray(label="b",is_indicator=False,dim=1,dtype="I32",data=[2,3,4])
ctl_c=panel.addArray(label="c",is_indicator=False,dim=1,dtype="I32",data=[5,6,7])
ctl_concat=panel.addArray(label="concat",is_indicator=True,dim=1,dtype="I32")
ctl_stack=panel.addArray(label="stack",is_indicator=True,dim=2,dtype="I32")
x=viarray.build_array(ctl_a.t,ctl_b.t,ctl_c.t)
y=viarray.stack_array(ctl_a.t,ctl_b.t,ctl_c.t)
x.connectTo(ctl_concat.t)
y.connectTo(ctl_stack.t)
'''


def test_c_generated_panel_adapter_rectangular_empty_and_unequal_arrays():
    module = _module(_BUILD_ARRAY, 'vibridge.subvi("Calculation.vi",)')
    source, header = _generated(module)
    assert module.terminals == []
    compile_and_run(r'''
#include "Calculation.h"
#define CHECK(condition) do { if (!(condition)) return __LINE__; } while (0)
int main(void) {
    int32_t a[] = {1, 2}, b[] = {2, 3, 4}, c[] = {5, 6, 7};
    size_t lengths[4][3] = {{1, 3, 3}, {0, 0, 0}, {2, 0, 1}, {2, 2, 2}};
    for (size_t item = 0; item < 4; ++item) {
        lv_array_i32 inputs[] = {
            {a, lengths[item][0], 1, {lengths[item][0]}, false},
            {b, lengths[item][1], 1, {lengths[item][1]}, false},
            {c, lengths[item][2], 1, {lengths[item][2]}, false}};
        lv_array_i32 concat = {0}, stack = {0};
        CHECK(Calculation_panel(&inputs[0], &inputs[1], &inputs[2], &concat, &stack) == LV_OK);
        size_t width = 0, total = 0;
        for (size_t row = 0; row < 3; ++row) {
            if (lengths[item][row] > width) width = lengths[item][row];
            total += lengths[item][row];
        }
        CHECK(concat.rank == 1 && concat.length == total && stack.rank == 2);
        CHECK(stack.dimensions[0] == 3 && stack.dimensions[1] == width);
        size_t flat = 0;
        for (size_t row = 0; row < 3; ++row) {
            for (size_t index = 0; index < lengths[item][row]; ++index)
                CHECK(concat.data[flat++] == inputs[row].data[index]);
            for (size_t column = 0; column < width; ++column)
                CHECK(stack.data[row * width + column] == (column < lengths[item][row] ? inputs[row].data[column] : 0));
        }
        lv_array_i32_release(&concat); lv_array_i32_release(&stack);
        CHECK(a[0] == 1 && b[2] == 4 && c[2] == 7);
    }
    CHECK(Calculation() == LV_OK);
    return 0;
}
''', {'Calculation.h': header, 'Calculation.c': source})


def test_c_generated_outputs_are_transactional_on_allocation_failure():
    source, header = _generated(_module(_BUILD_ARRAY, 'vibridge.subvi("Calculation.vi",)'))
    compile_and_run(r'''
#include <stdlib.h>
static size_t allocations = 0, calls = 0, fail_at = 0;
static void *tracked_calloc(size_t count, size_t size) {
    if (++calls == fail_at) return NULL;
    void *result = calloc(count, size);
    if (result) ++allocations;
    return result;
}
static void tracked_free(void *value) { if (value) --allocations; free(value); }
#define LV_CALLOC tracked_calloc
#define LV_FREE tracked_free
#include "generated.inc"
#define CHECK(condition) do { if (!(condition)) return __LINE__; } while (0)
int main(void) {
    int32_t data[] = {1, 2, 3};
    lv_array_i32 input = {data, 3, 1, {3}, false};
    for (fail_at = 1; fail_at <= 4; ++fail_at) {
        calls = 0;
        lv_array_i32 concat = {0}, stack = {0};
        CHECK(Calculation_panel(&input, &input, &input, &concat, &stack) == LV_ALLOCATION_ERROR);
        CHECK(!concat.data && !stack.data && !concat.rank && !stack.rank && allocations == 0);
    }
    calls = 0; fail_at = 0;
    lv_array_i32 concat = {0}, stack = {0};
    CHECK(Calculation_panel(&input, &input, &input, &concat, &concat) == LV_VALUE_ERROR);
    CHECK(allocations == 0 && !concat.data && !concat.rank);
    CHECK(Calculation_panel(&input, &input, &input, &concat, NULL) == LV_VALUE_ERROR);
    CHECK(allocations == 0 && !concat.data && !concat.rank);
    CHECK(Calculation_panel(&input, &input, &input, &concat, &stack) == LV_OK);
    CHECK(allocations == 2);
    CHECK(Calculation_panel(&input, &input, &input, &concat, &stack) == LV_VALUE_ERROR);
    CHECK(allocations == 2 && concat.length == 9 && stack.length == 9);
    lv_array_i32_release(&concat); lv_array_i32_release(&stack);
    CHECK(allocations == 0 && data[0] == 1);
    return 0;
}
''', {'Calculation.h': header, 'generated.inc': source})


def test_c_generated_multiple_bounds_and_simultaneous_shift_updates():
    module = _module('''\
ctl_values=panel.addArray(label="values",is_indicator=False,dim=1,dtype="double")
ctl_other=panel.addArray(label="other",is_indicator=False,dim=1,dtype="double")
ctl_n=panel.addNumericControl(label="n",is_indicator=False,dtype="I32")
ctl_a=panel.addNumericControl(label="a",is_indicator=True,dtype="I32")
ctl_b=panel.addNumericControl(label="b",is_indicator=True,dtype="I32")
ForLoop_1=main_diagram.addForLoop(N=ctl_n.t)
input_a=ForLoop_1.addInput(ctl_values.t,index=True)
input_b=ForLoop_1.addInput(ctl_other.t,index=True)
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
''', 'a,b=vibridge.subvi("Calculation.vi", values,other,n)')
    source, header = _generated(module)
    compile_and_run(r'''
#include "Calculation.h"
#define CHECK(condition) do { if (!(condition)) return __LINE__; } while (0)
int main(void) {
    double data[] = {0, 0, 0};
    lv_array_dbl input = {data, 3, 1, {3}, false};
    lv_array_dbl other = {data, 2, 1, {2}, false};
    int32_t a = 0, b = 0;
    const int32_t counts[] = {-3, 0, 1, 2, 4};
    for (size_t item = 0; item < 5; ++item) {
        int32_t expected_count = counts[item] <= 0 ? 0 : counts[item] > 2 ? 2 : counts[item];
        CHECK(Calculation(&input, &other, counts[item], &a, &b) == LV_OK);
        CHECK(a == (expected_count % 2 ? 2 : 1) && b == (expected_count % 2 ? 1 : 2));
    }
    return 0;
}
''', {'Calculation.h': header, 'Calculation.c': source})


_SINE = '''\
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


def test_c_generated_waveform_matches_math_oracle_and_fixed_1904_clock():
    module = _module(_SINE, 'wave=vibridge.subvi("Calculation.vi", offset,t0,cycles,amplitude,dt,points)[0]')
    source, header = _generated(module)
    assert '6.28319' in source
    compile_and_run(r'''
#include "Calculation.h"
#define CHECK(condition) do { if (!(condition)) return __LINE__; } while (0)
static lv_status fixed_clock(void *user, lv_timestamp *result) { *result = *(const lv_timestamp *)user; return LV_OK; }
int main(void) {
    lv_timestamp fixed = {INT64_C(2082844800), UINT64_C(1) << 63};
    lv_context context = {fixed_clock, &fixed};
    const int32_t counts[] = {-3, 0, 1, 9};
    const double times[] = {-1.0, 0.0, 1904.25};
    for (size_t c = 0; c < 4; ++c) for (size_t t = 0; t < 3; ++t) {
        lv_waveform_dbl waveform = {0};
        CHECK(Calculation_with_context(&context, 1.5, times[t], 2.0, -0.75, 0.125, counts[c], &waveform) == LV_OK);
        CHECK(waveform.dt == 0.125 && waveform.Y.rank == 1 && waveform.Y.length == (counts[c] > 0 ? (size_t)counts[c] : 0));
        CHECK(waveform.t0.seconds == (times[t] < 0 ? fixed.seconds : (int64_t)floor(times[t])));
        CHECK(waveform.t0.fraction == (times[t] < 0 ? fixed.fraction : (uint64_t)ldexp(times[t] - floor(times[t]), 64)));
        for (size_t index = 0; index < waveform.Y.length; ++index) {
            double expected = sin((2.0 / counts[c] * 6.28319) * index) * -0.75 + 1.5;
            CHECK(fabs(waveform.Y.data[index] - expected) <= 1e-12);
        }
        lv_waveform_dbl_release(&waveform);
    }
    lv_waveform_dbl waveform = {0};
    CHECK(Calculation(0.0, 0.0, INFINITY, 1.0, 1.0, 3, &waveform) == LV_OK);
    for (size_t index = 0; index < waveform.Y.length; ++index) CHECK(isnan(waveform.Y.data[index]));
    lv_waveform_dbl_release(&waveform);
    CHECK(Calculation(0.0, NAN, 1.0, 1.0, 1.0, 3, &waveform) == LV_VALUE_ERROR);
    CHECK(!waveform.Y.data && !waveform.Y.rank);
    return 0;
}
''', {'Calculation.h': header, 'Calculation.c': source})


def test_c_subvi_result_does_not_rebind_same_named_public_input(tmp_path):
    # A composite input selects the versioned C ABI; scalar-only VIs retain the legacy ABI.
    panel = _panel()
    child_path = tmp_path / 'Child.vi'
    child = _module(panel + 'x=ctl_values.t[0]*2.0\nx.connectTo(ctl_result.t)\n', path=child_path)
    child_source, child_header = _generated(child)
    sdk = SDKLibrary()
    metadata = module_to_dict(child)
    metadata.update(function_name='Child', source_file=str(tmp_path / 'Child.py'))
    sdk.add_converted_vi(str(child_path), metadata, 'def Child(values):\n    return values[0] * 2.0\n')
    parent = _module(panel + 'values=vibridge.subvi(r"' + str(child_path) + '",ctl_values.t)[0]\n'
                     + 'x=values+ctl_values.t[0]\nx.connectTo(ctl_result.t)\n', sdk=sdk)
    source, header = _generated(parent, subvis_from_sdk(sdk, parent.callees))
    compile_and_run(r'''
#include "Calculation.h"
#define CHECK(condition) do { if (!(condition)) return __LINE__; } while (0)
int main(void) {
    double values[] = {-2.0, 0.0, 1.5};
    for (size_t index = 0; index < 3; ++index) {
        double result = 0.0;
        lv_array_dbl input = {&values[index], 1, 1, {1}, false};
        double original = values[index];
        CHECK(Calculation(&input, &result) == LV_OK);
        CHECK(result == original * 3.0);
        CHECK(values[index] == original);
    }
    return 0;
}
''', {'Calculation.h': header, 'Calculation.c': source, 'Child.h': child_header, 'Child.c': child_source})


def test_c_generated_parent_links_and_calls_actual_child(tmp_path):
    child_path = tmp_path / 'Child.vi'
    child = _module(_panel() + 'main_diagram.NumericConstant(0.000000,dtype="double").t.connectTo(ctl_result.t)\n', path=child_path)
    child_source, child_header = _generated(child)
    sdk = SDKLibrary()
    metadata = module_to_dict(child)
    metadata.update(function_name='Child', source_file=str(tmp_path / 'Child.py'))
    sdk.add_converted_vi(str(child_path), metadata, 'def Child(values):\n    return 0.0\n')
    parent = _module(_panel() + 'value=vibridge.subvi(r"' + str(child_path) + '",ctl_values.t)[0]\nvalue.connectTo(ctl_result.t)\n', sdk=sdk)
    source, header = _generated(parent, subvis_from_sdk(sdk, parent.callees))
    compile_and_run(r'''
#include "Calculation.h"
#define CHECK(condition) do { if (!(condition)) return __LINE__; } while (0)
int main(void) {
    double data[] = {-3.0, 2.0};
    lv_array_dbl input = {data, 2, 1, {2}, false};
    double result = 7.0;
    CHECK(Calculation(&input, &result) == LV_OK && result == 0.0);
    input.data = NULL; input.length = 0; input.dimensions[0] = 0;
    CHECK(Calculation(&input, &result) == LV_OK && result == 0.0);
    return 0;
}
''', {'Calculation.h': header, 'Calculation.c': source, 'Child.h': child_header, 'Child.c': child_source})


def test_i32_boundaries_match_actual_python_and_c_algorithms():
    panel = '''\
ctl_values=panel.addArray(label="values",is_indicator=False,dim=1,dtype="I32")
ctl_result=panel.addNumericControl(label="result",is_indicator=True,dtype="I32")
'''
    cases = [(2147483647, 1), (-2147483648, 1), (65536, 65536), (-2147483648, -1)]
    for operator in ('+', '-', '*'):
        module = _module(panel + 'Numeric=ctl_values.t[0]' + operator + 'ctl_values.t[1]\nNumeric.connectTo(ctl_result.t)\n')
        python, _, _, lowering = generate_from_ir(module, [], TargetLanguage.PYTHON)
        assert lowering.status == 'SUCCESS'
        namespace = {}
        exec(compile(python, '<generated-i32-test>', 'exec'), namespace)
        source, header = _generated(module)
        assert 'Numeric =' not in source
        checks = []
        for left, right in cases:
            mathematical = {'+': left + right, '-': left - right, '*': left * right}[operator]
            expected = (mathematical + (1 << 31)) % (1 << 32) - (1 << 31)
            assert namespace['Calculation']([left, right]) == expected
            checks.append('''{
    int32_t data[] = {%d, %d};
    lv_array_i32 input = {data, 2, 1, {2}, false};
    int32_t result = 0;
    CHECK(Calculation(&input, &result) == LV_OK);
    CHECK(result == %d && data[0] == %d && data[1] == %d);
}''' % (left, right, expected, left, right))
        harness = '#include "Calculation.h"\n#define CHECK(c) do { if (!(c)) return __LINE__; } while (0)\n'
        harness += 'int main(void) {\n' + '\n'.join(checks) + '\nreturn 0;\n}\n'
        # MSVC treats the magnitude 2147483648 as unsigned; retain the exact
        # signed boundary without relying on unary minus on that literal.
        harness = harness.replace('-2147483648', 'INT32_MIN')
        compile_and_run(harness, {'Calculation.h': header, 'Calculation.c': source})
