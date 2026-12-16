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
    from lv_trans.agent.report_pages import analysis_logic, interface_rows

    ir = module_to_dict(fixture())
    document = {"representation": "saved-graph-ir-json", "ir": ir}
    raw = json.dumps(document, indent=2)

    label, view = analysis_logic("Fixture.vi", raw)
    assert "/ir/body/0/attrs/saved_graph" in label and "a" * 64 in label
    assert '["output",null,"json_string"]' in view and len(view + label) < len(raw)
    assert interface_rows(view) == [
        '# 接口声明 输入 连接板槽 1 "array_in" = Array[1D]<NumInt32>，入口缺省 null',
        '# 接口声明 输出 连接板槽 0 "array_out" = Array[1D]<NumInt32>',
        '# 接口声明 输出 仅面板 "json_string" = String',
    ]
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


def test_typed_interface_keeps_nested_order_and_rejects_conflicting_evidence():
    from lv_trans.agent.report_pages import _interface_rows

    detail = {"kind": "Array", "rank": 2, "shape": [3, None], "element_type": {
        "kind": "Cluster", "fields": [
            {"name": "index", "type": {"kind": "U32", "numeric_format": {
                "encoding": "NumUInt16", "width": 16, "signed": False, "representation": "integer"}}},
            {"name": "data", "type": {"kind": "Cluster", "fields": [
                {"name": "label", "type": {"kind": "String"}}]}},
        ]}}
    pin = {"direction": "input", "slot": 4, "name": "arg", "public_name": "source",
           "label": "Source Data", "uid": "term"}
    graph = {"terminal_types": {"term": {"resolved": True, "type_id": "type"}},
             "type_pool": {"type": detail}}
    header = {"connector_bindings": [pin], "saved_graph": graph,
              "type_contract": {"connectors": [{"direction": "input", "name": "source", "type": detail}]}}
    rows = _interface_rows({}, header, [])
    assert rows == [
        '# 接口声明 输入 连接板槽 4 "arg"（标签 "Source Data"）（公开名 "source"） = Array[2D,shape=[3,null]]<Cluster(2字段)>',
        '# 接口字段 输入 "arg".元素.字段[0] "index" = NumUInt16',
        '# 接口字段 输入 "arg".元素.字段[1] "data" = Cluster{"label": String}',
    ]
    graph["type_pool"]["type"] = {"kind": "Variant"}
    with pytest.raises(ValueError, match="saved graph terminal"):
        _interface_rows({}, header, [])


def test_multidimensional_interface_uses_the_saved_rank_once():
    from lv_trans.agent.report_pages import _declared_type
    from lv_trans.ir.type_codec import array_type, type_to_dict
    from lv_trans.ir.types import LvType, LvTypeKind

    for rank in (1, 2, 3):
        source = array_type(LvType(LvTypeKind.STRING), rank)
        assert _declared_type(type_to_dict(source)) == "Array[{}D]<String>".format(rank)
    record = LvType(LvTypeKind.CLUSTER, fields=[("samples", array_type(LvType(LvTypeKind.STRING), 2))])
    assert _declared_type(type_to_dict(array_type(record, 2))) == 'Array[2D]<Cluster{"samples": Array[2D]<String>}>'


def test_call_site_count_separates_repeated_targets_and_structure_scopes():
    from lv_trans.agent.report_pages import _call_counts

    calls = [{"callee": "prefix/lookup.vi", "frame_scope": "enabled"}] * 3
    calls += [{"callee": "prefix/lookup.vi", "frame_scope": "disabled"}]
    text = _call_counts(calls)
    assert "共 4 处" in text and '["lookup.vi","enabled",3]' in text and '["lookup.vi","disabled",1]' in text


def test_cluster_output_evidence_keeps_direct_index_separate_from_subvi_output():
    from lv_trans._vendor import ast_compat as ast
    from lv_trans.agent.report_pages import _output_wires

    source = """def _lv_body_example(indexes, scales):
    indexes = indexes or []
    first = _lv.index_array(indexes, 0, 0)
    child = _front.call_saved_vi(update, 'example:42', scales=scales, indexes=indexes)
    scale = _num.sgl(_lv.index_array(child.scales, 0, 0))
    output = _front.replace_fields(blank, [([(0, 'index')], first), ([(1, 'scale')], scale)])
    return output
"""
    evidence = _output_wires(ast.parse(source), ast)
    assert '"index":"index_array(indexes, 0, 0)"' in evidence
    assert '"scale":"sgl(index_array(子VI调用点(example:42).scales, 0, 0))"' in evidence
    assert not _output_wires(ast.parse(source.replace("indexes = indexes or []", "if ready: return blank")), ast)


def test_saved_calibration_ratio_preserves_the_numerator_and_sign():
    from lv_trans._vendor import ast_compat as ast
    from lv_trans.agent.report_pages import _exact_constants

    source = "def _lv_body_scale(x):\n    return x * 0.00030517578125, -0.000244140625, 0.1"
    evidence = _exact_constants(ast.parse(source), ast)
    assert "0.00030517578125 = 5/16384" in evidence
    assert "-0.000244140625 = -1/4096" in evidence
    assert "0.1 =" not in evidence


def test_archive_relocation_preserves_verified_graph_and_rejects_stale_digest():
    from lv_trans.saved_graph.parallel_walk import _relocate_ir
    from lv_trans.saved_graph.saved_graph_ir import _digest

    path = "old/Library.llb/Member.vi"
    destination = "current/Library.llb/Member.vi"
    graph = {"calls": [{"callee": path, "call_uid": path + "::42"}]}
    attrs = {"graph_sha256": _digest(graph), "saved_graph": graph}
    ir = {"body": [{"attrs": attrs}]}
    moved = _relocate_ir(ir, {path.lower(): destination})["body"][0]["attrs"]
    assert moved["saved_graph"]["calls"] == [{"callee": destination, "call_uid": destination + "::42"}]
    assert moved["graph_sha256"] == _digest(moved["saved_graph"]) != attrs["graph_sha256"]
    assert graph["calls"][0]["callee"] == path
    attrs["graph_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="digest mismatch"):
        _relocate_ir(ir, {path.lower(): destination})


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


def test_call_boundary_preserves_fields_and_narrows_only_changed_numeric_representations():
    from types import SimpleNamespace
    from lv_trans.saved_graph.graph_rules import call_wire_coercion
    from lv_trans.saved_graph.graph_runtime import coerce_shape, make_cluster

    def scalar(encoding):
        return SimpleNamespace(kind="primitive", underlying_type=encoding)

    def cluster(encoding):
        return SimpleNamespace(kind="cluster", fields=[
            SimpleNamespace(name="AI Index", type=scalar(encoding)),
            SimpleNamespace(name="Resolver P", type=scalar(encoding)),
            SimpleNamespace(name="gain", type=scalar("NumFloat32"))])

    src, dst = cluster("NumInt32"), cluster("NumUInt8")
    schema = call_wire_coercion(src, dst)
    assert schema == ("fields", [(0, "ai_index", ("scalar", "NumUInt8")),
                                 (1, "resolver_p", ("scalar", "NumUInt8"))])
    values = make_cluster([259, -1, 0.5], ["ai_index", "resolver_p", "gain"])
    assert coerce_shape(values, schema) == (3, 255, 0.5)
    assert values == (259, -1, 0.5)
    assert call_wire_coercion(src, src) is None
    def matrix(element):
        return SimpleNamespace(kind="array", dimensions=2, element_type=element)
    assert coerce_shape([[values]], call_wire_coercion(matrix(src), matrix(dst))) == [[(3, 255, 0.5)]]


def test_cluster_wire_uses_source_field_names_and_declares_destination_names():
    from types import SimpleNamespace
    from lv_trans.saved_graph.graph_rules import call_wire_coercion
    from lv_trans.saved_graph.graph_runtime import coerce_shape, make_cluster

    def record(names, kinds):
        return SimpleNamespace(kind="cluster", fields=[
            SimpleNamespace(name=name, type=SimpleNamespace(kind="primitive", underlying_type=kind))
            for name, kind in zip(names, kinds)])

    source = record(["Glyph Index", "Raw"], ["String", "NumInt32"])
    target = record(["Cell Type", "Saved"], ["String", "NumUInt8"])
    schema = ("array", call_wire_coercion(source, target))
    original = make_cluster(["A", 259], ["glyph_index", "raw"])
    for entry in (original, {"raw": 259, "glyph_index": "A"}):
        value, = coerce_shape([entry], schema)
        assert value.names == ("cell_type", "saved")
        assert value.cell_type == "A" and value.saved == 3
    assert original.names == ("glyph_index", "raw") and original.raw == 259
    assert coerce_shape([], schema) == []


def test_float_divide_preserves_original_single_precision_nan_bits_at_zero():
    import struct
    from lv_trans.saved_graph.lv_runtime import float_divide

    def raw(value):
        return struct.pack(">f", value).hex()

    for divisor in (0.0, -0.0):
        assert raw(float_divide(0.0, divisor)) == "ffc00000"
        assert raw(float_divide(-0.0, divisor)) == "ffc00000"
        for bits in ("ffc12345", "7fc23456"):
            value = struct.unpack(">f", bytes.fromhex(bits))[0]
            assert raw(float_divide(value, divisor)) == bits
    assert raw(float_divide(-1.0, -0.0)) == "7f800000"


def test_call_argument_field_renaming_requires_the_exact_write_and_original_endpoints():
    from copy import deepcopy
    import ast
    from scripts.verify_vi_answer_batch import grade_visible_call_slots

    schema = ["cluster", [["new", ["scalar", ""], "old"]]]
    field = dict(path=[[0, "New"]], source="Old", destination="New", kinds=["String", "String"])
    edge = dict(diagram="3", wire="7", source="9", sink="11", fields=[field], endpoints_match=True, schema=schema)
    pin = dict(node="14", diagram="3", wire="7", terminal="11", entry="child", side="input", public_name="config",
               raw_label="child.vi", child="child.vi", saved_direction_matches=True, connector_type_matches=True)
    facts = [dict(kind="子VI接线槽位", native=pin, status="待证"),
             dict(kind="簇接线字段名变化", scope="3", native=dict(field, wire="7", source_uid="9", sink_uid="11"), status="待证")]
    source = "out = _front.call_saved_vi(call_child, 'root:14', config=_front.coerce_shape(x, {!r}))".format(schema)
    def checked(text, observed):
        rows = deepcopy(facts)
        grade_visible_call_slots(ast.parse(text).body, rows, aggregate_casts=[observed])
        return rows[-1]["status"] != "待证"

    assert checked(source, edge)
    assert not checked(source.replace("'old'", "'other'"), edge)
    assert not checked(source.replace("root:14", "root:13"), edge)
    assert not checked(source, dict(edge, source="8"))


def test_member_interface_evidence_requires_bound_section_order_and_nested_fields():
    from scripts.verify_vi_answer_batch import checked_member_interfaces, mark_member_interfaces

    source = "a" * 64
    child = "b" * 64
    value = {"kind": "String", "fields": [], "element_type": None}
    nested = {"kind": "Cluster", "fields": [{"name": "Message", "type": value}]}
    pins = [{"direction": "input", "slot": 11, "name": "data", "type": nested},
            {"direction": "output", "slot": 3, "name": "text", "type": value}]
    original = {"pins": pins, "own_connector": {"positions": [
        {"direction": "output", "slot": 3, "name": "text", "rule": "推荐"}]}}
    members = [{"source": source, "vi": "Root.vi"}, {"source": child, "vi": "Child.vi"}]
    block = ('**接口**\n\n- 输入槽 11 `data`，类型 `Cluster(1字段)`\n'
             '- 输出槽 3 `text`，类型 `String`，接线推荐\n\n有序字段\n\n'
             '- 输入 "data".字段[0] "Message" = String\n\n**执行逻辑与写入**\n\n'
             '- 写入输出 `text` ← `data`\n\n'
             '模型给出的端子、语句顺序、分支作用域和每个返回端子的表达式已与本 VI 的完整保存图逻辑逐项比对。')
    chunks = ["### {}\n\n精简框图逻辑（源 VI SHA-256 {}，原报告）\n\n{}".format(
        member["vi"], member["source"], block) for member in members]
    footer = "原始框图对照（保存图 IR）：reports/0123456789abcdef-ir.json"
    record = {"source": source, "answer": "\n\n".join(chunks + [footer])}
    originals = {source: original, child: original}
    result = checked_member_interfaces(record, members, originals)
    assert [r["source"] for r in result] == [source, child]
    assert result[0]["ports"][1]["wiring"] == "推荐"
    for before, after in [('字段[0] "Message"', '字段[0] "Other"'), ("输出槽 3", "输出槽 1"),
                          ("类型 `String`", "类型 `Boolean`")]:
        changed = dict(record, answer=record["answer"].replace(before, after, 1))
        assert [r["source"] for r in checked_member_interfaces(changed, members, originals)] == [child]
    assert not checked_member_interfaces(dict(record, answer=record["answer"].replace(child, source)), members, originals)
    item = {"source": child, "facts": [{"kind": "端子", "status": "待证", "native": ["output", 3, "text", value]}]}
    mark_member_interfaces(item, result[:1])
    assert item["facts"][0]["status"] == "待证"
    mark_member_interfaces(item, result)
    assert item["facts"][0]["status"] != "待证"


def test_native_cluster_label_inventory_preserves_order_and_wire_direction():
    from xml.etree import ElementTree as ET
    from scripts.verify_vi_answer_batch import native_indicator_schema

    src = ET.fromstring('<TypeDesc Type="Cluster"><TypeDesc Type="String" Label="Glyph Index"/></TypeDesc>')
    dst = ET.fromstring('<TypeDesc Type="Cluster"><TypeDesc Type="String" Label="Cell Type"/></TypeDesc>')
    arr = lambda i: ET.fromstring('<TypeDesc Type="Array"><Dimension/><TypeDesc TypeID="{}"/></TypeDesc>'.format(i))
    table = ([src, dst, arr(0), arr(1)], {0: 2, 1: 3}, 0)
    names = []
    native_indicator_schema(table, ["TypeID(1)", "TypeID(2)"], names)
    assert names == [dict(path=["元素", [0, "Cell Type"]], source="Glyph Index", destination="Cell Type",
                          kinds=["String", "String"])]
    reverse = []
    native_indicator_schema(table, ["TypeID(2)", "TypeID(1)"], reverse)
    assert reverse[0]["source"] == "Cell Type" and reverse[0]["destination"] == "Glyph Index"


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
    sg_value *zero=sg_real(&c,-0.0);
    const char *sgl_type="NumFloat32";
    sg_value *nan_value=sg_from_bits(&c,0xffc12345U,sgl_type);
    CHECK(sg_numeric_bits(sg_elementwise(&c,zero,zero,"float_divide"),sgl_type)==0xffc00000U);
    CHECK(sg_numeric_bits(sg_elementwise(&c,nan_value,zero,"float_divide"),sgl_type)==0xffc12345U);
    sg_value *source_key=sg_string(&c,"glyph_index",11), *target_key=sg_string(&c,"cell_type",9);
    sg_value *identity=sg_pair(&c,sg_string(&c,"scalar",6),sg_string(&c,"",0));
    sg_value *layout_entries[]={sg_triplet(&c,target_key,identity,source_key)};
    sg_value *layout=sg_pair(&c,sg_string(&c,"cluster",7),sg_seq(&c,SG_ARRAY,1,layout_entries,NULL));
    const char *source_keys[]={"glyph_index"};
    sg_value *old_items[]={sg_int(&c,42)};
    sg_value *old_record=sg_seq(&c,SG_MAP,1,old_items,source_keys);
    sg_value *new_record=sg_shape(&c,old_record,layout);
    CHECK(!c.status && !strcmp(new_record->names[0],"cell_type") && sg_i(new_record->items[0])==42);
    CHECK(!strcmp(old_record->names[0],"glyph_index"));
    CHECK(sg_i(sg_narrow(&c,sg_real(&c,2.5),16,0))==2);
    CHECK(sg_i(sg_narrow(&c,sg_real(&c,3.5),16,0))==4);
    CHECK(sg_i(sg_narrow(&c,sg_real(&c,-1.0),16,0))==0);
    CHECK(sg_i(sg_narrow(&c,sg_real(&c,NAN),32,0))==INT64_C(4294967295));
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
    sg_arg lane_args[]={{NULL,sg_seq(&c,SG_ARRAY,5,fields,NULL)},{NULL,sg_int(&c,1)},{NULL,sg_int(&c,2)}};
    sg_value *lane=sg_builtin(&c,"_front.decimate_lane",3,lane_args);
    sg_value *interleave_inputs[]={sg_seq(&c,SG_ARRAY,3,fields,NULL),sg_seq(&c,SG_ARRAY,1,fields+3,NULL)};
    sg_arg interleave_args[]={{NULL,sg_seq(&c,SG_ARRAY,2,interleave_inputs,NULL)}};
    sg_value *interleaved=sg_builtin(&c,"_front.interleave_arrays",1,interleave_args);
    CHECK(!c.status && interleaved->length==2 && interleaved->items[0]==fields[0] && interleaved->items[1]==fields[3]);
    sg_value *map_items[]={sg_string(&c,"key",3),sg_int(&c,7),sg_string(&c,"key",3),sg_int(&c,12)};
    sg_value *mapping=sg_seq(&c,SG_MAP,4,map_items,NULL);
    CHECK(sg_i(sg_field(&c,mapping,"key"))==12 && !c.status);
    sg_arg scan_args[]={{NULL,sg_string(&c,"&#65#",5)},{NULL,sg_string(&c,"&#",2)},
                        {NULL,sg_string(&c,"#",1)},{NULL,sg_int(&c,13)}};
    CHECK(sg_i(sg_builtin(&c,"scan_decimal_u8",4,scan_args))==65 && !c.status);
    scan_args[0].value=sg_string(&c,"&#2147483648#",13);
    CHECK(sg_i(sg_builtin(&c,"scan_decimal_u8",4,scan_args))==13 && !c.status);
    sg_value *bool_schema=sg_pair(&c,sg_string(&c,"boolean",7),NULL);
    for (int a=0; a<=1; a++) {
        for (int b=0; b<=1; b++) {
            sg_arg bits[]={{NULL,sg_bool(&c,a)},{NULL,sg_bool(&c,b)}};
            CHECK(sg_truth(sg_aggregate_logic(&c,"nand",bits,2,bool_schema))==!(a&&b));
            CHECK(sg_truth(sg_aggregate_logic(&c,"nor",bits,2,bool_schema))==!(a||b));
            CHECK(sg_truth(sg_aggregate_logic(&c,"xnor",bits,2,bool_schema))==(a==b));
            CHECK(!c.status);
        }
    }
    CHECK(!c.status && lane->length==2 && sg_i(lane->items[0])==2 && sg_i(lane->items[1])==4);
    sg_arg cluster_args[]={{NULL,left},{NULL,projection[1].value},{NULL,sg_int(&c,0)}};
    sg_value *fixed_cluster=sg_builtin(&c,"_front.array_cluster",3,cluster_args);
    CHECK(!c.status && fixed_cluster->length==3 && sg_i(sg_field(&c,fixed_cluster,"b"))==7 &&
          sg_i(sg_field(&c,fixed_cluster,"c"))==0);
    CHECK(isnan(sg_d(sg_numeric_unary(&c,"log",sg_real(&c,-1),"NumFloat64"))));
    CHECK(sg_d(sg_numeric_unary(&c,"log",sg_real(&c,-0.0),"NumFloat64"))==-INFINITY);
    CHECK(sg_d(sg_numeric_unary(&c,"log1p",sg_real(&c,-1),"NumFloat64"))==-INFINITY);
    CHECK(sg_d(sg_numeric_unary(&c,"log1p",sg_real(&c,1e-20),"NumFloat64"))==1e-20);
    CHECK(sg_d(sg_numeric_unary(&c,"expm1",sg_real(&c,1e-20),"NumFloat64"))==1e-20);
    CHECK(sg_d(sg_numeric_unary(&c,"exp",sg_real(&c,-INFINITY),"NumFloat64"))==0);
    CHECK(sg_d(sg_numeric_unary(&c,"exp",sg_real(&c,90),"NumFloat32"))==INFINITY);
    CHECK(isinf(sg_d(sg_numeric_unary(&c,"pow10",sg_real(&c,400),"NumFloat64"))));
    CHECK(sg_d(sg_numeric_unary(&c,"pow10",sg_real(&c,-2),"NumFloat64"))==0.01);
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
    (1e30, 16, False, 65535), (float("nan"), 32, False, 0xffffffff),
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


def test_while_reads_wired_iteration_and_pads_indexed_input(monkeypatch):
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.codegen.nodes import loop
    from lv_trans._vendor.lvkit.models import Terminal, TunnelMode, TunnelTerminal
    from lv_trans.saved_graph import lv_runtime

    num = SimpleNamespace(kind="primitive", underlying_type="NumInt32")
    array = SimpleNamespace(kind="array", dimensions=1, element_type=num)
    outer = TunnelTerminal.model_construct(id="array", index=0, direction="input", lv_type=array)
    inner = TunnelTerminal.model_construct(id="element", index=0, direction="output", lv_type=num)
    counter = Terminal.model_construct(id="counter", index=0, direction="output", lv_type=num)
    tunnel = SimpleNamespace(tunnel_type="lpTun", mode=TunnelMode.INDEXING,
                             outer_terminal_uid=outer.id, inner_terminal_uid=inner.id)
    node = SimpleNamespace(id="vi::loop", loop_type="whileLoop", terminals=[outer, inner, counter],
                           stop_condition_terminal="stop", stop_condition_inverted=False)
    values = {outer.id: "data"}
    imports = set()
    ctx = SimpleNamespace(tunnels=lambda n: [tunnel], child_nodes=lambda n: [], imports=imports,
                          add_import=imports.add, make_output_var=lambda name, node_id: name,
                          bind=values.__setitem__, resolve=values.get, is_wired=lambda uid: True)
    ctx.parameter_var_names = set
    ctx.child = lambda **kwargs: ctx

    def body(nodes, child):
        i, value = values[counter.id], values[inner.id]
        values["stop"] = i + " >= 2"
        return ast.parse("observed.append(({}, {}))".format(i, value)).body

    monkeypatch.setattr(loop, "_generate_inner", body)
    fragment = loop.generate(node, ctx)
    for data, expected in [([7], [7, 0, 0]), ([], [0, 0, 0]), ([1, 2, 3, 4], [1, 2, 3])]:
        namespace = dict(data=data, observed=[], _lv=lv_runtime)
        tree = ast.fix_missing_locations(ast.Module(body=fragment.statements, type_ignores=[]))
        exec(compile(tree, "<while indexing>", "exec"), namespace)
        assert namespace["observed"] == list(enumerate(expected))


def test_string_subset_distinguishes_unwired_length_from_zero():
    from types import SimpleNamespace
    from lv_trans.saved_graph.graph_rules import _string_subset

    terms = [SimpleNamespace(id=str(i), index=i, direction="input" if i else "output") for i in range(4)]
    node = SimpleNamespace(id="vi::subset", terminals=terms)
    expressions = {"1": "0", "2": "offset", "3": "data"}
    wired = {"2", "3"}
    ctx = SimpleNamespace(resolve=expressions.get, is_wired=wired.__contains__,
                          make_output_var=lambda name, *args, **kwargs: name)

    def execute(offset):
        fragment = _string_subset(node, ctx)
        program = ast.Module(body=fragment.statements, type_ignores=[])
        values = {"data": "PWM012", "offset": offset}
        exec(compile(program, "<string subset>", "exec"), values)
        return values[fragment.bindings["0"]]

    assert execute(3) == "012"
    assert execute(-1) == "PWM012"
    assert execute(8) == ""
    wired.add("1")
    assert execute(3) == ""
    expressions["1"] = "2"
    assert execute(3) == "01"
    del expressions["1"]
    with pytest.raises(ValueError, match="Unresolved wired"):
        execute(3)


def test_scan_from_string_uses_wired_decimal_u8_result():
    from types import SimpleNamespace
    from lv_trans.saved_graph import graph_runtime
    from lv_trans.saved_graph.graph_rules import _scan_from_string

    directions = ("input", "input", "output", "input", "output", "input", "output", "input", "output")
    terms = [SimpleNamespace(index=i, id=str(i), direction=d, lv_type=SimpleNamespace(underlying_type="NumUInt8"))
             for i, d in enumerate(directions)]
    node = SimpleNamespace(id="vi::scan", terminals=list(reversed(terms)))
    expressions = {"0": repr("&#%d#"), "1": "text", "7": "13"}
    connected = set(expressions) | {"8"}
    ctx = SimpleNamespace(resolve=expressions.get, is_wired=connected.__contains__,
                          make_output_var=lambda name, *args, **kwargs: name)
    fragment = _scan_from_string(node, ctx)
    program = compile(ast.Module(body=fragment.statements, type_ignores=[]), "<scan>", "exec")
    for text, expected in [("&#65#", 65), ("&#256#", 255), ("&#2147483648#", 13),
                           ("&#" + "0" * 5000 + "65#", 65), ("word", 13)]:
        scope = dict(text=text, _front=graph_runtime)
        exec(program, scope)
        assert scope[fragment.bindings["8"]] == expected
    connected.add("6")
    with pytest.raises(ValueError, match="terminal layout"):
        _scan_from_string(node, ctx)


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
        return SimpleNamespace(id=str(index), index=index, direction=direction, lv_type=typ,
                               is_error_cluster=False, type_descriptor=lambda: encoding)

    terminals = [terminal(6, "input", "array", "Array"), terminal(8, "input", "primitive", "NumFloat64"),
                 terminal(9, "output", "primitive", "NumFloat64"), terminal(10, "input", "primitive", "NumInt32"),
                 terminal(11, "output", "primitive", "NumInt32")]
    node = SimpleNamespace(id="Fixture.vi::7", terminals=terminals, vi_path="test.vi", parent=None, frame=None)
    args = {"6": "values", "8": "0.0", "10": "0"}
    ctx = SimpleNamespace(graph=None, is_wired=lambda uid: True, resolve=args.get, make_output_var=lambda *a: "result")
    saved_calls = SavedLibraryCalls(diagram)
    fragment = saved_calls.generate(node, ctx)
    namespace = {"_analysis": analysis_runtime, "values": [-2.0, 5.0]}
    exec(compile(ast.Module(body=fragment.statements, type_ignores=[]), "<analysis>", "exec"), namespace)
    assert [eval(fragment.bindings[i], namespace) for i in ("9", "11")] == [1.5, 0]
    args["10"] = "initial_status"
    with pytest.raises(ValueError, match="Unsupported initialized buffer"):
        saved_calls.generate(node, ctx)
    diagram.write_text(xml.format(library_path((b"resource", b"custom.dll")), flags), encoding="utf-8")
    with pytest.raises(ValueError, match="custom.dll:Mean_head") as exc:
        SavedLibraryCalls(diagram).generate(node, ctx)
    intent = exc.value.execution_intent
    assert intent["library"] == "resource/custom.dll" and intent["symbol"] == "Mean_head"
    assert intent["parameter_flags"] == ["00", "01", "00", "00"]
    assert all(p["peers"] is None for p in intent["ports"])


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


def test_saved_bundle_narrows_a_double_written_to_a_single_field():
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.models import ClusterField, LVType, LVTypeKind
    from lv_trans.saved_graph import graph_runtime, numeric_semantics
    from lv_trans.saved_graph.aggregate_evidence import SavedAggregateLayouts
    from lv_trans.saved_graph.graph_rules import nmux

    single = LVType(kind=LVTypeKind.PRIMITIVE, underlying_type="NumFloat32")
    typ = LVType(kind=LVTypeKind.CLUSTER, fields=[ClusterField("angle", single)])
    base = SimpleNamespace(id="base", direction="input", nmux_role="agg", lv_type=typ)
    output = SimpleNamespace(id="out", direction="output", nmux_role="agg", lv_type=typ)
    lane = SimpleNamespace(id="angle", direction="input", nmux_role="list", nmux_field_index=0)
    ctx = SimpleNamespace(resolve=lambda name: name, is_wired=lambda name: True,
                          make_output_var=lambda name, *args, **kw: name, vi_name="encoder",
                          graph=SimpleNamespace(get_type_fields=lambda *args, **kw: typ.fields))
    node = SimpleNamespace(id="bundle", node_type="nMux", terminals=[base, output, lane])
    frag = nmux(node, ctx, SavedAggregateLayouts(None))
    ns = {"base": graph_runtime.make_cluster([0.0], ["angle"]), "angle": 16777217.0,
          "_front": graph_runtime, "_num": numeric_semantics}
    exec(compile(ast.Module(body=frag.statements, type_ignores=[]), "<bundle>", "exec"), ns)
    assert ns[frag.bindings["out"]][0] == 16777216.0
    assert "from . import numeric_semantics as _num" in frag.imports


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
    assert numeric_unary("pow10", [[-2, 0], [2, 400]], "NumFloat64") == [[0.01, 1.0], [100.0, math.inf]]
    assert numeric_unary("pow10", [-400, 39], "NumFloat32") == [0.0, math.inf]
    assert math.isnan(numeric_unary("pow10", math.nan, "NumFloat64"))


@pytest.mark.parametrize("primitive,operation", [(1209, "log"), (1211, "exp"), (1221, "log1p"), (1222, "expm1")])
def test_saved_real_transcendental_uses_wire_type_and_operation(primitive, operation):
    import math
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.codegen import nodes
    from lv_trans.saved_graph import graph_runtime
    from lv_trans.saved_graph.graph_rules import graph_rules

    real = SimpleNamespace(underlying_type="NumFloat64")
    typ = SimpleNamespace(kind="array", dimensions=2, element_type=real, typedef_name=None, typedef_path=None)
    terms = [SimpleNamespace(index=0, id="out", direction="output", lv_type=typ),
             SimpleNamespace(index=1, id="in", direction="input", lv_type=typ)]
    node = SimpleNamespace(node_type="prim", prim_id=primitive, id="vi::41", terminals=terms)
    ctx = SimpleNamespace(resolve=lambda t: "data", make_output_var=lambda name, *a, **k: name)
    with graph_rules(None):
        fragment = nodes._generate_primitive(node, ctx)
    data = [[0.25, 1.0], [2.0, 3.0]]
    ns = {"_front": graph_runtime, "data": data}
    exec(compile(ast.Module(body=fragment.statements, type_ignores=[]), "<saved>", "exec"), ns)
    assert ns[fragment.bindings["out"]] == [[getattr(math, operation)(x) for x in row] for row in data]
    terms[0].direction = "input"
    with graph_rules(None), pytest.raises(ValueError, match="requires matching saved real terminals"):
        nodes._generate_primitive(node, ctx)


def test_exponentials_preserve_nested_cluster_fields_and_complex_precision():
    import cmath
    from lv_trans.saved_graph.graph_runtime import Cluster, numeric_exp, numeric_unary

    schema = ("array", 1, ("cluster", [("z", "NumComplex128"), ("x", "NumFloat32")]))
    values = numeric_exp([{"z": 1j, "x": 0}, {"z": -1j, "x": 1}], schema)
    assert all(isinstance(v, Cluster) for v in values)
    assert [v.z for v in values] == [cmath.exp(1j), cmath.exp(-1j)]
    assert values[1].x == numeric_unary("exp", 1, "NumFloat32")
    assert numeric_unary("negate", [[2.0], [-1.0]], "NumFloat64") == [[-2.0], [1.0]]


def test_colliding_result_labels_remain_distinct_by_terminal():
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.codegen.ast_utils import result_field_names

    def terminal(uid, label):
        return SimpleNamespace(id=uid, name=label, is_error_cluster=False)

    assert result_field_names([terminal("1", "y"), terminal("2", "y'")], [terminal("3", "Y")]) == {
        "1": "y", "2": "y_2", "3": "y_3"}


def test_saved_dot_product_uses_upstream_conjugation_and_native_status():
    import math
    from lv_trans.saved_graph.analysis_runtime import complex_dot_product
    from lv_trans.saved_graph.graph_runtime import complex_real_divide

    assert complex_dot_product([1 + 2j], [3 - 4j]) == (11 + 2j, 0)
    for x, y, code in (([], [], -20003), ([], [1j], -20002), ([1j, 2j], [1j], -20002)):
        value, status = complex_dot_product(x, y)
        assert status == code and math.isnan(value.real) and math.isnan(value.imag)
    assert complex_real_divide(3 + 4j, 2) == 1.5 + 2j
    zero = complex_real_divide(0j, 0)
    assert math.isnan(zero.real) and math.isnan(zero.imag)


def test_diagram_inventory_requires_each_directed_branch(tmp_path):
    import hashlib
    from types import SimpleNamespace
    from lv_trans.saved_graph.diagram_logic import describe_diagram

    source = tmp_path / "sample.vi"
    source.write_bytes(b"fixture")
    diagram = tmp_path / "saved.xml"
    diagram.write_text('<heap><root class="diag" uid="1"><signalList><e class="signal" uid="7">'
                       '<termList><t uid="a"/><t uid="b"/><t uid="c"/></termList>'
                       '</e></signalList></root></heap>', encoding="utf-8")
    key = str(source)
    context = SimpleNamespace(inputs=[], outputs=[], off_pane_inputs=[], off_pane_outputs=[], description="")

    def end(t):
        return SimpleNamespace(node_id=key, terminal_id=key + "::" + t)

    wires = [SimpleNamespace(source=end("a"), dest=end("b")), SimpleNamespace(source=end("c"), dest=end("a"))]
    graph = SimpleNamespace(iter_nodes=lambda _: [], get_wires=lambda *args, **kwargs: wires)
    front = SimpleNamespace(graph=graph, load=lambda _: key, contexts={key: context}, xml={key: [diagram]},
                            sources={key: hashlib.sha256(source.read_bytes()).hexdigest()})
    assert describe_diagram(front, source)["coverage"]["signal_gaps"] == ["7"]
    wires[1] = SimpleNamespace(source=end("a"), dest=end("c"))
    assert describe_diagram(front, source)["coverage"]["signal_gaps"] == []


def test_saved_call_chain_order_and_unwind():
    from lv_trans.saved_graph.graph_runtime import call_chain, run_named_saved_vi, use_saved_call_context

    def parent():
        assert run_named_saved_vi("Library.lvlib:Child.vi", call_chain) == [
            "Library.lvlib:Child.vi", "Parent.vi"]
        with pytest.raises(ValueError):
            run_named_saved_vi("Broken.vi", int, "invalid")
        return call_chain()

    assert run_named_saved_vi("Parent.vi", parent) == ["Parent.vi"]
    assert call_chain() == []
    with use_saved_call_context(lambda name, path: name + ":12", callers=["Host.vi"]):
        assert run_named_saved_vi("Child.vi", call_chain) == ["Child.vi:12", "Host.vi"]
    assert run_named_saved_vi("Child.vi", call_chain) == ["Child.vi"]


def test_saved_first_literal_replacement_returns_offset_and_error():
    from lv_trans.saved_graph.graph_runtime import replace_first_literal

    assert replace_first_literal("a.b.c", ".", "", None)[:3] == ("ab.c", 1, 1)
    assert replace_first_literal("abc", ".", "", None)[:3] == ("abc", 0, -1)
    assert replace_first_literal("abc", "", "-", None)[:3] == ("-abc", 1, 1)
    error = (True, 41, "origin")
    assert replace_first_literal("a.b", ".", "", error) == ("a.b", 0, -1, error)


def test_saved_log_exp_boundaries():
    import math
    from lv_trans.saved_graph.graph_runtime import numeric_unary

    def apply(op, x, encoding="NumFloat64"):
        return numeric_unary(op, x, encoding)

    assert apply("log", -0.0) == apply("log1p", -1.0) == -math.inf
    assert math.isnan(apply("log", -1)) and math.isnan(apply("log1p", -2))
    assert apply("exp", [-math.inf, 0.0, 1000]) == [0.0, 1.0, math.inf]
    assert apply("exp", 90, "NumFloat32") == math.inf
    assert apply("expm1", [-math.inf, 1e-20]) == [-1.0, 1e-20]
    assert apply("log1p", 1e-20) == 1e-20
    for op in ("log1p", "expm1"):
        assert math.copysign(1, apply(op, -0.0)) == -1
    for op in ("log", "exp", "log1p", "expm1"):
        assert math.isnan(apply(op, math.nan))


def test_saved_property_failure_preserves_order_target_and_physical_dataflow():
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.codegen.errors import CodeGenError
    from lv_trans._vendor.lvkit.codegen.nodes.property_node import generate
    from lv_trans._vendor.lvkit.graph.models import PrimitiveNode, WireEnd
    from lv_trans._vendor.lvkit.models import PropertyDef, PropertySegment, Terminal

    prop = PropertyDef(segments=[PropertySegment(name="Value", code=4)])
    terms = [Terminal(index=0, direction="input", id="ref"), Terminal(index=2, direction="input", id="set"),
             Terminal(index=3, direction="output", id="get")]
    node = PrimitiveNode(id="vi::1", vi_path="example.vi", parent="case", frame="0",
                         object_name="Control", bound_control_uid="19", terminals=terms,
                         properties=[prop, prop], property_value_terminal_ids=["get", "set"])
    edge = WireEnd(node_id="other", terminal_id="other::2", index=1)
    graph = SimpleNamespace(incoming_edges=lambda t: [edge] if t=="set" else [], outgoing_edges=lambda t: [])
    with pytest.raises(CodeGenError, match="Implicit property reference") as exc:
        generate(node, SimpleNamespace(graph=graph))
    intent = exc.value.execution_intent
    assert intent["bound_control_uid"] == "19" and intent["frame"] == "0"
    assert [(r["action"], r["property"], r["terminal"]) for r in intent["rows"]] == [
        ("read", "Value", "get"), ("write", "Value", "set")]
    assert intent["ports"][1]["peers"] == [{"node":"other", "terminal":"other::2", "slot":1}]
    node.property_value_terminal_ids = ["get", "get"]
    with pytest.raises(CodeGenError, match="duplicated") as exc:
        generate(node, SimpleNamespace(graph=graph))
    assert [r["action"] for r in exc.value.execution_intent["rows"]] == ["unresolved", "unresolved"]


def test_saved_decimate_orders_lanes_by_dco_and_counts_unwired_outputs(tmp_path):
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.codegen import nodes
    from lv_trans.saved_graph import graph_runtime
    from lv_trans.saved_graph.graph_rules import graph_rules

    diagram = tmp_path / "bd.xml"
    diagram.write_text('<node class="decimate" uid="820"><termList>'
                       '<t uid="1"><dco uid="10"/></t><t uid="2"><dco uid="20"/></t>'
                       '<t uid="3"><dco uid="30"/></t></termList><dcoAgg uid="10"/>'
                       '<dcoList><d uid="30"/><d uid="20"/></dcoList></node>', encoding="utf-8")
    typ = SimpleNamespace(kind="array", underlying_type="Array", dimensions=1, element_type="NumUInt8")
    terms = [SimpleNamespace(index=i, id="vi::" + str(i + 1), direction="output" if i else "input", lv_type=typ)
             for i in range(3)]
    terms[1].lv_type = SimpleNamespace(kind="array", underlying_type="SubArray", dimensions=1, element_type="NumUInt8")
    node = SimpleNamespace(id="vi::820", node_type="decimate", prim_id=None, terminals=terms)
    ctx = SimpleNamespace(is_wired=lambda uid: uid != "vi::3", resolve=lambda uid: "data",
                          make_output_var=lambda name, *args, **kwargs: name)
    with graph_rules(None, diagram=diagram):
        fragment = nodes._generate_primitive(node, ctx)
    assert set(fragment.bindings) == {"vi::2"}
    for data, expected in [([], []), ([1], []), ([1, 2], [2]), ([1, 2, 3, 4, 5], [2, 4])]:
        namespace = dict(_front=graph_runtime, data=data)
        exec(compile(ast.Module(body=fragment.statements, type_ignores=[]), "<decimate>", "exec"), namespace)
        assert namespace[fragment.bindings["vi::2"]] == expected
    terms[1].lv_type.element_type = "NumFloat64"
    with graph_rules(None, diagram=diagram), pytest.raises(ValueError, match="Unresolved Decimate"):
        nodes._generate_primitive(node, ctx)


def test_global_data_vi_reports_shared_controls_without_claiming_executable_ir():
    from types import SimpleNamespace
    from lv_trans.saved_graph.direct_graph_frontend import DirectGraphFrontend, GraphFrontendError

    frontend = DirectGraphFrontend()
    frontend.load = lambda path: "shared"
    frontend.contexts["shared"] = SimpleNamespace(properties=SimpleNamespace(is_global_vi=True))
    frontend.graph = SimpleNamespace(get_graph_node=lambda key: SimpleNamespace(
        terminals=[SimpleNamespace(name="Temperature")]))
    with pytest.raises(GraphFrontendError) as failure:
        frontend._build_once("shared.vi")
    assert failure.value.diagnostic["code"] == "GLOBAL_STATE_MODEL_REQUIRED"
    assert "Temperature" in failure.value.diagnostic["detail"]


def test_saved_interleave_uses_saved_lane_order_and_shortest_input(tmp_path):
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.codegen import nodes
    from lv_trans.saved_graph import graph_runtime
    from lv_trans.saved_graph.graph_rules import graph_rules

    diagram = tmp_path / "bd.xml"
    diagram.write_text('<node class="interLeave" uid="9"><termList>'
                       '<t uid="1"><dco uid="10"/></t><t uid="2"><dco uid="20"/></t>'
                       '<t uid="3"><dco uid="30"/></t></termList><dcoAgg uid="10"/>'
                       '<dcoList><d uid="30"/><d uid="20"/></dcoList></node>', encoding="utf-8")
    typ = SimpleNamespace(kind="array", dimensions=1, element_type="NumComplex128")
    terms = [SimpleNamespace(id="vi::" + str(i+1), lv_type=typ, direction="input" if i else "output")
             for i in range(3)]
    node = SimpleNamespace(id="vi::9", node_type="interLeave", prim_id=0, terminals=terms)
    ctx = SimpleNamespace(resolve=lambda uid: {"vi::2": "second", "vi::3": "first"}[uid],
                          make_output_var=lambda name, *args, **kwargs: name)
    with graph_rules(None, diagram=diagram):
        fragment = nodes._generate_primitive(node, ctx)
    for a, b, expected in [([], [2j], []), ([3j, 7j], [2j], [3j, 2j]),
                           ([3j, 7j], [2j, 5j], [3j, 2j, 7j, 5j])]:
        ns = {"_front": graph_runtime, "first": a, "second": b}
        exec(compile(ast.Module(body=fragment.statements, type_ignores=[]), "<interleave>", "exec"), ns)
        assert ns[fragment.bindings["vi::1"]] == expected


@pytest.mark.parametrize("primitive,expected", [(1071, [True, True, True, False]),
                                                (1072, [True, False, False, False]),
                                                (1073, [True, False, False, True])])
def test_saved_scalar_negated_boolean_truth_tables(primitive, expected):
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.codegen import nodes
    from lv_trans.saved_graph import graph_runtime
    from lv_trans.saved_graph.graph_rules import graph_rules

    typ = SimpleNamespace(kind="primitive", underlying_type="Boolean")
    terms = [SimpleNamespace(index=i, id=name, lv_type=typ, direction="input" if i else "output")
             for i, name in enumerate(("out", "a", "b"))]
    node = SimpleNamespace(id="gate", node_type="prim", prim_id=primitive, terminals=terms)
    ctx = SimpleNamespace(resolve=lambda uid: uid, make_output_var=lambda name, *args, **kwargs: name)
    with graph_rules(None):
        fragment = nodes._generate_primitive(node, ctx)
    values = []
    for a in (False, True):
        for b in (False, True):
            ns = {"_front": graph_runtime, "a": a, "b": b}
            exec(compile(ast.Module(body=fragment.statements, type_ignores=[]), "<gate>", "exec"), ns)
            values.append(ns[fragment.bindings["out"]])
    assert values == expected


def test_saved_equal_returns_boolean_elements_for_scalar_and_subarray():
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.codegen import nodes
    from lv_trans.saved_graph import lv_runtime
    from lv_trans.saved_graph.graph_rules import graph_rules

    byte = SimpleNamespace(kind="primitive", underlying_type="NumUInt8")
    boolean = SimpleNamespace(kind="primitive", underlying_type="Boolean")
    lane = SimpleNamespace(kind="array", dimensions=1, element_type=byte, typedef_name=None, typedef_path=None)
    result = SimpleNamespace(kind="array", dimensions=1, element_type=boolean, typedef_name=None, typedef_path=None)
    terms = [SimpleNamespace(index=i, id=name, direction="input" if i else "output", lv_type=typ)
             for i, (name, typ) in enumerate([("matches", result), ("color", byte), ("lane", lane)])]
    node = SimpleNamespace(id="picture::572", node_type="prim", prim_id=1102, terminals=terms)
    ctx = SimpleNamespace(resolve=lambda uid: uid, make_output_var=lambda name, *args, **kwargs: name)
    with graph_rules(None):
        fragment = nodes._generate_primitive(node, ctx)
    for values, expected in [([], []), ([255], [True]), ([0, 255, 2], [False, True, False])]:
        namespace = {"_lv": lv_runtime, "color": 255, "lane": values}
        exec(compile(ast.Module(body=fragment.statements, type_ignores=[]), "<equal>", "exec"), namespace)
        assert namespace[fragment.bindings["matches"]] == expected


def test_saved_array_cluster_truncates_and_pads_to_declared_fields():
    from lv_trans.saved_graph.graph_runtime import array_cluster, field

    names = ["first", "second"]
    for data, expected in [([], [0, 0]), ([7], [7, 0]), ([3, 2, 1], [3, 2])]:
        result = array_cluster(data, names, 0)
        assert [field(result, i, name) for i, name in enumerate(names)] == expected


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


def test_native_storage_reference_uses_the_array_element_and_output_wire_types():
    from scripts.verify_vi_answer_batch import source_with_storage_types

    def array_type(kind, encoding):
        return {"kind": "Array", "rank": 1, "element_type": {"kind": kind, "numeric_format": {"encoding": encoding}}}

    pins = [{"direction": "input", "name": "real", "uid": "v::1", "type": array_type("DBL", "NumFloat64")},
            {"direction": "input", "name": "ints", "uid": "v::2", "type": array_type("I32", "NumInt32")},
            {"direction": "output", "name": "out", "uid": "v::3", "type": {"kind": "SGL"}}]
    source = ("def _lv_body_store(real, ints):\n    alias = real\n"
              "    first = _lv.index_array(alias, 1, 0)\n    second = _lv.index_array(ints, 3, 0)\n"
              "    value = first + second\n    return value\n")
    edge = {"sink": "3", "endpoints_match": True, "schema": ["scalar", "NumFloat32"]}
    changed = source_with_storage_types(source, pins, [edge])
    assert changed == source.replace("alias, 1, 0", "alias, 1, 0.0").replace(
        "return value", "return _front.coerce_shape(value, ('scalar', 'NumFloat32'))")
    ambiguous = source.replace("alias = real", "alias = real\n    alias = ints")
    assert "alias, 1, 0.0" not in source_with_storage_types(ambiguous, pins, [edge])
    assert "coerce_shape" not in source_with_storage_types(source, pins, [dict(edge, endpoints_match=False)])
    assert "alias, 1, 7" in source_with_storage_types(source.replace("alias, 1, 0", "alias, 1, 7"), pins, [edge])


def test_constant_cluster_path_correction_requires_the_entire_original_value():
    import ast
    from scripts.verify_vi_answer_batch import body, source_with_native_paths, verified_constant_return

    pin = {"type": {"kind": "Cluster", "fields": [
        {"name": "Root", "type": {"kind": "Path"}},
        {"name": "Weight", "type": {"kind": "DBL"}}]}}
    native = {"value": ["C:/folder/file", 1.0]}
    program = "def _lv_body_root():\n    return _front.make_cluster(['C/folder/file', 1.0], ['root', 'weight'])\n"
    fixed = source_with_native_paths(program, pin, native)
    assert not verified_constant_return(body(ast.parse(program)).body, pin, native)
    assert verified_constant_return(body(ast.parse(fixed)).body, pin, native)
    for changed in (program.replace("1.0", "1"), program.replace("'root', 'weight'", "'weight', 'root'"),
                    program.replace("C/folder", "D/folder")):
        assert source_with_native_paths(changed, pin, native) == changed


def test_saved_path_constant_preserves_windows_root_and_relative_parents():
    import ast
    import sys
    from pathlib import PureWindowsPath

    if sys.version_info < (3, 10):
        pytest.skip("lvkit worker requires Python 3.10")
    pytest.importorskip("networkx")
    pytest.importorskip("PIL")
    from lv_trans._vendor.lvkit.parser.vi import _walk_path

    # Records produced by FFlattenPath on the NI runtime, followed by a sibling field.
    records = (
        ("00000006000000010143", "C:/"),
        ("0000001600000003014306666f6c6465720866696c652e747874", "C:/folder/file.txt"),
        ("000000140001000206666f6c6465720866696c652e747874", "folder/file.txt"),
        ("0000000d00010003000006666f6c646572", "../../folder"),
        ("0000002600030003115c5c6c6f63616c686f73745c736861726506666f6c6465720866696c652e747874",
         "//localhost/share/folder/file.txt"),
    )
    for record, expected in records:
        raw = b"PTH0" + bytes.fromhex(record)
        expr, consumed = _walk_path(memoryview(raw + b"abcd"))
        node = ast.parse(expr, mode="eval").body
        assert consumed == len(raw) and node.func.id == "Path"
        assert PureWindowsPath(ast.literal_eval(node.args[0])) == PureWindowsPath(expected)
    assert _walk_path(b"PTH0" + bytes.fromhex("0000000400020000")) == (None, 12)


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


def test_saved_scalar_case_keeps_literal_on_default_frame_and_bound_input():
    from xml.etree import ElementTree
    from lv_trans.saved_graph.direct_graph_frontend import scalar_case_labels

    source = """<heap><root><nodeList><node class="select" uid="3">
      <caseSelDCO uid="41"/><controls><dco class="caseSel" uid="41">
      <termList><t uid="44"/><t uid="4"/></termList></dco></controls>
      <diagramList><d uid="11"/><d uid="31"/></diagramList>
      <SelectRangeArray32><r class="SelectorRange"><start>0</start><end>0</end><diagramIdx>0</diagramIdx></r>
      <r class="SelectorRange"><start>7</start><end>7</end><diagramIdx>1</diagramIdx></r></SelectRangeArray32>
      </node></nodeList><signalList><w><termList><t uid="14"/><t uid="4"/></termList></w></signalList></root></heap>"""
    pane = [dict(uid="orig.vi::14", arg_name="selector", direction="input", type={"underlying_type": "NumUInt16"})]
    verify = lambda raw, pins=pane: scalar_case_labels(ElementTree.fromstring(raw), pins)
    assert verify(source) == dict(selector="selector", structure="3", default_diagram="11", labels=[[0, "11"], [7, "31"]])
    assert verify(source.replace('uid="14"', 'uid="24"')) is None
    assert verify(source.replace("<end>7", "<end>9")) is None
    assert verify(source.replace("<diagramList>", "<SelectDefaultCase>FF</SelectDefaultCase><diagramList>")) is None
    assert verify(source, [dict(pane[0], type={"underlying_type": "String"})]) is None


def test_answer_audit_decodes_native_hex_and_rejects_missing_output_wire():
    from xml.etree import ElementTree
    from scripts.verify_vi_answer_batch import answer_string_outputs, native_string_outputs, reconstructed_body

    xml = """<heap><root class="diag" uid="3"><nodeList><node uid="7" class="sRN"><termList>
      <t uid="11"><dco class="bDConstDCO"><ddo class="stdString"/><ConstValue>0000000120</ConstValue></dco></t>
      </termList></node></nodeList><signalList><w><termList><t uid="11"/><t uid="17"/></termList></w>
      </signalList></root></heap>"""
    pins = [dict(name="text", uid="fixture.vi::17", slot=2, direction="output", type={"kind": "String"})]
    answer = dict(ports=[["输出", 2, "text", "String"]], steps=[[0, "write", "text", "' '"]])
    actual = native_string_outputs(ElementTree.fromstring(xml), pins)
    assert actual == answer_string_outputs(answer)
    assert actual != native_string_outputs(ElementTree.fromstring(xml.replace("0120", "0121")), pins)
    assert native_string_outputs(ElementTree.fromstring(xml.replace('uid="17"', 'uid="18"')), pins) is None
    assert reconstructed_body([[0, "write", "b", "x"], [0, "write", "a", "y"]], ["a", "b"]) is None

def test_diagram_audit_keeps_disabled_descendants_and_no_delivery_distinct():
    import xml.etree.ElementTree as ET
    from scripts.verify_vi_answer_batch import diagram_report, grade_diagram_rows, native_diagram_rows

    root = ET.fromstring("""<heap><root class="diag" uid="d"><nodeList>
    <n class="commentNode" uid="owner"><activeDiag>1</activeDiag><diagramList>
    <d class="diag" uid="off"><nodeList><n class="forLoop" uid="loop"><diagramList>
    <d class="diag" uid="nested"/></diagramList></n></nodeList></d><d class="diag" uid="on"/>
    </diagramList></n></nodeList></root></heap>""")
    nodes = {n.get("uid"): n for n in root.iter() if n.get("uid")}
    rows = native_diagram_rows(root, nodes)
    assert [r["uid"] for r in rows if r["disabled"]] == ["off", "nested"]
    assert [(r["parent"], r["owner"], r["ordinal"]) for r in rows][-2:] == [("off", "loop", 0), ("d", "owner", 1)]
    facts = [dict(scope="on", kind="接线", status="待证"), dict(scope="off", kind="常量", status="已核对")]
    grade_diagram_rows(rows, facts, "failed")
    assert all(r["正文状态"] == "当轮未正常交付" for r in rows)
    grade_diagram_rows(rows, facts, "completed")
    assert [r["正文状态"] for r in rows] == ["本图无独立计分项", "帧内所列项目已核对", "本图无独立计分项", "帧内有待证项"]
    report = diagram_report([dict(index=1, vi="sample.vi", 子图逐帧核验=rows)])
    assert report.count("001/逐项核验.json") == len(rows) and "接线 1" in report


def test_native_node_census_preserves_unindexed_nodes_and_constant_bytes():
    import hashlib
    import xml.etree.ElementTree as ET
    from scripts.verify_vi_answer_batch import extra_diagram_facts

    diagram = ET.fromstring("""<root class="diag" uid="d"><nodeList>
      <n class="concat" uid="c"><termList><t uid="out"/><t uid="in"/></termList></n>
      <n class="prim" uid="p"><primResID>1113</primResID></n><n class="prim" uid="known"/>
      <n class="commentNode" uid="note"/><n class="sRN" uid="reg"><termList>
      <t uid="k"><dco class="bDConstDCO" uid="v"><ddo class="stdString"/><ConstValue>0000000120</ConstValue></dco></t>
      <t uid="number"><dco class="bDConstDCO"/></t></termList></n></nodeList></root>""")
    nodes = {n.get("uid"): n for n in diagram.iter() if n.get("class")}
    saved = dict(structures=[], primitive_ids=[["known"]], decoded_numeric_constants=[["w", "number"]])
    traced = list(extra_diagram_facts(diagram, nodes, saved))
    assert [kind for kind, _ in traced] == ["补充运算节点", "补充运算节点", "补充常量"]
    assert traced[0][1]["terminals"] == ["out", "in"]
    assert traced[1][1]["primitive"] == "1113"
    assert traced[2][1]["sha256"] == hashlib.sha256(bytes.fromhex("0000000120")).hexdigest()


def test_string_graph_proof_rejects_a_disconnected_concatenation():
    import xml.etree.ElementTree as ET
    from scripts.verify_vi_answer_batch import native_string_outputs

    root = ET.fromstring("""<heap><root class="diag" uid="d"><nodeList>
      <n class="concat" uid="cat"><termList><t uid="value"/><t uid="left"/><t uid="right"/></termList></n>
      </nodeList><signalList><w><termList><t uid="input"/><t uid="left"/><t uid="right"/></termList></w>
      <w><termList><t uid="value"/><t uid="out"/></termList></w></signalList></root></heap>""")
    pins = [dict(direction="input", uid="v::input", name="s", slot=0, type=dict(kind="String")),
            dict(direction="output", uid="v::out", name="r", slot=1, type=dict(kind="String"))]
    trace = {}
    assert native_string_outputs(root, pins, trace=trace) == {("r", 1): (("input", "s"), ("input", "s"))}
    assert trace["图形运算节点"] == ["cat"]
    root.findall(".//signalList/w")[1].find("termList/t").set("uid", "input")
    assert native_string_outputs(root, pins, trace={}) is None


def test_literal_match_output_requires_native_role_pattern_and_zero_offset():
    import xml.etree.ElementTree as ET
    import pytest
    from scripts.verify_vi_answer_batch import answer_string_outputs, native_string_outputs

    root = ET.fromstring("""<heap><root class="diag" uid="d"><nodeList><n class="sRN" uid="r"><termList>
    <t uid="p"><dco class="bDConstDCO"><ddo class="stdString"/><ConstValue>0000000128</ConstValue></dco></t>
    </termList></n><n class="prim" uid="m"><primResID>1535</primResID><termList/></n></nodeList>
    <signalList/></root></heap>""")
    terms = root.find(".//n[@uid='m']/termList")
    types = {}
    for i in range(7):
        uid = "t" + str(i)
        dco = ET.SubElement(ET.SubElement(terms, "term", uid=uid), "dco")
        ET.SubElement(dco, "parmIndex").text = str(i)
        ET.SubElement(dco, "objFlags").text = str(int(i >= 3))
        types[uid] = {"numeric_format": {"encoding": "NumInt32"}} if i in (2, 6) else {"kind": "String"}
    for source, sink in (("in", "t0"), ("p", "t1"), ("t5", "out")):
        ends = ET.SubElement(ET.SubElement(root.find(".//signalList"), "wire", uid=sink), "termList")
        for uid in (source, sink):
            ET.SubElement(ends, "term", uid=uid)
    pins = [dict(uid="v::in", direction="input", name="s", type=dict(kind="String"), slot=1),
            dict(uid="v::out", direction="output", name="tail", type=dict(kind="String"), slot=2)]
    def answer(rhs):
        return answer_string_outputs(dict(ports=[["输入", 1, "s"], ["输出", 2, "tail"]], steps=[[0, "write", "tail", rhs]]))

    expected = native_string_outputs(root, pins, types)
    assert expected and expected == answer("_match_pattern(s, '(', 0)[2]")
    assert expected != answer("_match_pattern(s, '(', 0)[0]")
    assert expected != answer("_match_pattern(s, ')', 0)[2]")
    with pytest.raises(ValueError):
        answer("_match_pattern(s, '(', 1)[2]")
    root.find(".//ConstValue").text = "000000012E"
    assert native_string_outputs(root, pins, types) is None


def test_visible_record_array_preserves_field_order_and_empty_side():
    import pytest
    import xml.etree.ElementTree as ET
    from scripts.verify_vi_answer_batch import answer_array_outputs, native_bundle_fields

    scalar = {"kind": "String"}
    data = {"kind": "Array", "rank": 1, "element_type": scalar}
    target = {"kind": "Cluster", "fields": [{"name": "Label", "type": scalar}, {"name": "Values", "type": data}]}
    mux = ET.fromstring("""<n><dcoAgg uid="a"/><dcoList><d uid="v"/><d uid="s"/></dcoList><termList>
    <t uid="out"><dco uid="a"><objFlags>1</objFlags></dco></t><t uid="base"><dco uid="a"/></t>
    <t uid="vs"><dco uid="v"><i>1</i></dco></t><t uid="ls"><dco uid="s"/></t></termList></n>""")
    types = {"out": target, "original": target, "vs": data, "input": data, "ls": scalar, "label": scalar}
    sources = {"base": "original", "vs": "input", "ls": "label"}
    assert native_bundle_fields(mux, types, sources) == [(1, "values"), (0, "label")]
    mux.find("termList/t/dco/i").text = "0"
    assert native_bundle_fields(mux, types, sources) is None
    ports = [["输入", 1, "data", "Array[1D]<String>"], ["输入", 2, "label", "String"], ["输出", 3, "out", "array"]]
    update = "_front.replace_fields(_front.make_cluster(['', []], ['label', 'values']), [([(1, 'values')], data), ([(0, 'label')], label)])"
    def observed(src):
        return answer_array_outputs(dict(ports=ports, steps=[[0, "set", "v", src],
                                      [0, "write", "out", "[] if len(data) == 0 else [v]"]]))
    from scripts.verify_vi_answer_batch import empty_record_defaults
    native = dict(fields=[dict(type=scalar), dict(type=dict(kind="Array", rank=1))])
    assert empty_record_defaults(native, "000000000000000000") == ["", []]
    assert empty_record_defaults(native, "000000010000000000") is None
    assert observed(update) != observed(update.replace("['', []]", "['wrong', []]"))
    expr = observed(update)[("out", 3)]
    assert expr[0] == "if" and expr[2] == ("seq",)
    assert expr[3][1][1] == (("label", ("input", "label")), ("values", ("seq", ("input", "data"))))
    with pytest.raises(ValueError):
        observed(update.replace("(1, 'values')", "(0, 'values')"))
    with pytest.raises(ValueError):
        observed(update.replace(", ([(0, 'label')], label)", ""))


def test_boolean_array_case_follows_both_native_tunnels_and_operand_order():
    import xml.etree.ElementTree as ET
    from scripts.verify_vi_answer_batch import native_boolean_array_case

    root = ET.fromstring("""<heap><root class="diag" uid="d"><nodeList><n class="select" uid="case">
    <termList/><diagramList/><SelectRangeArray32/></n></nodeList><signalList/></root></heap>""")
    outer = root.find("root")
    case = outer.find("nodeList/n")
    i32 = dict(kind="I32", numeric_format=dict(encoding="NumInt32"))
    boolean = dict(kind="Boolean")
    array = dict(kind="Array", rank=1, element_type=i32)
    types = {"flag": boolean, "out": array, "x": i32, "y": i32}
    pins = [dict(direction="output" if key == "out" else "input", name=key, type=typ, slot=i, uid=key)
            for i, (key, typ) in enumerate(types.items())]

    def wire(diagram, src, dst):
        terms = ET.SubElement(ET.SubElement(diagram.find("signalList"), "w", uid="wire" + dst), "termList")
        for uid in (src, dst):
            ET.SubElement(terms, "t", uid=uid)

    for key, typ in list(types.items()):
        term = ET.SubElement(case.find("termList"), "t", uid="outer" + key)
        dco = ET.SubElement(term, "dco", uid="owner" + key, **{"class": "caseSel" if key == "flag" else "selTun"})
        ET.SubElement(dco, "objFlags").text = str(int(key == "out"))
        members = ET.SubElement(dco, "termList")
        for prefix in ("0", "1", "outer"):
            types[prefix + key] = typ
            ET.SubElement(members, "t", uid=prefix + key)
        if key == "out":
            wire(outer, "outerout", key)
        else:
            wire(outer, key, "outer" + key)
    for bit in ("0", "1"):
        label = ET.SubElement(case.find("SelectRangeArray32"), "case")
        for name in ("start", "end", "diagramIdx"):
            ET.SubElement(label, name).text = bit
        d = ET.SubElement(case.find("diagramList"), "d", uid=bit, **{"class": "diag"})
        ET.SubElement(d, "signalList")
        build = ET.SubElement(ET.SubElement(d, "nodeList"), "n", uid="build" + bit, **{"class": "aBuild"})
        terms, ordered = ET.SubElement(build, "termList"), ET.SubElement(build, "dcoList")
        for key in ("result", "left", "right"):
            types[bit + key] = array if key == "result" else i32
            t = ET.SubElement(terms, "t", uid=bit + key)
            entry = ET.SubElement(t, "dco", uid="port" + bit + key)
            if key == "result":
                ET.SubElement(entry, "objFlags").text = "1"
            else:
                ET.SubElement(ordered, "dco", uid=entry.get("uid"))
        wire(d, bit + ("x" if bit == "0" else "y"), bit + "left")
        wire(d, bit + ("y" if bit == "0" else "x"), bit + "right")
        wire(d, bit + "result", bit + "out")
    proof = native_boolean_array_case(root, pins, types)
    assert proof["paths"]["0"]["out"] == ("seq", ("input", "x"), ("input", "y"))
    assert proof["paths"]["1"]["out"] == ("seq", ("input", "y"), ("input", "x"))
    assert len(proof["wires"]) == 10
    case.find("diagramList/d/nodeList/n/dcoList/dco").set("uid", "wrong")
    assert native_boolean_array_case(root, pins, types) is None


def test_indexed_writer_checks_empty_prefix_bound_mode_and_position():
    from copy import deepcopy
    from scripts.verify_vi_answer_batch import answer_indexed_array_writer

    ports = [["输入", 0, "prefix", "Array[1D]<NumInt32>"], ["输入", 1, "a", "Array[1D]<NumInt32>"],
             ["输入", 2, "flag", "Boolean"], ["输出", 3, "out", "Array[1D]<NumInt32>"]]
    rows = [[0, "set", "v", "[]"], [0, "for", "(i, x)", "enumerate(a)"],
            [1, "if", "", "flag"], [2, "set", "chunk", "[i, x]"], [1, "else", "", ""],
            [2, "set", "chunk", "[x, i]"], [1, "extend", "v", "chunk"],
            [0, "write", "out", "_front.concatenate([prefix, v])"]]
    def resolve(steps):
        return answer_indexed_array_writer(dict(ports=ports, steps=steps), "flag", "a")
    proof = resolve(rows)
    assert proof["1"]["out"] == ("seq", ("input", "prefix"), ("flat_map", "a", ("seq", ("position", "a"), ("element", "a"))))
    for idx, field, value in [(1, 3, "enumerate(prefix)"), (1, 3, "enumerate(a, 1)"), (6, 1, "append"),
                              (3, 3, "[x, i]"), (0, 3, "[0]"), (7, 3, "v")]:
        changed = deepcopy(rows)
        changed[idx][field] = value
        assert resolve(changed) != proof


def test_native_float_trace_keeps_divide_order_and_sink_narrowing():
    import xml.etree.ElementTree as ET
    from scripts.verify_vi_answer_batch import native_float_outputs

    root = ET.fromstring("""<heap><root class="diag" uid="d"><nodeList><n class="prim" uid="n">
    <primResID>1053</primResID><termList><t uid="val"><dco><objFlags>1</objFlags></dco></t>
    <t uid="den"><dco><parmIndex>1</parmIndex></dco></t><t uid="num"><dco><parmIndex>2</parmIndex></dco></t>
    </termList></n></nodeList><signalList/></root></heap>""")
    for src, dst in (("a", "num"), ("b", "den"), ("val", "out")):
        terms = ET.SubElement(ET.SubElement(root.find(".//signalList"), "wire", uid=dst), "termList")
        for uid in (src, dst):
            ET.SubElement(terms, "term", uid=uid)
    double = {"numeric_format": {"encoding": "NumFloat64"}}
    single = {"numeric_format": {"encoding": "NumFloat32"}}
    types = {uid: double for uid in ("a", "b", "num", "den", "val", "out")}
    types["num"] = single
    pins = [dict(uid="v::" + name, name=name, type=double, direction="input", slot=i) for i, name in enumerate(("a", "b"))]
    pins.append(dict(uid="v::out", name="out", type=double, direction="output", slot=2))
    trace = {}
    result = native_float_outputs(root, pins, types, trace)
    assert result["out", 2] == ("div", ("sgl", ("input", "a")), ("input", "b"))
    assert trace["操作"]["n"]["sources"] == ["a", "b"]
    assert set(trace["完整接线"]) == {"num", "den", "out"}
    assert native_float_outputs(root, pins, dict(types, num=double)) != result


def test_visible_markdown_round_trip_preserves_signed_fields_and_write_order():
    from lv_trans.agent.semantic_answer import StatementContract
    from scripts.verify_vi_answer_batch import visible_statements

    data = dict(ports=[["输入", 1, "a", "NumInt32", 0], ["输出", None, "b", "NumInt32"]],
                steps=[[0, "if", "", "a > 0"], [1, "set", "a", "a - 1"],
                       [0, "else", "", ""], [1, "pass", "", ""], [0, "write", "b", "a"]])
    text = StatementContract(data["ports"], data["steps"], []).render(data)
    assert visible_statements(text) == data
    assert visible_statements(text.replace("输入槽 1", "输入槽 2")) != data
    assert visible_statements(text.replace("    - 本侧", "- 本侧")) != data
    assert visible_statements(text.replace("写入输出 `b` ← `a`", "写入输出 `a` ← `b`")) != data
    assert visible_statements(text + "\n附加无依据的结论") is None


def test_packed_interface_slots_follow_wires_and_cannot_certify_a_missing_reply():
    from xml.etree import ElementTree
    from lv_trans.agent.report_pages import external_pin_rows
    from lv_trans.saved_graph.direct_graph_frontend import external_call_pins
    from scripts.verify_vi_answer_batch import grade_item, packed_interfaces

    text = """<heap><root class="diag" uid="3"><nodeList><n uid="5"/></nodeList>
    <signalList><w uid="8"><termList><t uid="2"/><t uid="10"/></termList></w>
    <w uid="9"><termList><t uid="20"/><t uid="21"/></termList></w></signalList>
    <n class="iUse" uid="5"><label><textRec><text>"opaque.vi"</text></textRec></label><termList>
    <t uid="10"><dco><paramIdx>11</paramIdx><typeDesc>TypeID(18)</typeDesc></dco></t>
    <t uid="20"><dco><objFlags>513</objFlags><paramIdx>3</paramIdx><typeDesc>TypeID(18)</typeDesc></dco></t>
    </termList></n></root></heap>"""
    xml = ElementTree.fromstring(text)
    call = dict(call_uid="caller::5", saved_path="bin.lvlibp/opaque.vi",
                contract=dict(function="use_member", inputs=[11], outputs=[3]))
    graph = dict(external_calls=[call], terminal_types={"caller::" + t: dict(type_id="k", resolved=True)
                 for t in ("2", "10", "20", "21")}, type_pool={"k": {"kind": "String"}})
    call["pins"] = external_call_pins(xml, call)
    lines = external_pin_rows(graph)
    record = dict(answer="\n".join(lines), status="completed", turns=[dict(text="omitted", finish="stop")])
    pins = packed_interfaces(xml, graph, record)[0]["pins"]
    assert [(p["slot"], p["ends"]) for p in pins] == [(11, ["2", "10"]), (3, ["20", "21"])]
    assert all(p["最终正文明示"] and p["端点同型"] and not p["模型原答明示"] for p in pins)
    record["answer"] = record["answer"].replace("输出槽 3，", "输出槽 1，")
    assert not packed_interfaces(xml, graph, record)[0]["pins"][1]["最终正文明示"]
    item = dict(run="completed", status="完整函数语句一致", native_status="原图字符串全域一致",
                statements=[], facts=[], material_status="闭包与执行表示一致", 冻结原图接口类型核对={"差异": 0})
    grade_item(item, ["caller"])
    assert item["逐项通过"]
    item["打包库接口核验"] = [dict(pins=pins)]
    grade_item(item, ["caller"])
    assert not item["逐项通过"]
    record.update(answer="\n".join(lines), turns=[dict(text="\n".join(lines), finish="stop")])
    item["打包库接口核验"] = packed_interfaces(xml, graph, record)
    assert all(p["模型原答完整类型"] for p in item["打包库接口核验"][0]["pins"])
    grade_item(item, ["caller"])
    assert item["逐项通过"]
    item["facts"] = [dict(kind="接线", status="待证")]
    grade_item(item, ["caller"])
    assert not item["逐项通过"]


def test_native_case_cells_follow_tunnels_and_keep_signed_constant_bytes():
    from xml.etree import ElementTree
    from scripts.verify_vi_answer_batch import trace_case_table

    xml = """<heap><root class="diag" uid="r"><signalList>
    <w uid="sw"><termList><t uid="in"/><t uid="sel"/></termList></w>
    <w uid="ow"><termList><t uid="out_tun"/><t uid="out"/></termList></w></signalList>
    <case class="select"><diagramList><r uid="d0"/><r uid="d1"/></diagramList>
    <dco class="caseSel" uid="cs"><termList><t uid="sel"/></termList></dco>
    <dco class="selTun"><termList><t uid="t0"/><t uid="t1"/><t uid="out_tun"/></termList></dco>
    <SelectRangeArray32><v><start>5</start><end>5</end><diagramIdx>1</diagramIdx></v></SelectRangeArray32>
    <d class="diag" uid="d0"><t uid="c0"><dco><ConstValue>FFFF</ConstValue></dco></t>
    <signalList><w uid="w0"><termList><t uid="c0"/><t uid="t0"/></termList></w></signalList></d>
    <d class="diag" uid="d1"><t uid="c1"><dco><ConstValue>0001</ConstValue></dco></t>
    <signalList><w uid="w1"><termList><t uid="c1"/><t uid="t1"/></termList></w></signalList></d>
    </case></root></heap>"""
    pins = [dict(uid="vi::in", direction="input", type={"kind": "I32"}, slot=11),
            dict(uid="vi::out", direction="output", type={"kind": "I32"}, slot=3)]
    header = dict(type_pool={"i16": {"numeric_format": {"encoding": "NumInt16"}}},
                  terminal_types={t: dict(type_id="i16", resolved=True) for t in ("c0", "c1")})
    rows, wires, constants, _, _ = trace_case_table(ElementTree.fromstring(xml), pins, header)
    assert rows["5"][0][0] == dict(slot=3, value=1, wires=["sw", "ow", "w1"], constant_terminal="c1")
    assert rows["default"][0][0]["value"] == -1
    assert wires == {"sw", "ow", "w0", "w1"} and constants == {"c0", "c1"}
    changed = xml.replace('<t uid="t0"/><t uid="t1"/>', '<t uid="t1"/><t uid="t0"/>')
    assert trace_case_table(ElementTree.fromstring(changed), pins, header) is None


def test_internal_call_slot_requires_the_original_node_and_named_result():
    import ast
    from scripts.verify_vi_answer_batch import grade_visible_call_slots

    def marked(source):
        common = dict(entry="child", node="14", child="Child.vi", raw_label="Child.vi",
                      saved_direction_matches=True, connector_type_matches=True)
        facts = [dict(kind="子VI接线槽位", native=dict(common, side=side, public_name=name), status="待证")
                 for side, name in (("input", "config"), ("output", "ameter"), ("output", "vmeter"))]
        grade_visible_call_slots(ast.parse(source).body, facts)
        return [f["status"] != "待证" for f in facts]
    call = "out = _front.call_saved_vi(call_child, 'root:14', config=value)\n"
    assert marked(call + "x = out.ameter") == [True, True, False]
    assert marked(call.replace("root:14", "root:15") + "x = out.ameter") == [False, False, False]
    assert marked(call.replace("config=value", "mode=value") + "x = out.vmeter") == [False, False, True]


def test_fixed_precision_reference_binds_duplicate_names_by_connector_slot():
    from copy import deepcopy
    from scripts.verify_vi_answer_batch import restore_fixed_formats

    pins = [dict(name="angle", public_name="angle", direction="input", slot=11, uid="vi::1",
                 type={"numeric_format": {"encoding": "NumFloat32", "width": 32}}),
            dict(name="angle", public_name="angle", direction="output", slot=2, uid="vi::2",
                 type={"numeric_format": {"encoding": "FixedPoint"}})]
    audited = deepcopy(pins)
    audited[1]["type"]["numeric_format"].update(width=32, integer_bits=1, signed=True)
    proof = {("angle", 2): [["angle", "width", 32, None], ["angle", "integer_bits", 1, None],
                            ["angle", "signed", True, None]]}
    assert restore_fixed_formats(deepcopy(pins), audited, proof) == audited
    with pytest.raises(ValueError):
        restore_fixed_formats(deepcopy(pins), audited, {("angle", 11): proof[("angle", 2)]})

def test_disable_frame_uid_reference_preserves_saved_selection(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import xml.etree.ElementTree as ET
    from lv_trans._vendor.lvkit import extractor
    from lv_trans.saved_graph.direct_graph_frontend import DirectGraphFrontend
    from scripts.verify_vi_answer_batch import compare_frame_inventory, original_frame_inventory

    raw = """<root><node class="commentNode" uid="8"><activeDiag>01</activeDiag>
    <diagramList><item class="diag" uid="9"><nodeList><item class="iUse" uid="12"/></nodeList></item>
    <item class="diag" uid="10"><nodeList><item class="iUse" uid="13"/></nodeList></item></diagramList></node>
    <zPlaneList><ref uid="8"/></zPlaneList></root>"""
    vi = tmp_path / "example.vi"
    vi.write_bytes(b"source")
    heap = tmp_path / "graph.xml"
    heap.write_text(raw, encoding="utf8")
    frame = SimpleNamespace(active_frame=1)
    context = SimpleNamespace(name="example", inputs=[], outputs=[])
    graph = SimpleNamespace(load_vi=lambda path, mode: str(path), get_vi_context=lambda key: context,
                            get_graph_node=lambda uid: frame if uid.endswith("::8") else None)
    frontend = DirectGraphFrontend()
    frontend.graph = graph
    monkeypatch.setattr(extractor, "extract_vi_xml", lambda path: (heap, heap, heap))
    frontend.load(vi)
    assert frame.active_frame == 1
    original = original_frame_inventory(ET.fromstring(raw))
    assert original["frames"] == [dict(node="8", index=1, diagram="10", diagrams=["9", "10"])]
    assert compare_frame_inventory({"calls": [{"call_uid": "caller::12"}]}, original) == {
        "遗漏启用调用": ["13"], "多计禁用调用": ["12"], "启用帧记录一致": False}


def test_vins_instance_requires_named_directory_and_matching_embedded_resource(tmp_path, monkeypatch):
    import io
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit import extractor
    from lv_trans._vendor.lvkit.cache_paths import request_cache

    name = "2893bbcb-32c7-46b1-9f9b-8f2ee7c3c90c.vi"
    encoded = name.encode("ascii")
    pstr = bytes([len(encoded)]) + encoded
    table = (1).to_bytes(4, "big") + pstr.ljust(256, bytes([0]))
    header = b"RSRC\r\n" + bytes([0, 3]) + b"LVINLBVW" + (32).to_bytes(4, "big")
    contents = {0: table, 1: header + len(pstr).to_bytes(4, "big") + bytes(8) + pstr}
    block = SimpleNamespace(sections=contents, getData=lambda index: io.BytesIO(contents[index]))
    monkeypatch.setattr(extractor, "_open_llb_vi", lambda path: {"VINS": block})
    with request_cache(tmp_path):
        extracted = extractor.extract_vi_instance(tmp_path / "caller.vi", name)
        assert extracted.read_bytes() == contents[1]
        def held_open(*args):
            raise PermissionError("read handle")
        monkeypatch.setattr(extractor, "_atomic_write_bytes", held_open)
        assert extractor.extract_vi_instance(tmp_path / "caller.vi", name) == extracted
        contents[1] = contents[1][:-1] + b"x"
        with pytest.raises(ValueError, match="RSRC name"):
            extractor.extract_vi_instance(tmp_path / "caller.vi", name)
        with pytest.raises(ValueError, match="Unsupported"):
            extractor.extract_vi_instance(tmp_path / "caller.vi", "../" + name)


def test_saved_string_set_membership_and_initial_value_follow_selected_tunnel():
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.codegen.nodes.disable import generate
    from lv_trans._vendor.lvkit.models import CaseFrame
    from lv_trans.saved_graph.graph_runtime import insert_string_set

    frame = CaseFrame(selector_value="Enabled")
    shape = SimpleNamespace(underlying_type="Set", element_type=SimpleNamespace(underlying_type="String"))
    outer = SimpleNamespace(id="outer", direction="output", lv_type=shape)
    inner = SimpleNamespace(id="inner", frame="Enabled")
    node = SimpleNamespace(active_frame=0, terminals=[outer, inner])
    tunnel = SimpleNamespace(outer_terminal_uid="outer", inner_terminal_uid="inner")
    ctx = SimpleNamespace(frame_children=lambda n: [(frame, [])], tunnels=lambda n: [tunnel],
                          generate_body=lambda ops: [], resolve=lambda uid: None, get_source=lambda uid: None)
    assert generate(node, ctx).bindings == {"outer": "frozenset()"}
    outer.lv_type = SimpleNamespace(kind="primitive", underlying_type="NumInt32")
    assert generate(node, ctx).bindings == {"outer": "0"}
    outer.lv_type = shape
    ctx.get_source = lambda uid: "wired"
    assert generate(node, ctx).bindings == {}
    flag, first = insert_string_set(frozenset(), "")
    assert not flag and first == {""}
    assert insert_string_set(first, "") == (True, first)
    assert insert_string_set(first, "X") == (False, frozenset(("", "X")))
    assert first == {""}

def test_parallel_vi_retest_selects_latest_finalized_receipt(tmp_path):
    import os
    from scripts.verify_vi_answer_batch import model_receipt

    old, new = tmp_path / "old", tmp_path / "new"
    for directory, value, stamp in ((old, 1, 2_000_000_000), (new, 2, 1_000_000_000)):
        directory.mkdir()
        receipt = directory / "001.json"
        receipt.write_text(str(value), encoding="utf8")
        os.utime(receipt, ns=(stamp, stamp))
    assert model_receipt([old, new], 1) == (old, 1)
    os.utime(new / "001.json", ns=(2_000_000_000, 2_000_000_000))
    assert model_receipt([old, new], 1) == (new, 2)
    from scripts.verify_vi_answer_batch import check_frozen_receipt, frozen_phases
    import pytest
    spec = dict(source_hashes=["a" * 64], implementation={"frontend.py": "b" * 64}, model="current", question="ordinary",
                normal=[1], restricted=[], normal_phase="responses-fixed", restricted_phase="responses-limited")
    phase = frozen_phases(spec, [{"sha256": "a" * 64}])[1]
    receipt = dict(index=1, source="a" * 64, implementation=spec["implementation"], question="ordinary", model="current",
                   workspace="work-fixed")
    check_frozen_receipt(receipt, 1, spec, phase)
    with pytest.raises(ValueError, match="frozen candidate"):
        check_frozen_receipt(dict(receipt, implementation={"frontend.py": "c" * 64}), 1, spec, phase)
    with pytest.raises(ValueError, match="frozen candidate"):
        check_frozen_receipt(dict(receipt, workspace="work-older"), 1, spec, phase)



def test_direct_output_projection_rejects_swapped_same_type_fields():
    import ast
    import xml.etree.ElementTree as ET
    from scripts.verify_vi_answer_batch import direct_output_wires

    xml = ET.fromstring("""<root><n class="nMux"><dcoAgg uid="10"/><termList>
    <t uid="1"><dco uid="10"/></t><t uid="2"><dco><objFlags>1</objFlags><i>1</i></dco></t>
    </termList></n><s class="signal" uid="a"><termList><t uid="3"/><t uid="1"/></termList></s>
    <s class="signal" uid="b"><termList><t uid="2"/><t uid="4"/></termList></s></root>""")
    scalar = {"kind": "I32"}
    cluster = {"fields": [{"name": "Build index", "type": scalar}, {"name": "Build size", "type": scalar}]}
    pins = [dict(uid="caller::3", name="io", type=cluster, direction="input"),
            dict(uid="caller::4", name="result", type=scalar, direction="output")]
    def check(index, name):
        code = "def f(io):\n  field = _front.field(io, {}, {!r})\n  return field".format(index, name)
        return direct_output_wires(xml, pins, ast.parse(code).body[0].body)
    assert check(1, "build_size")[0]["wires"] == ["a", "b"]
    assert check(0, "build_index") == []
    assert check(1, "build_index") == []


def test_mixed_numeric_wire_checks_owner_direction_shape_and_signedness():
    import xml.etree.ElementTree as ET
    from scripts.verify_vi_answer_batch import original_numeric_wire_types

    graph = ET.fromstring("""<r><d class="diag" uid="d"><signalList><w uid="w"><termList>
    <t uid="s"/><t uid="t"/></termList></w></signalList></d><t uid="s"><dco uid="ref"/></t>
    <def uid="ref"><typeDesc>TypeID(1)</typeDesc></def>
    <t uid="t"><dco><typeDesc>TypeID(2)</typeDesc></dco></t></r>""")
    types = ET.fromstring("""<r><t Type="TypeDef"><TypeDesc TypeID="2"/></t>
    <t Type="NumInt32"/><t Type="Array"><Dimension/><TypeDesc TypeID="3"/></t><t Type="NumUInt16"/></r>""")
    edge = ["w", "s", "Array[1] NumUInt16", "t", "NumInt32"]
    def check(owner, record):
        return original_numeric_wire_types(graph, (list(types), {1: 0, 2: 1}, 1), [(owner, record)])[0]

    assert check("d", edge)["types_match"] and check("d", edge)["endpoints_match"]
    assert not check("other", edge)["endpoints_match"]
    assert not check("d", ["w", "t", "NumInt32", "s", "Array[1] NumUInt16"])["endpoints_match"]
    assert not check("d", ["w", "s", "Array[1] NumInt16", "t", "NumInt32"])["types_match"]
    from scripts.verify_vi_answer_batch import native_indicator_schema
    cluster_types = ET.fromstring("""<r><t Type="Cluster"><TypeDesc TypeID="2"/></t>
    <t Type="Cluster"><TypeDesc TypeID="3"/></t><t Type="Array" Label="Offsets"><Dimension/>
    <TypeDesc TypeID="4"/></t><t Type="Array" Label="Offsets"><Dimension/><TypeDesc TypeID="5"/></t>
    <t Type="NumFloat64"/><t Type="NumInt32"/></r>""")
    table = list(cluster_types), {1: 0, 2: 1}, 1
    schema, leaves = native_indicator_schema(table, ["TypeID(1)", "TypeID(2)"])
    assert schema == ["fields", [[0, "offsets", ["array", ["scalar", "NumInt32"]]]]]
    assert leaves == [dict(path=[[0, "Offsets"], "元素"], source="NumFloat64", destination="NumInt32")]
    table[0][3].set("Label", "Different")
    assert native_indicator_schema(table, ["TypeID(1)", "TypeID(2)"]) == (None, [])


def test_indicator_write_narrows_only_the_connected_destination():
    import ast
    from types import SimpleNamespace
    from lv_trans.saved_graph.direct_graph_frontend import _coerce_indicator_writes
    from lv_trans.saved_graph import graph_runtime

    def array(encoding):
        scalar = SimpleNamespace(kind="primitive", underlying_type=encoding)
        return SimpleNamespace(kind="array", dimensions=1, underlying_type="Array", element_type=scalar)

    pins = [SimpleNamespace(id=name, name=name, is_error_cluster=False, lv_type=array(dtype))
            for name, dtype in (("single", "NumFloat32"), ("double", "NumFloat64"))]
    ctx = SimpleNamespace(name="Example", outputs=pins, off_pane_outputs=[])
    graph = SimpleNamespace(incoming_edges=lambda uid: [SimpleNamespace(terminal_id="wire")],
                            get_terminal=lambda uid: SimpleNamespace(lv_type=array("NumFloat64")))
    module = ast.parse("def f(a):\n    return ExampleResult(single=a, double=a)")
    assert _coerce_indicator_writes(module.body[0], graph, ctx)
    env = {"_front": graph_runtime, "ExampleResult": dict}
    exec(compile(ast.fix_missing_locations(module), "<indicator-test>", "exec"), env)
    halfway = 1.0 + 2.0 ** -24
    assert env["f"]([halfway]) == {"single": [1.0], "double": [halfway]}

def test_original_call_connector_checks_unwired_typed_slots_and_poly_signature():
    import xml.etree.ElementTree as ET
    from scripts.verify_vi_answer_batch import original_call_connectors

    pool = ET.fromstring("""<types><t Type="Void"/><t Type="NumInt32"/><t Type="PolyVI"/>
        <t Type="Function" Pattern="0x78"><TypeDesc TypeID="0"/><TypeDesc TypeID="1"/>
        <TypeDesc TypeID="1" Flags="0x100"/></t>
        <t Type="Cluster"><TypeDesc TypeID="2"/><TypeDesc TypeID="3"/></t></types>""")
    root = ET.fromstring("""<root><d class="diag" uid="d"><nodeList><ref uid="c"/></nodeList></d>
        <n class="polyIUse" uid="c"><connectorTM>TypeID(5)</connectorTM><termList>
        <t uid="t0"><dco><typeDesc>TypeID(1)</typeDesc></dco></t>
        <t uid="t1"><dco><paramIdx>1</paramIdx><typeDesc>TypeID(2)</typeDesc></dco></t>
        <t uid="t2"><dco><paramIdx>2</paramIdx><objFlags>1</objFlags><typeDesc>TypeID(2)</typeDesc></dco></t>
        </termList></n></root>""")
    table = list(pool), {i + 1: i for i in range(len(pool))}, 1
    call, = original_call_connectors(root, table)
    assert call["function_flat"] == 3 and call["parameters"] == 3
    assert [p["state"] for p in call["positions"]] == ["Void 空槽", "未接线输入", "未接线输出"]
    assert all(p["same_type"] and p["function_direction_matches"] for p in call["positions"])
    root.find(".//t[@uid='t1']/dco/typeDesc").text = "TypeID(1)"
    root.find(".//t[@uid='t2']/dco/objFlags").text = "0"
    call, = original_call_connectors(root, table)
    assert not call["positions"][1]["same_type"] and not call["positions"][2]["function_direction_matches"]


def test_saved_array_default_preserves_missing_empty_and_field_order():
    import ast
    from types import SimpleNamespace
    from lv_trans.saved_graph.graph_rules import cluster_constant
    from lv_trans.saved_graph import graph_runtime
    from scripts.verify_vi_answer_batch import verified_saved_default

    primitive = SimpleNamespace(kind="primitive", measure_flavor=None, underlying_type="String")
    double = SimpleNamespace(kind="primitive", measure_flavor=None, underlying_type="NumFloat64")
    integer = SimpleNamespace(kind="primitive", measure_flavor=None, underlying_type="NumInt32")
    assert cluster_constant(double, 0) == "0.0" and cluster_constant(integer, 0) == "0"
    fields = [SimpleNamespace(name=name, type=primitive) for name in ("first", "last")]
    cluster = SimpleNamespace(kind="cluster", measure_flavor=None, fields=fields)
    array = SimpleNamespace(kind="array", element_type=cluster, measure_flavor=None, dimensions=2)
    expr = cluster_constant(array, [[["A", "B"]], []])
    records = eval(expr, {"__builtins__": {}, "_front": graph_runtime})
    assert records[0][0].first == "A" and records[0][0].last == "B" and records[1] == []
    array.dimensions = 1
    expr = cluster_constant(array, [["A", "B"]])
    native = dict(status="有原始默认填充值", value=[["A", "B"]])
    pin = dict(name="data", type=dict(kind="Array", rank=1, element_type=dict(kind="Cluster",
               fields=[dict(name=k, type=dict(kind="String")) for k in ("first", "last")])))

    def check(rhs):
        return verified_saved_default(ast.parse("data = " + rhs).body[0], pin, native)

    assert check(expr + " if data is None else data")
    assert not check("data or " + expr)
    assert not check("[] if data is None else data")
    assert not check(expr.replace("'first', 'last'", "'last', 'first'") + " if data is None else data")
    assert not check(expr.replace("'A', 'B'", "'B', 'A'") + " if data is None else data")

def test_unwired_ports_need_same_call_and_proven_default_in_callee():
    import ast
    from scripts.verify_vi_answer_batch import grade_visible_call_slots

    def check(source, defaults=True):
        common = dict(node="7", source="sha", entry="child", slot=3, same_type=True,
                      function_direction_matches=True, wire_direction_matches=True)
        facts = [dict(kind="未接线输入", status="待证", native=dict(common, name="data", public_name="data")),
                 dict(kind="未接线输出", status="待证", native=dict(common, name="other", public_name="other"))]
        members = [dict(source="sha", 已核对的输入缺省=[dict(slot=3, name="data")])] if defaults else []
        grade_visible_call_slots(ast.parse(source).body, facts, members)
        return facts

    call = "value = _front.call_saved_vi(call_child, 'owner:7')"
    first, second = check(call, False)
    assert first["正文省略实参"] and first["status"] == "待证" and second["status"] != "待证"
    assert check(call)[0]["status"] != "待证"
    assert check(call + "\nconsume(value)")[1]["status"] == "待证"
    assert check(call + "\nconsume(value.other)")[1]["status"] == "待证"
    assert check(call.replace("'owner:7'", "'owner:7', **arguments"))[0]["status"] == "待证"


def test_input_default_source_repair_requires_original_array_and_omission_guard():
    import ast
    from scripts.verify_vi_answer_batch import mark_input_defaults, source_with_array_defaults

    pin = dict(name="channels", direction="input", slot=2, type=dict(kind="Array", rank=1, element_type=dict(kind="String")))
    native = dict(slot=2, name="channels", default_type="Array", value=["P0", "P1"], status="有原始默认填充值")
    source = "def _lv_body_example(channels):\n    channels = channels or []\n    return channels\n"
    repaired = source_with_array_defaults(source, [pin], {"2": native})
    assert "['P0', 'P1'] if channels is None else channels" in repaired
    assert source_with_array_defaults(source, [pin], {"2": dict(native, value=[])}) == source

    def grade(text):
        facts = [dict(kind="输入缺省", native=native, status="待证")]
        mark_input_defaults(facts, [pin], [["输入", 2, "channels", "Array[1D]<String>", None]], ast.parse(text).body[0].body)
        return facts[0]["status"]

    assert grade(repaired) != "待证" and grade(source) == "待证"
    assert grade(repaired.replace("['P0', 'P1']", "['P1', 'P0']")) == "待证"

def test_counted_array_answer_preserves_count_out_of_range_value_and_append_order():
    from copy import deepcopy
    from scripts.verify_vi_answer_batch import answer_counted_string_copy

    native = dict(array="first", count="count", suffix="second", output="output")
    rows = [[0, "set", "first", "first or []"], [0, "set", "second", "second or []"], [0, "set", "prefix", "[]"],
            [0, "for", "i", "range(count)"], [1, "set", "a", "first"], [1, "set", "at", "i"],
            [1, "set", "item", "_lv.index_array(a, at, '')"], [1, "append", "prefix", "item"],
            [0, "set", "joined", "_front.concatenate([prefix, second])"], [0, "write", "output", "joined"]]
    assert answer_counted_string_copy(dict(steps=rows), native)
    for i, value in ((3, "range(len(first))"), (6, "_lv.index_array(a, at, 'X')"), (8, "_front.concatenate([second, prefix])")):
        altered = deepcopy(rows)
        altered[i][3] = value
        assert not answer_counted_string_copy(dict(steps=altered), native)


def test_implicit_data_space_defaults_require_matching_field_types():
    import xml.etree.ElementTree as ET
    from scripts.verify_vi_answer_batch import implicit_default_value

    flat = list(ET.fromstring("""<r><t Type="Cluster"><TypeDesc TypeID="1"/><TypeDesc TypeID="2"/></t>
        <t Type="Boolean" Label="flag"/><t Type="Array" Label="names"><Dimension FixedSize="0xFFFFFF"/></t></r>"""))
    detail = dict(kind="Cluster", fields=[dict(name="flag", type=dict(kind="Boolean")),
                                          dict(name="names", type=dict(kind="Array", rank=1))])
    assert implicit_default_value(flat[0], flat, detail) == [False, []]
    flat[2].find("Dimension").set("FixedSize", "2")
    import pytest
    with pytest.raises(ValueError):
        implicit_default_value(flat[0], flat, detail)
    detail["fields"][0]["name"] = "other"
    with pytest.raises(ValueError):
        implicit_default_value(flat[0], flat, detail)

def test_visible_limit_formula_retains_rounding_after_addition():
    import struct
    from scripts.verify_vi_answer_batch import explicit_sgl_products

    good = explicit_sgl_products("limit_out = sgl(3276.75 × sgl(sgl(limit) + 10.0))")
    old = explicit_sgl_products("sgl(3276.75 × (sgl(x/1.0) + 10.0))")
    assert len(good) == len(old) == 1
    assert good[0][1] != old[0][1]
    assert explicit_sgl_products("sgl(3276.75 × sgl(sgl(limit ÷ scale) + 10.0))")[0][1] == good[0][1]
    mixed = "sgl(3276.75 × sgl(sgl(限值÷scale)+10.0))\nsgl(3276.75×(sgl(限值)+10))"
    assert [value for _, value in explicit_sgl_products(mixed)] == [good[0][1], old[0][1]]
    assert explicit_sgl_products(mixed, localized=False) == []
    named = "limit_max_out = sgl(3276.75 × sgl(sgl(limit_max/1.0)+10))"
    assert explicit_sgl_products(named)[0][1] == good[0][1]
    assert explicit_sgl_products(named.replace("limit_max/1.0", "limit_min/1.0"))[0][1] != good[0][1]

    def single(value):
        return struct.unpack(">f", struct.pack(">f", value))[0]

    limit = struct.unpack(">f", bytes.fromhex("3f07c879"))[0]
    assert round(single(3276.75 * single(limit + 10.0))) == 34506
    assert round(single(3276.75 * (limit + 10.0))) == 34505


def test_empty_array_value_does_not_hide_an_element_field_rename():
    from copy import deepcopy
    from scripts.verify_vi_answer_batch import empty_array_field_names

    src = dict(kind="Array", rank=1, element_type=dict(kind="Cluster", fields=[
        dict(name="Glyph Index", type=dict(kind="String"))]))
    dst = deepcopy(src)
    dst["element_type"]["fields"][0]["name"] = "Cell Type"
    assert empty_array_field_names(src, dst) == [dict(path=["元素", 0], source="Glyph Index", target="Cell Type")]
    dst["element_type"]["fields"][0]["type"]["kind"] = "Boolean"
    assert empty_array_field_names(src, dst) is None


def test_visible_connector_requirement_needs_the_same_slot_direction_and_original_rule():
    import json
    from lv_trans.agent.semantic_answer import statement_contract
    from scripts.verify_vi_answer_batch import mark_wiring_rules, visible_statements

    source = """# 入口：identity
# 接口声明 输入 连接板槽 7 "x"（接线 推荐） = String，入口缺省 "DI"
# 接口声明 输出 连接板槽 2 "y"（接线 可选） = String
# 接口声明 输出 仅面板 "display" = String
# 直接调用的 VI：[]
def _lv_body_identity(x):
    return (x, x)
"""
    check = statement_contract(source)
    reply = dict(ports=[["输入", 7, "x", "String", "DI", {"接线": "推荐"}],
                        ["输出", 2, "y", "String", {"接线": "可选"}], ["输出", None, "display", "String"]],
                 steps=[[0, "write", "y", "x"], [0, "write", "display", "x"]])
    validated = check.checked_rows(json.dumps(reply))
    assert validated == reply and visible_statements(check.render(validated)) == reply
    fact = dict(kind="端子接线要求", native=dict(direction="input", slot=7, name="x", rule="推荐"), status="待证")
    mark_wiring_rules([fact], validated["ports"])
    assert fact["status"] != "待证"
    for old, new in [("推荐", "可选"), ("DI", ""), ("7,", "8,")]:
        assert check.checked_rows(json.dumps(reply, ensure_ascii=False).replace(old, new)) is None
    reply["ports"][0].pop()
    assert check.checked_rows(json.dumps(reply)) is None
    fact["status"] = "待证"
    mark_wiring_rules([fact], reply["ports"])
    assert fact["status"] == "待证"


def test_ao_rounding_conflict_blocks_a_fully_matched_statement_record():
    from scripts.verify_vi_answer_batch import NATIVE_OUTPUT_PROOFS, grade_item

    item = dict(run="completed", status="完整函数语句一致", native_status=next(iter(NATIVE_OUTPUT_PROOFS)),
                material_status="闭包与执行表示一致", statements=[], 冻结原图接口类型核对={"差异": 0},
                facts=[dict(kind="AO限值逐级舍入", scope="1874", status="待证")],
                AO限值逐级舍入={"正文明确包含正确逐级舍入": True})
    grade_item(item, ["root"])
    assert item["逐项通过"]
    item["AO限值逐级舍入"]["正文明确包含正确逐级舍入"] = False
    grade_item(item, ["root"])
    assert not item["逐项通过"] and item["待证项目数"] == {"AO限值逐级舍入": 1}


def test_selector_halfword_roles_require_the_actual_model_and_the_visible_answer():
    from scripts.verify_vi_answer_batch import selector_halfword_receipt

    good = "高半字为 selector，低半字为 index"
    swapped = "高半字为 index，低半字为 selector"
    for raw, visible, expected in ((good, good, True), (good, swapped, False), (swapped, good, False),
                                   (good, good + "\n" + swapped, False), ("0xffff0001", good, False)):
        assert selector_halfword_receipt({"turns": [{"text": raw}], "answer": visible})["高位Selector低位Index"] is expected
    split = "Selector[6:][i] 经转换取低 16 位作高半字；\nIndex[6:][i] 同样取低 16 位作低半字。"
    formula = "input_index = (Selector低16位 << 16) | Index低16位"
    placement = "selector 在高半字、index 在低半字，写入 I32。"
    join = "join_numbers(selector 低 16 位, index 低 16 位, 16)"
    for accepted in ("高半字 selector、低半字 index", split, formula, placement, join):
        assert selector_halfword_receipt({"turns": [{"text": accepted}], "answer": accepted})["高位Selector低位Index"]
    for invalid in ("错误示例：" + good, "假设" + good, good + "\n低半字为 selector",
                    split.splitlines()[0], formula.replace("Selector低16位", "Index低16位"),
                    placement + "\nselector 不在高半字。", placement + "\nindex 位于高半字。",
                    join.replace("selector", "index"), join.replace(", 16)", ", 8)")):
        assert not selector_halfword_receipt({"turns": [{"text": invalid}], "answer": invalid})["高位Selector低位Index"]


def test_fixed_boolean_output_checks_every_representable_theta_at_both_boundaries():
    from scripts.verify_vi_answer_batch import fixed_boolean_answer, fixed_boolean_domain

    native = ("and", ("ge", ("x",), ("negate", ("k", 10922))), ("lt", ("x",), ("k", 21845)))
    expr = "theta >= _num.fixed_value(-0.33331298828125, 17, 2, True, 'nearest_even', 'saturate') and theta < 0.666656494140625"
    def answer(rhs):
        return fixed_boolean_answer(["w"], "theta", [[0, "write", "w", rhs]])
    expected = fixed_boolean_domain(native)
    assert bin(expected).count("1") == 32767 and fixed_boolean_domain(answer(expr)["w"]) == expected
    assert fixed_boolean_domain(answer(expr.replace("-0.33331298828125", "-0.333343505859375"))["w"]) != expected
    assert answer(expr.replace("theta <", "theta <=")) is None
    assert answer(expr.replace("17, 2", "16, 1")) is None


@pytest.mark.parametrize("rows,expected", [
    ([[], ["A", "B"], ["C"]], [["", ""], ["A", "B"], ["C", ""]]),
    ([[], [], []], [[], [], []]),
    ([], []),
])
def test_indexed_string_array_tunnel_pads_at_loop_exit(monkeypatch, rows, expected):
    import ast
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.codegen.fragment import CodeFragment
    from lv_trans._vendor.lvkit.codegen.nodes import loop
    from lv_trans.saved_graph import graph_runtime
    from lv_trans.saved_graph.graph_rules import graph_rules

    source = "values = []\nfor row in rows:\n    values.append(row)"
    monkeypatch.setattr(loop, "generate", lambda node, ctx, *, indexed_default: CodeFragment(
        statements=ast.parse(source).body, bindings={"outer": "values"}))
    element = SimpleNamespace(kind="scalar", underlying_type="String")
    outer = SimpleNamespace(id="outer", direction="output", lv_type=SimpleNamespace(
        kind="array", dimensions=2, element_type=element))
    tunnel = SimpleNamespace(outer_terminal_uid="outer", mode="INDEXING", tunnel_type="lpTun")
    node = SimpleNamespace(terminals=[outer])
    ctx = SimpleNamespace(tunnels=lambda node: [tunnel])
    with graph_rules(None):
        for mode, rank, output in (("INDEXING", 2, expected), ("LAST_VALUE", 2, rows), ("INDEXING", 1, rows)):
            tunnel.mode = mode
            outer.lv_type.dimensions = rank
            fragment = loop.generate(node, ctx)
            namespace = dict(rows=rows, _front=graph_runtime)
            exec(compile(ast.Module(body=fragment.statements, type_ignores=[]), "<loop>", "exec"), namespace)
            assert namespace["values"] == output


def test_saved_string_array_json_preserves_escaping_and_element_types():
    from lv_trans.saved_graph.graph_runtime import flatten_string_array_json
    from lv_trans.codegen.structured_c import runtime_header
    from test_c_typed_runtime import compile_and_run

    assert flatten_string_array_json([]) == "[]"
    assert flatten_string_array_json(['a"\n', 'b\\c', '\x00', '电流']) == '["a\\"\\n","b\\\\c","\\u0000","电流"]'
    with pytest.raises(TypeError):
        flatten_string_array_json(["a", 1])
    compile_and_run(r'''#include "saved.h"
int main(void) {
    sg_ctx c; sg_init(&c);
    sg_value *items[] = {sg_string(&c,"a\"\n",3), sg_string(&c,"b\\c",3), sg_string(&c,"\0",1)};
    sg_value *arr = sg_seq(&c,SG_ARRAY,3,items,NULL);
    sg_value *result = sg_flatten_string_array_json(&c,arr);
    if (!result || !sg_is(result,"[\"a\\\"\\n\",\"b\\\\c\",\"\\u0000\"]")) return 1;
    sg_value *empty = sg_seq(&c,SG_ARRAY,0,NULL,NULL);
    if (!sg_is(sg_flatten_string_array_json(&c,empty),"[]")) return 2;
    items[0] = sg_int(&c,1);
    sg_flatten_string_array_json(&c,sg_seq(&c,SG_ARRAY,1,items,NULL));
    if (c.status != SG_TYPE) return 3;
    sg_dispose(&c); return 0;
}
''', {"saved.h": runtime_header()})


def test_string_array_case_requires_default_frame_and_both_ordered_writes():
    from copy import deepcopy
    from scripts.verify_vi_answer_batch import answer_json_array_case, literal_string_array
    frames = dict(selector="pick", structure="11", default_diagram="20", labels=[[0, "20"], [2, "21"]])
    native = dict(frames=frames, cells={"20": [" a "], "21": ["b"]}, array="names", json="text")
    reply = dict(case_frames=frames, steps=[
        [0, "set", "names", "[]"], [0, "set", "key", "pick"],
        [0, "if", "", "key == 2"], [1, "set", "names", "['b']"], [0, "else", "", ""],
        [1, "if", "", "True"], [2, "set", "names", "[' a ']"],
        [0, "set", "result", "_front.flatten_string_array_json(names)"],
        [0, "write", "names", "names"], [0, "write", "text", "result"]])
    assert answer_json_array_case(reply, native)
    for index, replacement in ((2, "key == 0"), (6, "['a']"), (7, "_lv_flatten_i32_json(names)"), (9, "names")):
        wrong = deepcopy(reply)
        wrong["steps"][index][-1] = replacement
        assert not answer_json_array_case(wrong, native)
    wrong = deepcopy(reply)
    wrong["case_frames"]["labels"].pop(0)
    assert not answer_json_array_case(wrong, native)
    raw = bytes.fromhex("000000020000000320612000000000")
    assert literal_string_array(raw) == [" a ", ""]
    assert literal_string_array(raw[:-1]) is None
    assert literal_string_array(raw + b"x") is None


def test_string_pair_search_checks_the_last_value_and_stop_condition():
    from scripts.verify_vi_answer_batch import answer_string_pair_search

    proof = {"names": ["records", "key", "text", "flag"], "field_terminal": "21", "position": 1, "field": "value"}
    steps = [[0, "set", "records", "records or []"], [0, "set", "flag", "False"], [0, "set", "text", "''"],
             [0, "for", "(i, records_item)", "enumerate(records)"],
             [1, "set", "value_21", "_front.field(records_item, 1, 'value')"],
             [1, "set", "indexed_array", "value_21"], [1, "set", "array_index_0", "0"],
             [1, "set", "text", "_lv.index_array(indexed_array, array_index_0, '')"],
             [1, "set", "array_index_1", "array_index_0 + 1"],
             [1, "set", "element_1", "_lv.index_array(indexed_array, array_index_1, '')"],
             [1, "set", "flag", "key == element_1"], [1, "if", "", "flag"], [2, "break", "", ""],
             [0, "write", "text", "text"], [0, "write", "flag", "flag"]]
    assert answer_string_pair_search({"steps": steps}, proof)
    for row, wrong in ((8, "array_index_0"), (11, "not flag"), (13, "''")):
        changed = [list(item) for item in steps]
        changed[row][3] = wrong
        assert not answer_string_pair_search({"steps": changed}, proof)


def test_empty_shift_register_preserves_native_record_field_mapping(monkeypatch):
    import ast
    from types import SimpleNamespace
    from lv_trans._vendor.lvkit.codegen.fragment import CodeFragment
    from lv_trans._vendor.lvkit.codegen.nodes import loop
    from lv_trans.saved_graph.graph_rules import graph_rules

    leaf = SimpleNamespace(kind="scalar", underlying_type="String")
    def array(label):
        record = SimpleNamespace(kind="cluster", fields=[SimpleNamespace(name=label, type=leaf)])
        return SimpleNamespace(kind="array", dimensions=1, element_type=record)
    source = SimpleNamespace(lv_type=array("Glyph Index"))
    target = SimpleNamespace(id="in", direction="input", lv_type=array("Cell Type"))
    node = SimpleNamespace(terminals=[target])
    tunnel = SimpleNamespace(tunnel_type="lSR", outer_terminal_uid="in", inner_terminal_uid="inner", mode=None)
    graph = SimpleNamespace(incoming_edges=lambda uid: [SimpleNamespace(terminal_id="const")],
                            get_terminal=lambda uid: source)
    ctx = SimpleNamespace(graph=graph, tunnels=lambda node: [tunnel], resolve={"in": "[]", "inner": "acc"}.get)
    monkeypatch.setattr(loop, "generate", lambda node, ctx, *, indexed_default: CodeFragment(statements=ast.parse("acc = []").body))
    with graph_rules(None):
        value = loop.generate(node, ctx).statements[0].value
        assert isinstance(value, ast.Call) and value.func.attr == "coerce_shape"
        assert ast.literal_eval(value.args[0]) == []
        assert ast.literal_eval(value.args[1]) == ("array", ("cluster", [("cell_type", ("scalar", ""), "glyph_index")]))
        source.lv_type = target.lv_type
        assert isinstance(loop.generate(node, ctx).statements[0].value, ast.List)


@pytest.mark.parametrize("message,expected", [("short", 0), ("long" * 140, 1), ("line\n" * 12, 1)])
def test_dialog_keeps_long_content_readable_and_preserves_choices(monkeypatch, message, expected):
    from unittest.mock import MagicMock
    tk = pytest.importorskip("tkinter")
    from tkinter import scrolledtext, ttk
    from lv_trans.saved_graph import dialog_runtime

    window = MagicMock()
    window.winfo_reqheight.return_value = 200
    frame = MagicMock()
    frame.return_value.winfo_reqwidth.return_value = 260
    buttons = MagicMock()
    content = MagicMock()
    monkeypatch.setattr(tk, "Tk", lambda: window)
    monkeypatch.setattr(ttk, "Frame", frame)
    monkeypatch.setattr(ttk, "Style", MagicMock())
    monkeypatch.setattr(ttk, "Label", MagicMock())
    monkeypatch.setattr(ttk, "Button", buttons)
    monkeypatch.setattr(scrolledtext, "ScrolledText", content)
    window.mainloop.side_effect = lambda: buttons.call_args_list[expected].kwargs["command"]()

    assert dialog_runtime._show_dialog(message, ("First", "Second")) == expected
    assert [call.kwargs["text"] for call in buttons.call_args_list] == ["First", "Second"]
    assert content.call_count == expected
    if expected:
        content.return_value.insert.assert_called_once_with("1.0", message)
        content.return_value.configure.assert_called_once_with(state="disabled")
    window.destroy.assert_called_once_with()
