"""Shared IR/backend contract for the explicitly selected saved-graph bridge."""

from __future__ import annotations

import ast
import json

import pytest

from lv_trans.codegen.c_gen import CGenerator
from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.codegen.python_runtime import emit_runtime
from lv_trans.saved_graph.saved_graph_ir import build_saved_graph_module, saved_type
from lv_trans.ir.nodes import IrNodeKind, TypedIrNode, walk_ir_nodes
from lv_trans.ir.serialize import compute_ir_hash, module_from_dict, module_to_dict
from lv_trans.ir.structured_program import validate_expression, validate_program
from lv_trans.ir.type_codec import type_from_dict, type_to_dict

pytestmark = pytest.mark.contract

SOURCE = '''from typing import NamedTuple
class Result(NamedTuple):
    array_out: list
    json_string: str
def fixture(array_in=None):
    result = list(array_in or [])
    for index, value in enumerate([1, 2, 3]):
        if index == 2:
            break
        result.append(value * 2)
    picked = [x for x in result if x >= 0]
    return Result(array_out=picked, json_string="panel only")
'''


def fixture(source=SOURCE):
    pane = [
        {"arg_name": "array_in", "direction": "input", "slot": 1,
         "type": ["array", 1, ["numeric", "NumInt32"]]},
        {"arg_name": "array_out", "direction": "output", "slot": 0,
         "type": ["array", 1, ["numeric", "NumInt32"]]},
        {"arg_name": "json_string", "direction": "output", "slot": None,
         "type": ["string", "String"]},
    ]
    graph = {"sha256": "a" * 64, "module": "fixture", "calls": [
        {"callee": "Active.vi", "frame_scope": "enabled"},
        {"callee": "Disabled.vi", "frame_scope": "disabled"},
    ]}
    return build_saved_graph_module("Fixture.vi", graph, ast.parse(source), pane,
                                    source_sha256="a" * 64)


def emit(module):
    generator = PythonGenerator()
    source, _ = generator.generate(module, [])
    assert generator.last_quality_report["readability"]["contract"]["status"] == "passed"
    namespace = {}
    exec(compile(source, "<shared IR regression>", "exec"), namespace)
    return namespace


def test_workbench_c_contract_uses_saved_labels_and_independent_compile_evidence(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from lv_trans.saved_graph import c_verification

    module = fixture()
    bindings = module.body[0].attrs["connector_bindings"]
    next(b for b in bindings if b["direction"] == "output" and b["slot"] is not None)["public_name"] = "out}value"
    header, source = CGenerator().generate(module, [])
    header_file = tmp_path / "Fixture.h"
    source_file = tmp_path / "Fixture.c"
    header_file.write_text(header, encoding="utf-8")
    source_file.write_text(source, encoding="utf-8")
    artifact = {"source_file": str(source_file), "header_file": str(header_file), "compile": "not_run"}
    monkeypatch.setattr(c_verification, "_windows_compiler", lambda: None)
    workspace = SimpleNamespace(path=tmp_path)
    c_verification.verify_saved_c(module, artifact, workspace)
    assert artifact["contract"]["status"] == "passed"
    assert artifact["compile"] == "not_run"

    source_file.write_text(source.replace('"out}value"', '"different"'), encoding="utf-8")
    c_verification.verify_saved_c(module, artifact, workspace)
    assert artifact["contract"]["status"] == "failed"
    assert artifact["contract"]["violations"] == ["public connector outputs differ from saved slots"]


def test_checked_model_view_retains_logic_and_original_reference(monkeypatch):
    from lv_trans._vendor import ast_compat
    from lv_trans.agent.report_pages import analysis_logic

    ir = module_to_dict(fixture())
    document = {"representation": "saved-graph-ir-json", "ir": ir}
    raw = json.dumps(document, indent=2)

    label, view = analysis_logic("Fixture.vi", raw)
    assert "/ir/body/0/attrs/saved_graph" in label and "a" * 64 in label
    assert '["output",null,"json_string"]' in view and len(view + label) < len(raw)
    source, _ = PythonGenerator().generate(module_from_dict(ir), [])
    assert ast.dump(ast.parse(view)) == ast.dump(ast.parse(source))
    assert analysis_logic("Other.vi", raw)[1] == ""
    assert analysis_logic("Fixture.vi", raw, degraded=True)[1] == raw

    # Even a syntactically valid rewrite must preserve the complete tree.
    monkeypatch.setattr(ast_compat, "unparse", lambda tree: "pass")
    assert analysis_logic("Fixture.vi", raw)[1] == raw
    monkeypatch.undo()
    ir["body"][0]["attrs"]["saved_graph"]["calls"].clear()
    altered = json.dumps(document)
    assert analysis_logic("Fixture.vi", altered)[1] == altered
    assert json.loads(raw)["ir"]["body"][0]["attrs"]["saved_graph"]["calls"]


def test_ir_only_roundtrip_and_connector_projection():
    module = fixture()
    restored = module_from_dict(json.loads(json.dumps(module_to_dict(module))))
    assert compute_ir_hash(restored) == compute_ir_hash(module)
    assert restored.callees == ["Active.vi"]
    assert all(node.kind != IrNodeKind.RAW for node in walk_ir_nodes(restored.body))
    namespace = emit(restored)
    assert namespace["Fixture"]([-1, 10]) == [10, 2, 4]
    result = namespace["fixture"]([-1, 10])
    assert result.array_out == [10, 2, 4]
    assert result.json_string == "panel only"
    assert [t.name for t in restored.terminals] == ["array_in", "array_out"]
    assert restored.output_slots == {"array_out": 0}


def test_saved_nonfinite_and_complex_literals_round_trip_as_operations():
    import math

    source = SOURCE.replace("[1, 2, 3]", "[1e309, -1e309, 2j]")
    source = source.replace("if index == 2:", "if index == 3:").replace("if x >= 0", "if True")
    payload = json.dumps(module_to_dict(fixture(source)), allow_nan=False)
    namespace = emit(module_from_dict(json.loads(payload)))
    values = namespace["Fixture"]([])
    assert math.isinf(values[0]) and values[0] > 0
    assert math.isinf(values[1]) and values[1] < 0
    assert values[2] == 4j


def test_output_free_vi_keeps_effects_and_returns_an_empty_panel_result():
    graph = {"sha256": "a" * 64, "module": "fixture"}
    pane = [{"arg_name": "array_in", "direction": "input", "slot": 0,
             "type": ["array", 1, ["numeric", "NumInt32"]]}]
    program = ast.parse("def fixture(array_in):\n    array_in.append(1)\n")
    module = build_saved_graph_module("Fixture.vi", graph, program, pane, source_sha256="a" * 64)
    restored = module_from_dict(module_to_dict(module))
    namespace = emit(restored)
    values = []
    assert namespace["Fixture"](values) is None
    assert namespace["fixture"](values) == ()
    assert values == [1, 1]
    assert restored.output_slots == {}

    pane.append({"arg_name": "unreturned", "direction": "output", "slot": None})
    with pytest.raises(ValueError, match="Expected one connector result declaration"):
        build_saved_graph_module("Fixture.vi", graph, program, pane, source_sha256="a" * 64)


def test_zero_pin_saved_python_panel_preserves_declared_inputs_and_results():
    from lv_trans.codegen.readability_plan import prepare_codegen

    graph = {"sha256": "a" * 64, "module": "fixture"}
    pane = [{"arg_name": name, "direction": direction, "slot": None}
            for name, direction in (("array_in", "input"), ("array_out", "output"), ("json_string", "output"))]
    module = build_saved_graph_module("Fixture.vi", graph, ast.parse(SOURCE), pane, source_sha256="a" * 64)
    namespace = emit(module)
    assert namespace["Fixture"]() is None
    assert namespace["fixture"]([10]) == ([10, 2, 4], "panel only")

    source, _ = PythonGenerator().generate(module, [])
    contract = prepare_codegen(module, []).contract
    changed = source.replace("return Result(*result)", "return Result(result)")
    assert contract.assess_execution(changed, "python", module)["panel_adapter"]["status"] == "failed"
    changed = source.replace("json_string: Any", "different_field: Any")
    assert contract.assess_execution(changed, "python", module)["panel_adapter"]["status"] == "failed"


def test_backend_consumes_ir_operations_instead_of_original_program():
    module = fixture()
    original_hash = compute_ir_hash(module)
    loop = next(n for n in walk_ir_nodes(module.body) if n.attrs.get("operation") == "for")
    loop.attrs["iterable"]["args"][1]["args"][0]["value"] = 7
    assert compute_ir_hash(module) != original_hash
    assert emit(module)["Fixture"]([]) == [14, 4]


def test_case_selector_evaluates_once_and_default_is_explicit():
    module = fixture()
    function = module.body[1]
    read = lambda name: {"op": "read", "name": name}
    const = lambda value: {"op": "constant", "value": value}
    assign = lambda value: TypedIrNode(IrNodeKind.ASSIGN, attrs={
        "structured": True, "operation": "assign", "targets": [read("result")],
        "expression": {"op": "list", "args": [const(value)]}})
    case = TypedIrNode(IrNodeKind.CASE, attrs={
        "structured": True, "operation": "case", "id": "selector_once",
        "selector": {"op": "invoke", "args": [{"op": "member", "name": "pop", "args": [read("result")]}]}},
        children=[TypedIrNode(IrNodeKind.CASE, attrs={"structured": True,
            "operation": "branch", "matches": [const(3)], "default": False}, children=[assign(30)]),
            TypedIrNode(IrNodeKind.CASE, attrs={"structured": True,
            "operation": "branch", "matches": [], "default": True}, children=[assign(90)])])
    function.children[1] = case
    namespace = emit(module)
    assert namespace["Fixture"]([3]) == [30]
    assert namespace["Fixture"]([9]) == [90]


def test_saved_numeric_encoding_survives_recursive_type_codec():
    value = saved_type(["cluster", [("samples", ["array", 1, ["numeric", "NumFloat32"]])]])
    restored = type_from_dict(type_to_dict(value))
    assert restored.fields[0][1].element_type.numeric_format == {
        "encoding": "NumFloat32", "width": 32, "signed": True, "representation": "float"}
    assert "numeric_format" not in type_to_dict(type_from_dict("I32"))
    with pytest.raises(ValueError, match="scalar metadata"):
        type_from_dict({"kind": "I32", "numeric_format": {"encoding": []}})


@pytest.mark.parametrize("body", ["while False: pass\n    else: pass", "with x: pass", "f(*items)", "x = {**items}"])
def test_unsupported_program_stops_with_diagnostic(body):
    source = SOURCE.replace("    result = list(array_in or [])", "    " + body)
    with pytest.raises(ValueError):
        fixture(source)


@pytest.mark.parametrize("value", [
    {"op": "raw_python", "source": "print(1)"},
    {"op": "binary_value", "operator": "+", "args": []},
    {"op": "read", "name": "x; print(1)"},
    {"op": "constant", "value": float("nan")},
    {"op": "map", "args": [{"op": "constant", "value": 1}]},
    {"op": "comparison", "operators": [], "args": [{"op": "read", "name": "x"}]},
])
def test_corrupt_expression_is_rejected(value):
    with pytest.raises(ValueError):
        validate_expression(value)


def test_invalid_target_and_import_fail_before_emission():
    module = fixture()
    module.body[1].children[0].attrs["targets"] = [{"op": "constant", "value": 1}]
    with pytest.raises(ValueError, match="assignment target"):
        validate_program(module)
    module = fixture()
    module.body[0].attrs["imports"][0]["module"] = "typing; print(1)"
    with pytest.raises(ValueError, match="identifier"):
        validate_program(module)


def test_c_backend_compiles_saved_graph_and_projects_connector():
    from test_c_typed_runtime import compile_and_run
    generator = CGenerator()
    header, source = generator.generate(fixture(), [])
    assert generator.last_quality_report["abi"] == "saved-graph-value-c-v1"
    assert generator.last_quality_report["behavior"] == "not_verified"
    compile_and_run('''#include "Fixture.h"
int main(void) {
    sg_ctx c; sg_init(&c);
    sg_value *items[] = {sg_int(&c, -1), sg_int(&c, 10)};
    sg_arg args[] = {{"array_in", sg_seq(&c, SG_ARRAY, 2, items, NULL)}};
    sg_value *out = Fixture(&c, 1, args);
    if(c.status || !out || out->length != 1) return 1;
    sg_value *array = out->items[0];
    if(array->length != 3 || sg_i(array->items[0]) != 10 ||
       sg_i(array->items[1]) != 2 || sg_i(array->items[2]) != 4) return 2;
    sg_value *saved = lvsg_fixture(&c, 1, args);
    if(c.status || saved->length != 2 || !sg_is(saved->items[1], "panel only")) return 3;
    sg_dispose(&c); return 0;
}
''', {"Fixture.h": header, "Fixture.c": source})


def test_native_saved_value_numeric_pattern_variant_and_error_contracts():
    from test_c_typed_runtime import compile_and_run
    from lv_trans.codegen.structured_c import runtime_header
    compile_and_run(r'''#include "saved.h"
#define CHECK(x) do { if (!(x)) return __LINE__; } while(0)
int main(void) {
    sg_ctx c; sg_init(&c);
    CHECK(sg_i(sg_narrow(&c,sg_real(&c,2.5),16,0))==2);
    CHECK(sg_i(sg_narrow(&c,sg_real(&c,3.5),16,0))==4);
    CHECK(sg_i(sg_narrow(&c,sg_real(&c,-1.0),16,0))==0);
    CHECK(sg_i(sg_narrow(&c,sg_int(&c,4294967295LL),32,1))==-1);
    CHECK(sg_d(sg_sgl(&c,sg_real(&c,16777217)))==16777216);
    sg_arg fixed[]={{NULL,sg_real(&c,-1.5)},{NULL,sg_int(&c,16)},
        {NULL,sg_int(&c,16)},{NULL,sg_bool(&c,1)},
        {NULL,sg_string(&c,"nearest_even",12)},{NULL,sg_string(&c,"saturate",8)}};
    CHECK(sg_d(sg_builtin(&c,"_num.fixed_value",6,fixed))==-2);
    sg_value *match=sg_match_pattern(&c,sg_string(&c,"ab&#123#z",9),
        sg_string(&c,"&#[0-9]+#",9),sg_int(&c,0));
    CHECK(!c.status && match->length==4 && sg_is(match->items[1],"&#123#") && sg_i(match->items[3])==8);
    sg_value *miss=sg_match_pattern(&c,sg_string(&c,"12",2),sg_string(&c,"[0-9]*",6),sg_int(&c,3));
    CHECK(!c.status && sg_is(miss->items[0],"12") && sg_i(miss->items[3])==-1);
    const unsigned char bytes[]={0x20,0,0x80,0,0,0,0,1,0,5,0,3,0,0,1,0,0,255,255,255,255,0,0,0,0,'t'};
    sg_reader reader={bytes,sizeof(bytes),0,0};
    sg_value *variant=sg_native_variant(&c,&reader);
    CHECK(!c.status && !reader.invalid && variant && variant->kind==SG_VARIANT);
    CHECK(sg_i(sg_field(&c,variant,"value"))==-1 && sg_is(sg_field(&c,variant,"type_name"),"I32"));
    CHECK(sg_is(sg_field(&c,variant,"remainder"),"t"));
    sg_value *fields[]={sg_int(&c,1),sg_int(&c,2),sg_int(&c,3),sg_int(&c,4),sg_int(&c,5)};
    const char *labels[]={"a","b","c","d","e"};
    sg_value *selected[]={sg_string(&c,"a",1),sg_string(&c,"b",1),sg_string(&c,"c",1)};
    sg_arg projection[]={{NULL,sg_seq(&c,SG_CLUSTER,5,fields,labels)},
        {NULL,sg_seq(&c,SG_ARRAY,3,selected,NULL)}};
    sg_value *projected=sg_builtin(&c,"_front.cluster_array",2,projection);
    CHECK(!c.status && projected->length==3 && sg_i(projected->items[2])==3);
    sg_value *numbers[]={sg_string(&c,"1.25x",5),sg_string(&c,"2e2rest",7)};
    sg_arg parse[]={{NULL,sg_seq(&c,SG_ARRAY,2,numbers,NULL)}};
    sg_value *parsed=sg_builtin(&c,"_front.fractional_number",1,parse);
    CHECK(!c.status && sg_d(parsed->items[0]->items[0])==1.25 &&
          sg_d(parsed->items[0]->items[1])==200 && sg_i(parsed->items[1])==3);
    sg_value *left_items[]={sg_int(&c,1),sg_int(&c,7)};
    sg_value *right_items[]={sg_int(&c,3)};
    sg_value *left=sg_seq(&c,SG_ARRAY,2,left_items,NULL), *right=sg_seq(&c,SG_ARRAY,1,right_items,NULL);
    sg_value *arrays[]={left,right};
    sg_value *operands=sg_seq(&c,SG_ARRAY,2,arrays,NULL);
    sg_value *shape=sg_pair(&c,sg_string(&c,"array",5),sg_pair(&c,sg_string(&c,"integer",7),
        sg_pair(&c,sg_int(&c,32),sg_bool(&c,1))));
    sg_arg logic[]={{NULL,sg_string(&c,"and",3)},{NULL,operands},{NULL,shape}};
    sg_value *bits=sg_builtin(&c,"_front.aggregate_logic",3,logic);
    CHECK(!c.status && bits->length==1 && sg_i(bits->items[0])==1);
    sg_value *parts[]={operands};
    sg_arg build[]={{NULL,sg_seq(&c,SG_ARRAY,1,parts,NULL)},{NULL,sg_int(&c,2)},{NULL,sg_int(&c,0)}};
    sg_value *matrix=sg_builtin(&c,"_front.concatenate",3,build);
    CHECK(!c.status && matrix->length==2 && matrix->items[1]->length==2 && sg_i(matrix->items[1]->items[1])==0);
    sg_arg subtraction[]={{NULL,matrix},{NULL,sg_real(&c,2.5)}};
    sg_value *difference=sg_builtin(&c,"_lv.sub",2,subtraction);
    CHECK(!c.status && sg_d(difference->items[0]->items[0])==-1.5 && sg_d(difference->items[1]->items[0])==0.5);
    sg_arg paired[]={{NULL,left},{NULL,right}};
    sg_value *sum=sg_builtin(&c,"_lv.add",2,paired);
    CHECK(!c.status && sum->length==1 && sg_i(sum->items[0])==4);
    sg_arg indexes[]={{NULL,matrix},{NULL,sg_int(&c,1)}};
    sg_value *column=sg_builtin(&c,"_front.index_column",2,indexes);
    CHECK(!c.status && column->length==2 && sg_i(column->items[0])==7 && sg_i(column->items[1])==0);
    CHECK(isnan(sg_d(sg_numeric_unary(&c,"sqrt",sg_int(&c,-1),"NumFloat64"))));
    CHECK(sg_d(sg_numeric_unary(&c,"ceil",sg_real(&c,1.25),"NumFloat64"))==2.0);
    sg_value *transposed=sg_transpose_matrix(&c,matrix);
    CHECK(!c.status && sg_i(transposed->items[1]->items[0])==7);
    sg_value *insert=sg_pair(&c,right,sg_int(&c,1));
    sg_value *columns=sg_insert_columns(&c,matrix,1,sg_seq(&c,SG_ARRAY,1,&insert,NULL),sg_real(&c,0.0));
    CHECK(!c.status && columns->items[0]->length==3 && columns->items[1]->items[1]->kind==SG_REAL);
    sg_value *spans[]={sg_pair(&c,sg_int(&c,0),NULL),sg_pair(&c,sg_int(&c,1),sg_int(&c,1))};
    sg_value *section=sg_subset_axes(&c,matrix,sg_seq(&c,SG_ARRAY,2,spans,NULL),0);
    CHECK(!c.status && section->length==2 && section->items[0]->length==1 && sg_i(section->items[0]->items[0])==7);
    sg_value *toeplitz=sg_special_matrix(&c,2,0,left,right);
    CHECK(!c.status && sg_d(toeplitz->items[0]->items[1]->items[0])==sg_d(left->items[1]));
    sg_value *ramp=sg_ramp_pattern(&c,4,2.0,16.0,0,1);
    CHECK(!c.status && sg_d(ramp->items[0]->items[2])==7.999999999999999);
    CHECK(sg_i(sg_ramp_pattern(&c,1,0.0,1.0,0,0)->items[1])==-20006);
    sg_dispose(&c); sg_init(&c); c.limit=1;
    CHECK(!sg_int(&c,7) && c.status==SG_BUDGET); sg_dispose(&c); sg_init(&c);
    sg_arg hls[]={{NULL,NULL}};
    CHECK(!sg_builtin(&c,"hls_preprocess",1,hls) && c.status==SG_EXTERNAL);
    sg_dispose(&c); return 0;
}
''', {"saved.h": runtime_header()})


@pytest.mark.parametrize("value", [[], [0, -1, -(1 << 31), (1 << 31) - 1]])
def test_i32_json_runtime_is_compact_and_exact(value):
    imports, helpers = emit_runtime({"json_i32"})
    namespace = {}
    exec("\n".join(imports) + "\n" + helpers, namespace)
    assert namespace["_lv_flatten_i32_json"](value, 123) == json.dumps(value, separators=(",", ":"))


@pytest.mark.parametrize("value", [[True], [1.0], [[1]], [1 << 31], [-(1 << 31) - 1], "[]"])
def test_json_unqualified_types_report_source_node(value):
    imports, helpers = emit_runtime({"json_i32"})
    namespace = {}
    exec("\n".join(imports) + "\n" + helpers, namespace)
    with pytest.raises(NotImplementedError, match="node 776"):
        namespace["_lv_flatten_i32_json"](value, 776)


@pytest.mark.parametrize("value,width,signed,expected", [
    (-1, 16, False, 65535), (0xFFFFFFFF, 32, True, -1),
    (65536, 16, False, 0), (2.5, 16, False, 2),
    (3.5, 16, False, 4), (-1.5, 16, False, 0),
    (1e30, 16, False, 65535),
])
def test_fresh_graph_integer_boundary(value, width, signed, expected):
    from lv_trans.saved_graph.graph_runtime import integer_convert
    assert integer_convert(value, width, signed) == expected


def test_fresh_graph_cluster_updates_preserve_source_and_unselected_fields():
    from lv_trans.saved_graph.graph_runtime import make_cluster, replace_fields, field
    source = make_cluster([7, make_cluster([11, 13], ["a", "b"])], ["x", "nested"])
    result = replace_fields(source, [([(1, "nested"), (0, "a")], 17)])
    assert source.nested.a == 11
    assert result.nested.a == 17
    assert result.nested.b == 13
    assert result[0] == 7
    assert field(result, 1, "nested") == (17, 13)


@pytest.mark.parametrize("value,source,target,expected", [
    (1.0, ("NumFloat32", False), ("NumInt32", False), 1065353216),
    ([0x1234, 0x5678], ("NumUInt16", True), ("NumUInt32", False), 0x12345678),
    ([1, 2, 3], ("NumUInt8", True), ("NumUInt16", True), [258]),
])
def test_fresh_graph_type_cast_preserves_big_endian_bits(value, source, target, expected):
    from lv_trans.saved_graph.graph_runtime import numeric_cast
    assert numeric_cast(value, source, target) == expected


def test_fresh_graph_control_cases_evaluate_selector_once():
    import sys
    if sys.version_info < (3, 10):
        pytest.skip("lvkit fresh worker requires Python 3.10; backend remains 3.8")
    from lv_trans.saved_graph.direct_graph_frontend import _FreshControlFlow
    tree = ast.parse("""def pick(value):
    match value():
        case 0 | 2:
            return 10
        case n if n >= 5:
            return 20
        case _:
            return 30
""")
    tree = ast.fix_missing_locations(_FreshControlFlow().visit(tree))
    namespace = {}
    exec(compile(tree, "<fresh Case normalization>", "exec"), namespace)
    seen = []
    for value, expected in [(0, 10), (2, 10), (7, 20), (3, 30)]:
        assert namespace["pick"](lambda: seen.append(value) or value) == expected
    assert seen == [0, 2, 7, 3]



def test_fresh_graph_array_replacement_coerces_saved_cluster_fields():
    from lv_trans.saved_graph.graph_runtime import make_cluster, replace_typed
    schema = ("cluster", [("index", ("scalar", "NumInt32")),
                          ("scale", ("scalar", "NumFloat32"))])
    original = [make_cluster([0, 0.0], ["index", "scale"])]
    actual = replace_typed(original, [(0, [(0xFFFFFFFF, 16777217.0)], True)], schema)
    assert actual == [(-1, 16777216.0)]
    assert original == [(0, 0.0)]
    assert replace_typed(original, [(2, [(1, 2.0)], True)], schema) == original


def test_python_saved_build_array_pads_nested_rows_without_mutation():
    from lv_trans.saved_graph.graph_runtime import concatenate

    first, second = [1, 2], [3]
    assert concatenate([first, second]) == [1, 2, 3]
    assert concatenate([[first], [second], [[]]], 2, 0) == [[1, 2], [3, 0], [0, 0]]
    assert concatenate([[[]], [[]]], 2, 0) == [[], []]
    assert concatenate([[[[1], [2, 3]]], [[[4]]]], 3, 0) == [[[1, 0], [2, 3]], [[4, 0], [0, 0]]]
    assert first == [1, 2] and second == [3]


def test_saved_class_layout_matches_full_owner_and_preserves_other_levels(tmp_path):
    from lv_trans.saved_graph.aggregate_evidence import SavedAggregateLayouts
    from lv_trans.saved_graph.graph_runtime import class_fields, replace_class_fields

    source = tmp_path / "vi.xml"
    source.write_text("""<RSRC><VCTP><Section>
      <TypeDesc Type="NumInt32" Label="value" />
      <TypeDesc Type="String" Label="text" />
      <TypeDesc Type="TypeDef"><Label Text="Base.lvlib" /><Label Text="Sample.lvclass" />
        <Label Text="Sample.ctl" /><TypeDesc Type="Cluster" Nested="True"><TypeDesc TypeID="0" /></TypeDesc>
      </TypeDesc>
      <TypeDesc Type="TypeDef"><Label Text="Child.lvlib" /><Label Text="Sample.lvclass" />
        <Label Text="Sample.ctl" /><TypeDesc Type="Cluster" Nested="True"><TypeDesc TypeID="1" /></TypeDesc>
      </TypeDesc>
    </Section></VCTP></RSRC>""", encoding="utf-8")
    layouts = SavedAggregateLayouts(source)
    base, child = "Base.lvlib:Sample.lvclass", "Child.lvlib:Sample.lvclass"
    assert layouts.class_fields("Sample.lvclass") is None
    assert [(f.name, f.type.underlying_type) for f in layouts.class_fields(base)] == [("value", "NumInt32")]
    assert [f.name for f in layouts.class_fields(child)] == ["text"]
    incoming = {base: {"value": 21}, child: {"text": "first"}}
    result = replace_class_fields(incoming, child, [([(0, "text")], "second")])
    assert class_fields(incoming, child) == {"text": "first"}
    assert class_fields(result, base) == {"value": 21}
    assert class_fields(result, child) == {"text": "second"}
    with pytest.raises(ValueError, match="Missing saved class data"):
        class_fields(None, base)


def test_saved_class_default_packet_keeps_nonzero_data_and_parent(tmp_path, monkeypatch):
    import struct
    from types import SimpleNamespace

    from lv_trans._vendor.lvkit.models import ClusterField, LVType, LVTypeKind
    from lv_trans.saved_graph import class_evidence, graph_runtime

    child, parent = tmp_path / "Child.lvclass", tmp_path / "Base.lvclass"
    main = tmp_path / "vi.xml"
    main.write_text("<RSRC><LIvi><Section><LinkSavePathRef><String/><String>Child.lvclass</String>"
                    "</LinkSavePathRef></Section></LIvi></RSRC>", encoding="utf-8")
    real = LVType(kind=LVTypeKind.PRIMITIVE, underlying_type="NumFloat64")
    leaf = LVType(kind=LVTypeKind.CLUSTER, underlying_type="Cluster", fields=[ClusterField("Numeric", real)])
    base = LVType(kind=LVTypeKind.CLUSTER, underlying_type="Cluster", fields=[])
    controls = {
        child: class_evidence._PrivateControl("Owner.lvlib:Child.lvclass", leaf, struct.pack(">d", 273.15), [],
                                             ("Base.lvclass", ["", "Base.lvclass"])),
        parent: class_evidence._PrivateControl("Base.lvclass", base, None, [], None),
    }
    reads = []

    def read_source(path):
        reads.append(path)
        return path.name.encode()

    monkeypatch.setattr(class_evidence, "_read_control", lambda path, source: controls[path])
    values = class_evidence.SavedClassValues(tmp_path / "Example.vi", main,
                                            lambda caller, tokens: caller.parent / tokens[-1], read_source)
    items = b"\x0bOwner.lvlib\x0dChild.lvclass\x00"
    name = bytes([len(items)]) + items
    raw = b"\x00\x00\x00\x01" + name + b"\x00" * (-len(name) % 4) + bytes(8)
    typ = SimpleNamespace(classname="Owner.lvlib:Child.lvclass")
    expression = values.default_constant(typ, raw.hex(), leaf.fields)
    assert reads == [child, parent]
    instance = eval(expression, {"_front": graph_runtime})
    assert instance == {"Base.lvclass": (), "Owner.lvlib:Child.lvclass": (273.15,)}
    replaced = graph_runtime.replace_class_fields(instance, typ.classname, [([(0, "numeric")], 320.0)])
    assert replaced[typ.classname].numeric == 320.0 and instance[typ.classname].numeric == 273.15
    assert values.default_constant(SimpleNamespace(classname="Other.lvlib:Child.lvclass"), raw.hex()) is None
    assert values.default_constant(typ, (raw + b"\0").hex()) is None
    assert values.default_constant(typ, raw.hex(), []) is None
    assert "field layouts differ" in values.failures[typ.classname]


def test_saved_format_uses_width_arguments_and_both_outputs():
    from types import SimpleNamespace

    from lv_trans.saved_graph import graph_runtime
    from lv_trans.saved_graph.graph_rules import _format_into_string

    terminals = [SimpleNamespace(index=index, id=str(index), direction=direction) for index, direction in
                 enumerate(("input", "input", "output", "input", "output", "input"))]
    node = SimpleNamespace(id="node", terminals=list(reversed(terminals)))
    expressions = {"0": "'%5f'", "1": "'value='", "3": "error", "5": "numeric"}
    ctx = SimpleNamespace(is_wired=lambda uid: uid in expressions, resolve=expressions.get,
                          make_output_var=lambda name, *args, **kwargs: name)
    fragment = _format_into_string(node, ctx)
    program = ast.Module(body=fragment.statements, type_ignores=[])
    namespace = {"_front": graph_runtime, "error": None, "numeric": -1.25}
    exec(compile(program, "<format into string>", "exec"), namespace)
    assert eval(fragment.bindings["2"], namespace) == "value=-1.250000"
    assert eval(fragment.bindings["4"], namespace) == (False, 0, "")
    error = graph_runtime.make_cluster([True, -3, "upstream"], ["status", "code", "source"])
    assert graph_runtime.format_into_string("%5f", "prefix", [5.0], error) == ("prefix", error)
    assert graph_runtime.format_into_string("%2$s %1$06.2f%%", "", [1.25, True], None)[0] == "TRUE 001.25%"
    assert graph_runtime.format_into_string("%d", "", [12.67], None)[0] == "13"


def test_intrinsic_labview_object_needs_no_class_file(tmp_path):
    from types import SimpleNamespace

    from lv_trans.saved_graph.class_evidence import SavedClassValues

    def unexpected(*args):
        pytest.fail("The intrinsic LabVIEW Object has no class file")

    values = SavedClassValues(tmp_path / "Main.vi", tmp_path / "vi.xml", unexpected, unexpected)
    root = SimpleNamespace(classname="LabVIEW Object")
    assert values.default_constant(root, "00000000") == "{}"
    assert values.default_constant(root, "0000000000000000") is None
    assert values.default_constant(root, "00000000", [object()]) is None
    assert values._value(root.classname, tmp_path, []) == "{}"


def test_saved_ni_analysis_call_uses_exact_library_slots_and_flags(tmp_path):
    from types import SimpleNamespace

    from lv_trans.saved_graph import analysis_runtime
    from lv_trans.saved_graph.analysis_codegen import SavedLibraryCalls

    def library_path(components):
        encoded = len(components).to_bytes(2, "big")
        encoded += b"".join(bytes([len(part)]) + part for part in components)
        return (b"PTH0" + (len(encoded) + 2).to_bytes(4, "big") + bytes(2) + encoded).hex()

    path = library_path((b"resource", b"lvanlys.*"))
    flags = "".join("<SL__arrayElement><Tag0000>{}</Tag0000></SL__arrayElement>".format(flag)
                    for flag in ("00", "01", "00", "00"))
    xml = ('<diagram><node uid="7" class="extFunc"><nodeName>"Mean_head"</nodeName>'
           '<libPath>{}</libPath><callType>01</callType><paramInfo>{}</paramInfo></node></diagram>')
    diagram = tmp_path / "diagram.xml"
    diagram.write_text(xml.format(path, flags), encoding="utf-8")

    def terminal(index, direction, kind, encoding):
        element = SimpleNamespace(underlying_type="NumFloat64")
        typ = SimpleNamespace(kind=kind, underlying_type=encoding, dimensions=1, element_type=element)
        return SimpleNamespace(id=str(index), index=index, direction=direction, lv_type=typ)

    terminals = [terminal(6, "input", "array", "Array"), terminal(8, "input", "primitive", "NumFloat64"),
                 terminal(9, "output", "primitive", "NumFloat64"), terminal(10, "input", "primitive", "NumInt32"),
                 terminal(11, "output", "primitive", "NumInt32")]
    node = SimpleNamespace(id="Fixture.vi::7", terminals=terminals)
    args = {"6": "values", "8": "0.0", "10": "0"}
    ctx = SimpleNamespace(is_wired=lambda uid: True, resolve=args.get, make_output_var=lambda *a: "result")
    saved_calls = SavedLibraryCalls(diagram)
    fragment = saved_calls.generate(node, ctx)
    namespace = {"_analysis": analysis_runtime, "values": [-2.0, 5.0]}
    exec(compile(ast.Module(body=fragment.statements, type_ignores=[]), "<analysis>", "exec"), namespace)
    assert [eval(fragment.bindings[i], namespace) for i in ("9", "11")] == [1.5, 0]
    args["10"] = "initial_status"
    with pytest.raises(ValueError, match="Unsupported initialized buffer"):
        saved_calls.generate(node, ctx)
    diagram.write_text(xml.format(library_path((b"resource", b"custom.dll")), flags), encoding="utf-8")
    with pytest.raises(ValueError, match="custom.dll:Mean_head"):
        SavedLibraryCalls(diagram).generate(node, ctx)


def test_saved_analysis_runtime_preserves_native_shape_errors_and_matrix_orientation():
    import math

    from lv_trans.saved_graph import analysis_runtime as runtime

    result, error = runtime.dot_product([1.0], [])
    assert math.isnan(result) and error == -20002
    assert runtime.matrix_multiply([[1.0, 2.0]], [[7.0]]) == ([], -20039)
    assert runtime.convolution([1.0, 2.0], [3.0, 4.0], 1) == ([3.0, 10.0, 8.0], 0)
    assert runtime.special_matrix(2, 9, [1.0, 2.0], [3.0, 4.0, 5.0]) == (
        [[1.0, 4.0, 5.0], [2.0, 1.0, 4.0]], 0)
    assert runtime.special_matrix(5, 9, [1.0, 2.0], []) == ([[1.0, 2.0], [2.0, 0.0]], 0)
    assert runtime.special_matrix(6, 1, [], []) == ([], -20128)
    matrix, error = runtime.special_matrix(6, 12, [], [])
    assert error == 0 and matrix[0] == [1.0] + [-1.0] * 11
    assert matrix[1][:6] == [1.0, 1.0, -1.0, 1.0, -1.0, -1.0]
    assert runtime.special_matrix(12, 3, [], []) == ([], -20061)


def test_saved_spectral_kernels_preserve_bin_order_window_scale_and_seed_state():
    from lv_trans.saved_graph import analysis_runtime as runtime

    bins, status = runtime.real_fft([1.0, 2.0, 3.0], -1, True)
    assert status == 0
    assert bins == pytest.approx([-1.5 - 0.8660254037844386j, 6.0, -1.5 + 0.8660254037844386j])
    assert runtime.real_fft([], 5, False) == ([], -20003)
    assert runtime.real_fft([1.0, 2.0, 3.0], 2, False) == ([3.0, -1.0], 0)
    assert runtime.all_cosine_window([1.0] * 4, 1, True)[0] == pytest.approx([0.0, 1.0, 2.0, 1.0])
    assert runtime.all_cosine_window([2.0], 7, True) == ([2.0], 0)
    assert runtime.all_cosine_window([2.0], 10, False) == ([], -20061)
    assert runtime.general_cosine_window([1.0] * 4, [0.5, -0.5])[0] == pytest.approx([1.0, 0.5, 0.0, 0.5])
    state = (1234, 2345, 3456)
    first, status, continued = runtime.uniform_white_noise(2, 1.0, 42, state)
    assert status == 0 and first == pytest.approx([-0.5644406298144995, 0.49980744325613347])
    second, status, end = runtime.uniform_white_noise(2, 1.0, -1, continued)
    assert status == 0 and second == pytest.approx([-0.2963835443762468, 0.12000673052625022])
    assert runtime.uniform_white_noise(4, 1.0, 42, state) == (first + second, 0, end)
    assert runtime.uniform_white_noise(0, 1.0, 7, end) == ([], -20003, end)


def test_saved_ramp_and_polynomial_kernels_preserve_native_endpoints_and_order():
    from lv_trans.saved_graph import analysis_runtime as runtime

    assert runtime.ramp_pattern(4, 2.0, -4.0, False, 0) == ([2.0, 0.0, -2.0, -4.0], 0)
    assert runtime.ramp_pattern(4, 2.0, 6.0, True, 0) == ([2.0, 3.0, 4.0, 5.0], 0)
    assert runtime.ramp_pattern(1, 3.0, 8.0, True, 0) == ([3.0], 0)
    assert runtime.ramp_pattern(1, 3.0, 8.0, False, 0) == ([], -20006)
    assert runtime.ramp_pattern(4, 0.0, 8.0, True, 1) == ([], -20140)
    assert runtime.ramp_pattern(4, 2.0, 6.0, False, 2) == ([], -20061)
    assert runtime.ramp_pattern(4, 2.0, 16.0, False, 1)[0] == pytest.approx([2.0, 4.0, 8.0, 16.0])
    assert runtime.ramp_pattern(4, 2.0, 16.0, False, 1)[0][2] == 7.999999999999999
    assert runtime.multiply_polynomials([1.0, 2.0], [3.0, 4.0]) == ([3.0, 10.0, 8.0], 0)


def test_saved_panel_entry_resolves_a_public_connector_name_collision():
    from lv_trans.saved_graph.direct_graph_frontend import _entry_name

    assert _entry_name("error code mapping for polynomial.vi", "error code mapping for polynomial.vi") == (
        "error_code_mapping_for_polynomial_panel")
    assert _entry_name("Array Sum.vi", "Array Sum.vi") == "array_sum"


def test_saved_error_services_bind_catalog_help_and_panel_per_execution(tmp_path):
    from lv_trans.saved_graph import error_runtime, lv_runtime

    (tmp_path / "a-errors.txt").write_text(
        '<nidocument><nierror code="7">message &lt;b&gt;one&lt;/b&gt;</nierror></nidocument>', encoding="utf-8")
    (tmp_path / "b-errors.txt").write_text(
        '<nidocument><nierror code="7">message two</nierror>'
        '<nierror code="9">literal <= and &amp;</nierror></nidocument>', encoding="utf-8")
    descriptions = error_runtime.load_error_catalog(tmp_path)
    assert descriptions[9] == "literal <= and &"
    invoked = []

    def help_viewer(path, keyword, operation):
        invoked.append((path, keyword, operation))

    with error_runtime.use_error_services(lookup=lambda code: descriptions.get(code, ""), help_viewer=help_viewer):
        assert error_runtime.error_description(7) == (1, "message <b>one</b>\n=========================\nmessage two")
        assert error_runtime.error_description(5001) == (0, "")
        assert error_runtime.show_help("local.chm", "keyword", 1, None) == (False, 0, "")
        prior = (True, 2, "upstream")
        assert error_runtime.show_help("local.chm", "ignored", 1, prior) is prior
        with error_runtime.use_error_services(details_panel=lambda name, inputs: {name: inputs["Stop"]}):
            assert error_runtime.show_saved_panel("Details Display Dialog.vi", {"Stop": True}) == {
                "Details Display Dialog.vi": True}
        with pytest.raises(RuntimeError, match="Provide a LabVIEW details panel"):
            error_runtime.show_saved_panel("Details Display Dialog.vi", {})
    assert invoked == [("local.chm", "keyword", 1)]
    app = lv_runtime.default_reference("App", "GetRTHostConnectedProp.vi")
    vi = lv_runtime.default_reference("VI", "General Error Handler Core CORE.vi")
    assert app.applicationreal_time_host_connected is True and vi.hasremoteobservers is False
    with error_runtime.use_error_services(display_enabled=False, remote_observers=True):
        assert app.applicationreal_time_host_connected is False and vi.hasremoteobservers is True


def test_saved_string_properties_preserve_error_and_mutate_only_valid_references():
    from types import SimpleNamespace

    from lv_trans.saved_graph import error_runtime, graph_runtime

    control = SimpleNamespace(value="before", text=SimpleNamespace(font_bold=False))
    error = (True, 7, "upstream")
    assert error_runtime.set_string_value(control, error, "ignored") is error
    assert error_runtime.get_string_value(control, None)[0] == "before"
    assert error_runtime.set_string_value(control, None, "after") == (False, 0, "")
    assert error_runtime.get_string_value(control, None)[0] == "after"
    assert error_runtime.write_text_properties(control, None, [(("text", "font_bold"), True)]) == (False, 0, "")
    assert control.text.font_bold is True
    assert error_runtime.get_string_value(None, None)[1].code == 1055
    assert graph_runtime.dvr_error(None, "Priority Enqueue.vi").code == 1556
    assert graph_runtime.dvr_error([control], "Priority Enqueue.vi") == (False, 0, "")


def test_saved_vi_reference_uses_the_recorded_caller_and_path(tmp_path):
    from lv_trans.saved_graph import graph_runtime
    from lv_trans.saved_graph.class_evidence import SavedClassValues

    caller = tmp_path / "Caller.vi"
    source = tmp_path / "source.xml"
    source.write_text("""<RSRC><LIvi><Section><LVIN><BSVR>
      <LinkSaveQualName><String>Target.vi</String></LinkSaveQualName>
      <LinkSavePathRef><String/><String>support</String><String>Target.vi</String></LinkSavePathRef>
    </BSVR></LVIN></Section></LIvi></RSRC>""", encoding="utf-8")
    target = tmp_path / "support" / "Target.vi"
    read = []
    evidence = SavedClassValues(caller, source, lambda owner, tokens: owner.parent.joinpath(*tokens), read.append)
    args = evidence.static_vi_reference("Target.vi")
    assert args == ("Caller.vi", ("", "support", "Target.vi")) and read == [target]
    with pytest.raises(ValueError, match="static VI reference link"):
        evidence.static_vi_reference("Other.vi")
    with pytest.raises(RuntimeError, match="use_vi_references"):
        graph_runtime.open_saved_vi_reference(*args)
    with graph_runtime.use_vi_references(lambda *saved: saved):
        assert graph_runtime.open_saved_vi_reference(*args) == args


def test_saved_shared_variable_storage_and_network_dispatch(monkeypatch):
    from types import SimpleNamespace

    from lv_trans.saved_graph import shared_variable

    monkeypatch.setattr(shared_variable, "_values", {})
    monkeypatch.setattr(shared_variable.time, "time_ns", lambda: 1_500_000_000)
    local = None, "Fixture.lvlib", "1", "values"
    other = None, "Fixture.lvlib", "2", "values"
    value = [1]
    shared_variable.write(*local, value)
    value.append(2)
    shared_variable.read(*local, []).append(3)
    assert shared_variable.read(*local, []) == [1]
    assert shared_variable.read(*other, []) == []
    assert shared_variable.timestamp(*local) == (2082844801, 1 << 63)
    assert shared_variable.timestamp(*other) == (0, 0)
    network = "//localhost/Fixture/values", *local[1:]
    with pytest.raises(RuntimeError, match="use_network"):
        shared_variable.read(*network, [])
    with shared_variable.use_network(SimpleNamespace(read=lambda *args: args)):
        assert shared_variable.read(*network, []) == (*network, [])


def test_saved_reentrant_filter_state_follows_the_saved_execution_and_caller():
    from lv_trans.saved_graph import analysis_runtime, graph_runtime

    def filter_block(samples):
        previous_input, previous_output = graph_runtime.read_vi_state("histories", ([], []))
        values, inputs, outputs, status = analysis_runtime.iir_filter(
            samples, [1.0, -0.5], [1.0], previous_input, previous_output, True)
        graph_runtime.write_vi_state("histories", (inputs, outputs))
        return values, status

    def invoke(site, samples):
        return graph_runtime.call_saved_vi(filter_block, site, samples=samples)

    with graph_runtime.saved_execution():
        assert invoke("one", [1.0, 0.0]) == ([1.0, 0.5], 0)
        assert invoke("two", [0.0]) == ([0.0], 0)
        assert invoke("one", [0.0, 0.0]) == ([0.25, 0.125], 0)
    with graph_runtime.saved_execution():
        assert invoke("one", [0.0]) == ([0.0], 0)
    assert analysis_runtime.fir_filter([1.0, 2.0], [], [], False) == ([1.0, 2.0], [], 0)
    assert analysis_runtime.fir_filter([4.0, 5.0], [2.0, -1.0, 2.0], [3.0, 2.0], True) == (
        [9.0, 12.0], [5.0, 4.0], 0)
    args = 2, 1.0, 5, (1234, 2345, 3456), (0, 0.0)
    with pytest.raises(RuntimeError, match="use_gauss_provider"):
        analysis_runtime.gauss(*args)
    with analysis_runtime.use_gauss_provider(lambda *arguments: ([], 0, *arguments[-2:])):
        assert analysis_runtime.gauss(*args) == ([], 0, args[3], args[4])


def test_generated_contract_counts_only_qualified_scoped_subvi_calls():
    from lv_trans.codegen.artifact_contract import GeneratedArtifactContract

    contract = GeneratedArtifactContract("public_vi", required_subvis=["call_child"])
    source = """from . import graph_runtime as _front
from .child import child as call_child

def public_vi():
    return _front.call_saved_vi(call_child, 'public_vi:42')
"""
    assert contract.assess(source, "python")["status"] == "passed"
    assert contract.assess(source.replace("'public_vi:42'", "42"), "python")["status"] == "failed"
    other = source.replace("import graph_runtime as _front", "import unknown as _front")
    assert contract.assess(other, "python")["status"] == "failed"


def test_saved_numeric_timestamp_uses_signed_seconds_and_unsigned_fraction():
    from lv_trans.saved_graph import graph_runtime

    assert graph_runtime.to_timestamp(-0.5) == (-1, 1 << 63)
    assert graph_runtime.to_timestamp(1.25) == (1, 1 << 62)
    assert graph_runtime.sinc(0.0) == 1.0
    assert graph_runtime.sinc(1.0) == pytest.approx(0.8414709848078965)


def test_dialog_handler_preserves_result_button_and_scoped_override():
    from lv_trans.saved_graph.dialog_runtime import choose_dialog_button, use_dialog_handler

    seen = []

    def select(message, labels):
        seen.append((message, labels))
        return 1

    with use_dialog_handler(select):
        buttons = ("Continue", "Stop")
        assert choose_dialog_button("Problem", buttons) is False
        with use_dialog_handler(lambda message, labels: 0):
            assert choose_dialog_button("Problem", buttons) is True
            assert choose_dialog_button("Done", ("OK",)) is True
        assert choose_dialog_button("Again", buttons) is False
    assert seen == [("Problem", buttons), ("Again", buttons)]
    with use_dialog_handler(lambda message, labels: -1):
        with pytest.raises(ValueError, match="Invalid index"):
            choose_dialog_button("Problem", buttons)


def test_saved_two_button_dialog_maps_the_true_and_false_slots():
    from types import SimpleNamespace

    from lv_trans._vendor.lvkit.codegen.nodes import primitive
    from lv_trans.saved_graph import dialog_runtime
    from lv_trans.saved_graph.graph_rules import graph_rules

    terminals = [SimpleNamespace(index=i, id=str(i), direction="input" if i else "output") for i in (3, 1, 0, 2)]
    node = SimpleNamespace(node_type="prim", prim_id=1341, id="dialog", terminals=terminals)
    args = {"3": "'Proceed?'", "1": "'Abort'", "2": "'Resume'"}
    ctx = SimpleNamespace(is_wired=lambda uid: uid in args, resolve=args.get,
                          make_output_var=lambda *a, **kw: "chosen")
    with graph_rules(None):
        fragment = primitive.generate(node, ctx)
    assert fragment.imports == {"from . import dialog_runtime as _dialog"}
    program = compile(ast.Module(body=fragment.statements, type_ignores=[]), "<saved dialog>", "exec")
    namespace = {"_dialog": dialog_runtime}
    captured = []

    def choose_false(message, buttons):
        captured.append((message, buttons))
        return 1

    with dialog_runtime.use_dialog_handler(choose_false):
        exec(program, namespace)
    assert captured == [("Proceed?", ("Resume", "Abort"))]
    assert namespace[fragment.bindings["0"]] is False


def test_saved_complex_primitives_keep_real_imaginary_order_and_rank():
    from types import SimpleNamespace

    from lv_trans.saved_graph import graph_runtime
    from lv_trans.saved_graph.graph_rules import _complex_primitive

    def terminal(index, direction, encoding):
        return SimpleNamespace(id=str(index), direction=direction,
                               lv_type=SimpleNamespace(kind="primitive", underlying_type=encoding))

    slots = {0: terminal(0, "output", "NumComplex128"), 1: terminal(1, "input", "NumFloat64"),
             2: terminal(2, "input", "NumFloat64")}
    ctx = SimpleNamespace(resolve={"1": "-4.0", "2": "3.0"}.get, make_output_var=lambda *args, **kwargs: "result")
    fragment = _complex_primitive(SimpleNamespace(prim_id=1046, id="node"), ctx, slots)
    namespace = {"_front": graph_runtime}
    exec(compile(ast.Module(body=fragment.statements, type_ignores=[]), "<complex>", "exec"), namespace)
    assert namespace["result"] == 3 - 4j
    ctx.resolve = {"1": "1.5707963267948966", "2": "-2.0"}.get
    fragment = _complex_primitive(SimpleNamespace(prim_id=1047, id="node"), ctx, slots)
    exec(compile(ast.Module(body=fragment.statements, type_ignores=[]), "<polar to complex>", "exec"), namespace)
    assert namespace["result"] == pytest.approx(-2j)
    assert graph_runtime.complex_numeric("conjugate", [[[3 - 4j], [1j]]], (2,), "NumComplex128", 0) == [
        [3 + 4j], [-1j]]
    assert graph_runtime.complex_numeric("polar", [3 - 4j], (0,), "NumFloat64", 0) == 5
    graph_runtime.stop_vi(False)
    with pytest.raises(graph_runtime.LabVIEWStop):
        graph_runtime.stop_vi(True)


def test_saved_waveform_attributes_use_component_slot_and_preserve_samples():
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.models import LVType, LVTypeKind
    from lv_trans.saved_graph import graph_runtime
    from lv_trans.saved_graph.aggregate_evidence import SavedAggregateLayouts
    from lv_trans.saved_graph.graph_rules import nmux

    typ = LVType(kind=LVTypeKind.PRIMITIVE, underlying_type="MeasureData", measure_flavor="Float64Waveform")
    aggregate = SimpleNamespace(id="wave", direction="input", nmux_role="agg", lv_type=typ)
    lane = SimpleNamespace(id="attrs", direction="output", nmux_role="list", nmux_field_index=7)
    ctx = SimpleNamespace(resolve=lambda name: name, make_output_var=lambda name, *args, **kwargs: name)
    node = SimpleNamespace(id="read", node_type="nMux", terminals=[aggregate, lane])
    fragment = nmux(node, ctx, SavedAggregateLayouts(None))
    wave = ((12, 37), 0.5, [2.0, 4.0], (False, 0, ""), {"name": "sensor"})
    namespace = {"wave": wave, "_front": graph_runtime}
    tree = ast.Module(body=fragment.statements, type_ignores=[])
    exec(compile(tree, "<waveform slot>", "exec"), namespace)
    assert namespace[fragment.bindings["attrs"]] == {"name": "sensor"}
    assert wave[2] == [2.0, 4.0]


def test_saved_match_pattern_stops_after_the_string_even_for_empty_matches():
    from lv_trans.saved_graph.match_pattern import match_pattern

    assert match_pattern("12", "[0-9]*", 3) == ("12", "", "", -1)
    assert match_pattern("a12", "[0-9]*", 0) == ("", "", "a12", 0)
    assert match_pattern("a12", "[0-9]*", 1) == ("a", "12", "", 3)


def test_packaged_queue_runtime_preserves_fifo_timeout_errors_and_lifetime(tmp_path, monkeypatch):
    from importlib import import_module
    from lv_trans.saved_graph.saved_graph_consumer import RuntimeDelivery

    RuntimeDelivery().write(tmp_path / "converted_queue_test")
    monkeypatch.syspath_prepend(str(tmp_path))
    runtime = import_module("converted_queue_test.queue_runtime")
    queue, created, error = runtime.obtain_queue("named", 2, True, "String", None)
    dup, reused, _ = runtime.obtain_queue("named", 8, False, "String", None)
    assert created and not reused and queue is not dup and error == (False, 0, "")
    assert runtime.enqueue_element(queue, ["fifo"], 0, False, None)[0] is False
    assert runtime.enqueue_element(dup, ["priority"], 0, True, None)[0] is False
    assert runtime.enqueue_element(queue, ["blocked"], 0, False, None)[0] is True
    status = runtime.get_queue_status(dup, True, None)
    assert (status.max_size, status.elements) == (2, [["priority"], ["fifo"]])
    name, remaining, error = runtime.release_queue(queue, False, (True, 10, "upstream"))
    assert (name, remaining, error) == ("named", [["priority"], ["fifo"]], (True, 10, "upstream"))
    assert runtime.dequeue_element(dup, 0, [], None)[:2] == (["priority"], False)
    assert runtime.release_queue(dup, True, None)[1] == [["fifo"]]
    result = runtime.dequeue_element(dup, 0, [], None)
    assert result[:2] == ([], True) and result[2].code == 1
    assert runtime.obtain_queue("named", 2, False, "String", None)[2].code == 1100


def test_python_saved_aggregate_logic_uses_typed_leaves_and_matching_elements():
    from lv_trans.saved_graph.graph_runtime import aggregate_logic, make_cluster

    arrays = ("array", ("boolean", None))
    assert aggregate_logic("and", [[True, False, True], [False, True]], arrays) == [False, False]
    assert aggregate_logic("not", [[True, False]], arrays) == [False, True]
    integers = ("array", ("integer", (8, False)))
    assert aggregate_logic("nand", [[3, 7, 63], [1, 12]], integers) == [254, 251]
    assert aggregate_logic("and", [[1.5, 7.5, -3.5], [3, 1, -1]], integers) == [2, 0, 0]
    assert aggregate_logic("and", [[7], []], integers) == []
    cluster = ("cluster", [("enabled", ("boolean", None)), ("mask", ("integer", (32, True)))])
    result = aggregate_logic("xor", [make_cluster([True, 15], ("enabled", "mask")),
                                     {"enabled": True, "mask": 6}], cluster)
    assert result.mask == 9 and result.enabled is False


def test_python_saved_spreadsheet_formats_cells_and_terminates_rows():
    import os
    from lv_trans.saved_graph.graph_runtime import array_to_spreadsheet_string

    values = [[1.5, -2.5], [3.0, 0.0]]
    assert array_to_spreadsheet_string(values, "%d", "", 2) == "2\t-2" + os.linesep + "3\t0" + os.linesep
    assert array_to_spreadsheet_string(values, "%.1f", ",", 2) == "1.5,-2.5" + os.linesep + "3.0,0.0" + os.linesep
    assert array_to_spreadsheet_string([], "%f", ",", 2) == ""
    assert array_to_spreadsheet_string(["text", "more"], "%s", ",", 1) == "text,more" + os.linesep
    with pytest.raises(ValueError, match="Unsupported saved spreadsheet format"):
        array_to_spreadsheet_string(values, "%f %f", ",", 2)


def test_python_saved_matrix_indexes_and_real_primitives():
    import math
    from lv_trans.saved_graph.graph_runtime import index_cell, index_column, numeric_unary

    matrix = [[1, 2], [3, 4]]
    assert index_column(matrix, 0) == [1, 3]
    assert index_column(matrix, 2) == []
    assert index_cell(matrix, 1, 0, 0) == 3
    assert index_cell(matrix, -1, 0, 0) == 0
    assert index_cell(matrix, 0, 3, "") == ""
    assert numeric_unary("square", [2, 16], "NumUInt8") == [4, 0]
    assert numeric_unary("reciprocal", -0.0, "NumFloat64") == -math.inf
    assert math.isnan(numeric_unary("sqrt", -1.0, "NumFloat64"))
    assert numeric_unary("sqrt", [4, 9], "NumFloat32") == [2.0, 3.0]


def test_saved_column_insert_and_subset_bind_the_wired_dimension():
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.codegen import nodes
    from lv_trans.saved_graph import graph_runtime, lv_runtime
    from lv_trans.saved_graph.graph_rules import graph_rules

    scalar = SimpleNamespace(kind="primitive", underlying_type="NumFloat64")
    integer = SimpleNamespace(kind="primitive", underlying_type="NumInt32")
    def array(rank):
        return SimpleNamespace(kind="array", dimensions=rank, element_type=scalar,
                               typedef_name=None, typedef_path=None)

    def term(index, name, typ):
        return SimpleNamespace(index=index, id=name, direction="output" if index == 1 else "input",
                               lv_type=typ)

    matrix = [[1, 2], [3, 4], [5, 6]]
    values = {"matrix": matrix, "col": 1, "block": [[7, 8], [9, 10]], "vector": [11, 12, 13, 14]}
    node = SimpleNamespace(id="insert", name="Insert Into Array", prim_id=None, node_type="aInsert",
                           terminals=[term(0, "matrix", array(2)), term(1, "out", array(2)),
                                      term(2, "row", integer), term(3, "col", integer),
                                      term(4, "block", array(2)), term(5, "vector", array(1))])
    ctx = SimpleNamespace(is_wired=lambda key: key in values,
                          resolve=lambda key: key if key in values else None,
                          make_output_var=lambda name, *args, **kwargs: name)

    def run():
        fragment = nodes._generate_primitive(node, ctx)
        namespace = dict(values, _front=graph_runtime, _lv=lv_runtime)
        exec(compile(ast.Module(body=fragment.statements, type_ignores=[]), "<saved array>", "exec"), namespace)
        return namespace[fragment.bindings["out"]]

    with graph_rules(None):
        assert run() == [[1, 7, 8, 11, 2], [3, 9, 10, 12, 4], [5, 0, 0, 13, 6]]
        assert isinstance(run()[2][1], float)
        assert matrix == [[1, 2], [3, 4], [5, 6]]
        values["col"] = 3
        assert run() == matrix
        values.update(matrix=[], col=0)
        node.terminals.pop()
        assert run() == values["block"]
        values["row"] = 0
        with pytest.raises(ValueError, match="one wired index"):
            run()
        del values["row"]
        node.node_type = "subset"
        node.terminals[2:] = [term(i, name, integer) for i, name in
                              enumerate(("row", "rows", "col", "cols"), 2)]
        values.update(matrix=matrix, col=1)
        assert run() == [[2], [4], [6]]
        values.update(row=-1, rows=2, cols=0)
        assert run() == [[], []]
        assert lv_runtime.array_subset([1, 2, 3], -1, 2) == [1, 2]
        assert lv_runtime.array_subset([1, 2, 3], 0, -1) == []


def test_saved_case_initializes_unwired_matrix_output_per_call():
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.codegen.nodes.case import _pre_declare_outputs

    outer = SimpleNamespace(id="out", direction="output", lv_type=SimpleNamespace(kind="array"))
    node = SimpleNamespace(terminals=[outer])
    ctx = SimpleNamespace(parameter_var_names=lambda: set(), tunnels=lambda node: [])
    statements = _pre_declare_outputs(node, {"out": "result"}, ctx)
    first, second = {}, {}
    tree = ast.fix_missing_locations(ast.Module(body=statements, type_ignores=[]))
    code = compile(tree, "<case output>", "exec")
    exec(code, first)
    first["result"].append(1)
    exec(code, second)
    assert second["result"] == []


def test_saved_array_arithmetic_uses_terminal_shape_width_and_inversion():
    from types import SimpleNamespace

    from lv_trans._vendor.lvkit.codegen import nodes
    from lv_trans.saved_graph import graph_runtime, lv_runtime
    from lv_trans.saved_graph.graph_rules import graph_rules

    double = SimpleNamespace(kind="primitive", underlying_type="NumFloat64")
    matrix = SimpleNamespace(kind="array", dimensions=2, element_type=double,
                             typedef_name=None, typedef_path=None)
    output = SimpleNamespace(id="out", index=0, direction="output", lv_type=matrix, inverted=False)
    right = SimpleNamespace(id="right", index=1, direction="input", lv_type=double, inverted=True)
    left = SimpleNamespace(id="left", index=2, direction="input", lv_type=matrix, inverted=False)
    node = SimpleNamespace(id="arithmetic", node_type="prim", prim_id=1051,
                           terminals=[output, right, left])
    ctx = SimpleNamespace(resolve=lambda name: name,
                          make_output_var=lambda name, *args, **kwargs: name)

    def execute(fragment, scalar=3.0, left=None):
        namespace = {"_front": graph_runtime, "_lv": lv_runtime,
                     "left": [[1.0, 4.0], [2.0, -3.0]] if left is None else left, "right": scalar}
        exec(compile(ast.Module(body=fragment.statements, type_ignores=[]), "<array arithmetic>", "exec"), namespace)
        return namespace[fragment.bindings[output.id]]

    with graph_rules(None):
        assert execute(nodes._generate_primitive(node, ctx)) == [[-2.0, 1.0], [-1.0, -6.0]]
        node.node_type, node.prim_id, node.operation = "cpdArith", None, "add"
        output.inverted = True
        assert execute(nodes._generate_primitive(node, ctx)) == [[2.0, -1.0], [1.0, 6.0]]
        signed = SimpleNamespace(kind="primitive", underlying_type="NumInt8")
        matrix.element_type = right.lv_type = signed
        node.node_type, node.prim_id = "prim", 1051
        fragment = nodes._generate_primitive(node, ctx)
        assert execute(fragment, -128, [[1, 4], [2, -3]]) == [[-127, -124], [-126, 125]]
        node.prim_id, node.terminals = 1057, [output, left]
        left.index = 1
        assert execute(nodes._generate_primitive(node, ctx), left=[[127, -1]]) == [[-128, 0]]
        node.prim_id = 1058
        assert execute(nodes._generate_primitive(node, ctx), left=[[-128, 0]]) == [[127, -1]]
        matrix.element_type, node.prim_id = double, 1076
        assert execute(nodes._generate_primitive(node, ctx), left=[[1.2, -1.5]]) == [[2.0, -1.0]]


def test_fresh_graph_index_rows_and_search_scope():
    from lv_trans.saved_graph.graph_runtime import index_row, search_array
    values = [["a"], ["b", "c"]]
    assert [index_row(values, i) for i in range(4)] == [["a"], ["b", "c"], [], []]
    assert index_row(values, -1) == []
    assert [search_array([2, 0], i) for i in range(4)] == [1, -1, 0, -1]



def test_fresh_graph_replacement_unwired_indices_advance():
    from lv_trans.saved_graph.graph_runtime import replace_typed
    assert replace_typed([False] * 4, [(None, True, False), (None, True, False),
                                     (3, True, False)], ("scalar", "Boolean")) == [True, True, False, True]



def test_fresh_frontend_failure_keeps_diagnostic_and_cause():
    from contextlib import nullcontext
    from lv_trans.saved_graph.direct_graph_frontend import DirectGraphFrontend, GraphFrontendError
    frontend = object.__new__(DirectGraphFrontend)
    frontend.checkpoint = lambda: None
    frontend._rules = nullcontext
    def fail(path):
        raise ValueError("missing saved operation")
    frontend._build_once = fail
    with pytest.raises(GraphFrontendError) as captured:
        frontend.build("Example.vi")
    assert captured.value.diagnostic["code"] == "GRAPH_LOWERING_FAILED"
    assert captured.value.diagnostic["path"] == "Example.vi"
    assert isinstance(captured.value.__cause__, ValueError)


def test_saved_while_and_formatted_values_roundtrip():
    source = SOURCE.replace("    result = list(array_in or [])", """    result = list(array_in or [])
    n = 0
    while n < 3:
        result.append(n)
        n = n + 1""").replace('"panel only"', 'f"{n:02d}:{result[0]!r}"')
    module = module_from_dict(json.loads(json.dumps(module_to_dict(fixture(source)))))
    answer = emit(module)["fixture"]([9])
    assert answer.array_out == [9, 0, 1, 2, 2, 4]
    assert answer.json_string == "03:9"


def test_saved_constant_reader_accepts_data_and_rejects_code():
    from lv_trans.saved_graph.graph_rules import saved_literal
    assert saved_literal("{'a': [Variant(), Path('C/a'), -2]}") == {"a": [None, "C/a", -2]}
    for text in ("open('file')", "Variant(7)", "obj.method()", "[x for x in data]"):
        with pytest.raises(ValueError):
            saved_literal(text)


def test_error_merge_preserves_first_error_then_first_warning():
    from lv_trans.saved_graph.graph_runtime import make_cluster, merge_errors
    def error(status, code):
        return make_cluster([status, code, str(code)], ["status", "code", "source"])
    warning, first, second = error(False, 1), error(True, 2), error(True, 3)
    assert merge_errors([None, warning, [first, second]]) == first
    assert merge_errors([None, warning]) == warning
    assert merge_errors([]) == (False, 0, "")


def test_unflatten_keeps_remainder_and_error_flow():
    from lv_trans.saved_graph.graph_runtime import unflatten, make_cluster
    schema = ("array", ("scalar", "NumInt32"))
    data = bytes.fromhex("00000002ffffffff000000077461696c")
    assert unflatten(data, schema)[1:] == ([-1, 7], b"tail")
    error = make_cluster([True, 123, "upstream"], ["status", "code", "source"])
    assert unflatten(data, schema, error=error, prototype=[10]) == (error, [10], data)
    answer = unflatten(data[:6], schema, prototype=[])
    assert answer[0].status and answer[0].code == 74
    assert answer[1:] == ([], data[:6])


def test_variant_codec_rejects_truncation_and_unknown_versions():
    from lv_trans.saved_graph.variant_support import unflatten_native_variant
    assert unflatten_native_variant(b"") is None
    with pytest.raises(ValueError, match="truncated"):
        unflatten_native_variant(b"\x20")
    with pytest.raises(NotImplementedError, match="version"):
        unflatten_native_variant(b"\x99\x00\x00\x00")
    with pytest.raises(ValueError, match="descriptor count"):
        unflatten_native_variant(bytes.fromhex("20008000ffffffff"))


def test_variant_codec_retains_schema_and_trailing_bytes():
    from lv_trans.saved_graph.variant_support import unflatten_native_variant
    data = bytes.fromhex("20008000 00000001 0005 000300 0001 0000 ffffffff 00000000")
    value = unflatten_native_variant(data + b"tail")
    assert value.value == -1
    assert value.type_name == "I32"
    assert value.schema == ("primitive", None, "NumInt32")
    assert value.remainder == b"tail"
    for size in range(1, len(data)):
        with pytest.raises((ValueError, NotImplementedError)):
            unflatten_native_variant(data[:size])


def test_u8_flatten_preserves_upstream_error():
    from lv_trans.saved_graph.graph_runtime import flatten_u8, make_cluster
    assert flatten_u8(255)[1] == "\xff"
    error = make_cluster([True, 42, "source"], ["status", "code", "source"])
    assert flatten_u8(255, error) == (error, "")


def test_worker_saved_cluster_defaults_are_fresh_and_keep_variant():
    import sys
    if sys.version_info < (3, 10):
        pytest.skip("lvkit worker requires Python 3.10")
    pytest.importorskip("networkx")
    pytest.importorskip("PIL")
    from lv_trans._vendor.lvkit.models import ClusterField, LVType, LVTypeKind
    from lv_trans.saved_graph.graph_rules import cluster_constant
    from lv_trans.saved_graph import graph_runtime
    numeric = LVType(LVTypeKind.PRIMITIVE, underlying_type="NumInt32")
    variant = LVType(LVTypeKind.PRIMITIVE, underlying_type="LVVariant")
    array = LVType(LVTypeKind.ARRAY, element_type=numeric, dimensions=1)
    cluster = LVType(LVTypeKind.CLUSTER, fields=[ClusterField("Saved Values", array),
                                                 ClusterField("Variant", variant)])
    expression = cluster_constant(cluster, "{'Saved Values': [7, -1], 'Variant': Variant()}")
    values = [eval(expression, {"_front": graph_runtime}) for _ in range(2)]
    assert values[0] == ([7, -1], None)
    values[0][0].append(9)
    assert values[1][0] == [7, -1]


def test_numeric_string_array_returns_last_offset():
    from lv_trans.saved_graph.graph_runtime import fractional_number, decimal_number
    assert fractional_number(["1.25x", "2e2rest"]) == ([1.25, 200.0], 3)
    assert fractional_number([], -1) == ([], 0)
    assert decimal_number("-4.8x") == (-4, 2)
    assert decimal_number("x", default=-9) == (-9, 0)
    assert decimal_number("300", width=8) == (127, 3)
    assert decimal_number("-999", width=8) == (-128, 4)


def test_array_initialization_coerces_dimensions_and_copies_values():
    from lv_trans.saved_graph.graph_runtime import initialize_array
    result = initialize_array([3], [2.5, 1])
    assert result == [[[3]], [[3]]]
    result[0][0].append(4)
    assert result[1][0] == [3]
    assert initialize_array(1, [-1]) == []


def test_worker_hooks_restore_on_failure():
    import sys
    if sys.version_info < (3, 10):
        pytest.skip("lvkit worker requires Python 3.10")
    pytest.importorskip("networkx")
    pytest.importorskip("PIL")
    from lv_trans._vendor.lvkit.codegen import builder
    from lv_trans._vendor.lvkit.codegen.nodes import subvi
    from lv_trans._vendor.lvkit.models import Terminal
    from lv_trans._vendor.lvkit.parser import vi
    from lv_trans.saved_graph.direct_graph_frontend import DirectGraphFrontend, GraphFrontendError
    originals = (builder.classify_error_node, builder.needs_error_handling,
                 Terminal.is_error_cluster, subvi.generate, vi._decode_element)
    frontend = DirectGraphFrontend()
    with pytest.raises(GraphFrontendError):
        frontend.build("missing-saved-graph.vi")
    assert originals == (builder.classify_error_node, builder.needs_error_handling,
                         Terminal.is_error_cluster, subvi.generate, vi._decode_element)


def test_local_call_names_use_saved_selectors_and_preserve_original_ir():
    from lv_trans.saved_graph.local_names import apply_local_names

    module = fixture("""from typing import NamedTuple
from .sub import sub as call_sub
class Result(NamedTuple):
    array_out: list
    json_string: str
def fixture(array_in=None):
    sub_result_110 = call_sub(ring=5)
    sub_result_120 = call_sub(ring=4)
    return Result(array_out=[sub_result_110.out, sub_result_120.out], json_string="panel only")
""")
    before = module_to_dict(module)
    named, evidence = apply_local_names(module)
    assert module_to_dict(module) == before
    assert [(row["uid"], row["name"], row["reason"]) for row in evidence] == [
        ("110", "out_ring_5_result", "saved_selector"),
        ("120", "out_ring_4_result", "saved_selector"),
    ]
    assert named.terminals == module.terminals
    py, _ = PythonGenerator().generate(named, [])
    header, source = CGenerator().generate(named, [])
    assert "sub_result_110" not in py + source and "out_ring_5_result" in py + source
    assert CGenerator().generate(module, [])[0] == header


def test_workbench_naming_child_accepts_only_cited_private_names(tmp_path):
    from types import SimpleNamespace
    import threading
    from lv_trans.saved_graph.name_advisor import suggest_workbench_names
    from lv_trans.saved_graph.local_names import apply_local_names

    module = fixture("""from typing import NamedTuple
from .sub import sub as call_sub
class Result(NamedTuple):
    array_out: list
    json_string: str
def fixture(array_in=None):
    sub_result_110 = call_sub()
    sub_result_120 = call_sub()
    return Result(array_out=[sub_result_110.out, sub_result_120.out], json_string="panel only")
""")
    class Child:
        canceled = False
        closed = False
        def stream(self, messages, stop):
            items = json.loads(messages[-1]["content"])["items"]
            assert all(set(row) in ({"id", "facts"}, {"id", "facts", "check"}) for row in items)
            yield json.dumps({"items": [{"id": items[0]["id"], "name": "sub_result", "evidence": ["1"]},
                                       {"id": items[-1]["id"], "name": "invented_result", "evidence": ["1"]}]})
        def cancel(self):
            self.canceled = True
        def close_scope(self):
            self.closed = True

    child = Child()
    execution = SimpleNamespace(client=SimpleNamespace(profile=object(), _new_child_client=lambda _: child),
                                stop_event=threading.Event())
    proposals, status = suggest_workbench_names(execution, SimpleNamespace(path=tmp_path),
        {"fixture": SimpleNamespace(ok=True, ir=module_to_dict(module))})
    assert proposals == {"fixture": {"sub_result_110": "sub_result"}}
    assert status["suggested"] == 1 and child.closed and child.canceled
    _, names = apply_local_names(module, proposals["fixture"])
    assert [row["reason"] for row in names] == ["subagent_grounded", "structural_ordinal"]

def test_disabled_type_evidence_is_same_frame_and_restores_saved_edges(monkeypatch):
    from dataclasses import dataclass
    import sys
    from types import ModuleType, SimpleNamespace
    from lv_trans.saved_graph.graph_type_evidence import _disabled_boundaries

    @dataclass
    class Numeric:
        underlying_type: str
        kind: str = "numeric"

    class Diagram(SimpleNamespace):
        pass

    prefix = "lv_trans._vendor.lvkit"
    modules = {prefix + name: ModuleType(prefix + name) for name in (".graph", ".graph.models", ".models")}
    modules[prefix + ".graph.models"].DisableStructureNode = Diagram
    modules[prefix + ".models"].DisableStructureKind = SimpleNamespace(DIAGRAM="diagram")
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    def terminal(uid, typ=None, *, frame=None):
        return SimpleNamespace(id=uid, lv_type=typ, boundary="inner" if frame is not None else "outer",
                               tunnel_type="commentTun", frame=frame)

    disabled = terminal("disabled", frame=0)
    ambiguous = terminal("ambiguous", frame=0)
    enabled = terminal("enabled", frame=1)
    outer = terminal("outer", Numeric("NumInt32"))
    structure = Diagram(id="structure", kind="diagram", active_frame=1,
                        frames=[SimpleNamespace(selector_value=0), SimpleNamespace(selector_value=1)],
                        terminals=[disabled, ambiguous, enabled, outer])
    same_frame = SimpleNamespace(id="wire", terminals=[terminal("u16", Numeric("NumUInt16")),
                                                       terminal("i32", Numeric("NumInt32"))])

    def edge(source, dest, tunnel=None):
        return {"source": SimpleNamespace(node_id=source[0], terminal_id=source[1]),
                "dest": SimpleNamespace(node_id=dest[0], terminal_id=dest[1]), "tunnel_type": tunnel}

    blocked = edge(("structure", "disabled"), ("structure", "outer"), "commentTun")
    active = edge(("structure", "enabled"), ("structure", "outer"), "commentTun")
    wire = edge(("wire", "u16"), ("structure", "disabled"))
    edges = [blocked, active, wire, edge(("wire", "u16"), ("structure", "ambiguous")),
             edge(("wire", "i32"), ("structure", "ambiguous"))]
    graph = SimpleNamespace(out_edges=lambda nid, **_: [(nid, "", 0, e) for e in edges if e["source"].node_id == nid])
    saved_source = blocked["source"]
    evidence = {}
    with pytest.raises(RuntimeError, match="interrupted"):
        with _disabled_boundaries(graph, [structure, same_frame], evidence):
            assert blocked["source"] is None and active["source"] is not None and wire["source"] is not None
            raise RuntimeError("interrupted")
    assert blocked["source"] is saved_source
    assert set(evidence) == {"disabled", "ambiguous"}
    desc, provenance = evidence["disabled"]
    assert desc["numeric_format"]["encoding"] == "NumUInt16" and provenance == "saved_disabled_frame_wire"
    desc, provenance = evidence["ambiguous"]
    assert desc["kind"] == "Unknown" and provenance == "disabled_frame_type_unresolved"
