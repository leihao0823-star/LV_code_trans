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
    from types import SimpleNamespace as NS
    from lv_trans.saved_graph.graph_rules import cluster_constant
    from lv_trans.saved_graph import graph_runtime
    numeric = NS(kind="primitive", underlying_type="NumInt32")
    variant = NS(kind="primitive", underlying_type="LVVariant")
    array = NS(kind="array", element_type=numeric)
    cluster = NS(kind="cluster", fields=[NS(name="Saved Values", type=array),
                                         NS(name="Variant", type=variant)])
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
