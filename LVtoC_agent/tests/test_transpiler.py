# Domain split from test_transpiler.py; original test bodies and final helper bindings retained.
from __future__ import annotations

import sys

from pathlib import Path

from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dataclasses import dataclass

from lv_trans.ai.client import AiClient, AiConfig

from lv_trans.ai.codegen_adapter import llm_generate_python

from lv_trans.ai.semantic_adapter import make_ai_semantic_fn

from lv_trans.ast.models import ControlNode, VI_AST

from lv_trans.ast.models import OpKind

from lv_trans.ast.models import OpKind, OpNode, VI_AST

from lv_trans.ast.models import VI_AST

from lv_trans.batch.progress import ProgressTracker

from lv_trans.bridge.agent import TargetLanguage

from lv_trans.bridge.client import (
    PolymorphicViError,
    ViAdvisorClient,
    _polymorphic_instance_order,
    _resolve_callee_paths,
)

from lv_trans.bridge.extract_errors import classify_message

from lv_trans.bridge.extract_guard import (
    check_after_extract,
    find_missing_subvi_paths,
    is_labview_library_vi,
)

from lv_trans.bridge.extract_guard import check_after_extract

from lv_trans.bridge.session_manager import StubSessionManager, ensure_session_after_error

from lv_trans.codegen import generate_from_ir

from lv_trans.codegen.c_gen import CGenerator

from lv_trans.codegen.c_gen import CGenerator, py_expr_to_c

from lv_trans.codegen.python_gen import PythonGenerator

from lv_trans.codegen.readability import polish_body_lines

from lv_trans.codegen.viscript import (
    is_scaffold_line,
    is_untranslated_viscript,
    translate_viscript_statements,
)

from lv_trans.codegen.viscript import (
    is_scaffold_line,
    translate_viscript_statements,
)

from lv_trans.codegen.viscript import fold_diagram_constants, translate_viscript_statements

from lv_trans.codegen.viscript import translate_viscript_statements

from lv_trans.common.exceptions import ComTimeoutError, ExtractErrorCode

from lv_trans.common.timer import BatchTimer, format_duration

from lv_trans.compat.advisor_cycle import parse_advisor_graph_cycle

from lv_trans.compat.normalizer import InternalFormat

from lv_trans.desktop_tools import discover_existing_subvi_paths

from lv_trans.graph.interface_parser import ViInterface

from lv_trans.graph.interface_parser import parse_interface

from lv_trans.graph.terminal_merge import control_to_lv_type, merge_terminals

from lv_trans.ir.ast_builder import build_ir_from_enriched

from lv_trans.ir.ast_builder import subvis_from_sdk

from lv_trans.ir.builder import build_ir

from lv_trans.ir.extensions.cluster_array import enrich_cluster_array_nodes

from lv_trans.ir.nodes import IrModule, IrNodeKind, TypedIrNode

from lv_trans.ir.nodes import IrNodeKind

from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

from lv_trans.ir.structure_pass import fold_structures

from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection

from lv_trans.ir.types import LvTypeKind

from lv_trans.ir.types import LvTypeKind, TerminalDirection

from lv_trans.lowering.rules.subvi import align_call_args_to_signature

from lv_trans.lowering.symbols import substitute_unavailable

from lv_trans.parser import PseudocodeParser

from lv_trans.parser.pseudocode_parser import PseudocodeParser

from lv_trans.pipeline import SingleVIPipeline

from lv_trans.pipeline.convert_merge import merge_sdk_into_shared, seed_sdk_from_shared

from lv_trans.pipeline.convert_merge import merge_sdk_into_shared, shared_sdk_lock

from lv_trans.pipeline.convert_merge import sync_sdk_from_registry

from lv_trans.pipeline.ir_stage import build_module_from_pseudo

from lv_trans.pipeline.single_vi import SingleVIPipeline

from lv_trans.pipeline.single_vi import SingleVIResult

from lv_trans.pipeline.subvi_cache import (
    ensure_subvi_signatures,
    infer_signature_from_call,
)

from lv_trans.pipeline.subvi_cache import ensure_subvi_signatures

from lv_trans.pipeline.subvi_cache import infer_signature_from_call

from lv_trans.pipeline.topology_convert import TopologyConvertResult

from lv_trans.pipeline.validate import validate_conversion_result

from lv_trans.quality.dedupe import dedupe_identical_rhs

from lv_trans.quality.inline_singletons import inline_singletons

from lv_trans.quality.input_wires import propagate_input_wires

from lv_trans.quality.naming import rename_terminals

from lv_trans.quality.normalize import normalize_stmts

from lv_trans.quality.pipeline import run_pipeline

from lv_trans.quality.stmt import Stmt, parse_lines

from lv_trans.quality.stmt import emit_lines, parse_lines

from lv_trans.quality.stmt import parse_lines

from lv_trans.sdk import SDKLibrary

from lv_trans.sdk import SDKLibrary, rewrite_renamed_references

from lv_trans.sdk.library import ParamSignature, SDKLibrary, SubVISignature

from lv_trans.sdk.library import ParamSignature, SubVISignature

from lv_trans.sdk.library import SDKLibrary

from lv_trans.semantic.document import build_semantic_document

from lv_trans.semantic.enrich import EnrichedVI_AST

from lv_trans.types.naming import vi_to_function_name

from lv_trans.types.type_system import sanitize_py_identifier, terminal_py_name, terminal_to_python

from lv_trans.types.type_system import terminal_to_c

from scripts.run_vi_behavior_probe import _run_generated, _values_match

import importlib.util

import json

import lv_trans.ai.client as ai_client_mod

import math

import os

import pytest

import re

import struct

import subprocess

import threading

import time

def _offline_ai_client():
    return AiClient(config=AiConfig(enabled=False, api_key=""))

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "e2e_real" / "pseudo" / "AddTwo.extract.json"

def test_addtwo_c_file_pair(tmp_path):
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    vi_path = Path(data["vi_path"])
    module = build_ir(vi_path, data["pseudo"], data.get("subvi_info") or "")
    header_content, source_content = CGenerator().generate(module, [])

    # 按 orchestrator._write_sources 的规则落盘
    fn = vi_to_function_name(vi_path, TargetLanguage.C)
    header = tmp_path / f"{fn}.h"
    source = tmp_path / f"{fn}.c"
    header.write_text(header_content, encoding="utf-8")
    source.write_text(source_content, encoding="utf-8")

    # source 的 include 必须指向实际写出的头文件名
    m = re.search(r'#include "([^"]+\.h)"', source_content)
    assert m is not None
    assert m.group(1) == header.name

    # 头文件声明与源文件定义签名一致
    decl = re.search(rf"^(\w[\w ]*\**)\s+{fn}\(([^)]*)\);", header_content, re.M)
    defn = re.search(rf"^(\w[\w ]*\**)\s+{fn}\(([^)]*)\)$", source_content, re.M)
    assert decl is not None, header_content
    assert defn is not None, source_content
    from lv_trans.codegen.artifact_contract import c_tokens
    assert [(kind, text) for kind, text, _, _ in c_tokens(" ".join(decl.groups())) if kind != "space"] == [
        (kind, text) for kind, text, _, _ in c_tokens(" ".join(defn.groups())) if kind != "space"
    ]

    # 基本结构完整（M_PI/M_E 兜底宏也用 #ifndef，只查 include guard）
    guard = f"{fn.upper()}_H"
    assert header_content.count(f"#ifndef {guard}") == 1
    assert source_content.count("{") == source_content.count("}")
    # 连线板输出端子 → 指针参数
    assert "double* sum" in header_content

def test_single_vi_pipeline_emit_c(tmp_path):
    """M1 管线 emit_c=True：同一 IR 附带产出 c/<fn>.h/.c。"""
    from lv_trans.pipeline import SingleVIPipeline
    from lv_trans.sdk import SDKLibrary

    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    vi_file = FIXTURE.parents[1] / "AddTwo.vi"
    result = SingleVIPipeline(output_dir=tmp_path, sdk=SDKLibrary(), use_ai=False, ai_client=_offline_ai_client()).run(
        vi_file,
        use_fixture=False,
        pseudo=data["pseudo"],
        subvi_info=data.get("subvi_info") or "",
        run_exec=False,
        emit_c=True,
    )
    assert "1.9 codegen_c" in result.steps
    c_files = result.validation.get("c_files", [])
    assert len(c_files) == 2
    header, source = (Path(p) for p in c_files)
    assert header.is_file() and source.is_file()
    assert header.parent.name == "c"
    text = source.read_text(encoding="utf-8")
    assert f'#include "{header.name}"' in text
    assert result.source_file.endswith(".py")
    for target, artifact in result.validation["artifacts"].items():
        report = json.loads(Path(artifact["report_file"]).read_text(encoding="utf-8"))
        assert report["schema_version"] == 1
        assert report["target"] == target
        assert report["artifact"] == artifact
        assert artifact["readability"]["states"]["runtime"] == "not_run"
        assert artifact["readability"]["states"]["behavior"] == "not_verified"
    c_artifact = result.validation["artifacts"]["c"]
    assert c_artifact["source_file"] == str(source)
    assert c_artifact["header_file"] == str(header)
    assert c_artifact["syntax"] == "not_run"
    assert c_artifact["compile"] == "not_run"
    assert c_artifact["contract"]["status"] == "not_verified"

def test_single_artifact_report_remeasures_post_gate_runtime_repair(tmp_path, monkeypatch):
    from lv_trans.pipeline import single_vi

    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    runs = iter([{"run_ok": False, "error": "synthetic repair trigger"}, {"run_ok": True}])
    monkeypatch.setattr(single_vi, "exec_python_file", lambda *_args, **_kwargs: next(runs))
    monkeypatch.setattr(single_vi, "try_auto_fix", lambda source, _result: source + "\n# runtime repair\n")
    result = SingleVIPipeline(output_dir=tmp_path, sdk=SDKLibrary(), use_ai=False, ai_client=_offline_ai_client()).run(
        FIXTURE.parents[1] / "AddTwo.vi", use_fixture=False,
        pseudo=data["pseudo"], subvi_info=data.get("subvi_info") or "", run_exec=True,
    )
    artifact = result.validation["artifacts"]["python"]
    assert artifact["post_gate_repair"]
    assert artifact["contract"]["status"] == "not_verified"
    assert artifact["runtime"] == "passed"
    assert artifact["syntax"] == "passed"
    assert artifact["readability"]["states"]["behavior"] == "not_verified"
    saved = json.loads(Path(artifact["report_file"]).read_text(encoding="utf-8"))
    assert saved["artifact"] == artifact
    gate = json.loads(Path(result.validation["code_agents"]["report_file"]).read_text(encoding="utf-8"))
    assert artifact["readability"]["comments"]["explanatory"] == gate["readability"]["comments"]["explanatory"] + 1
    for key in ("planned_naming", "naming", "actual_naming"):
        assert artifact["readability"][key] == gate["readability"][key]

def test_generate_from_ir_c_source_header_not_swapped():
    """batch 路径 generate_from_ir 对 C 不得互换 .h/.c（NI Case Structure 语料发现）。"""
    from lv_trans.codegen import generate_from_ir
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.ir.nodes import IrModule, IrNodeKind, TypedIrNode

    body = [TypedIrNode(IrNodeKind.RETURN, attrs={"value": "x"}, source_line="return x")]
    module = IrModule(vi_path="D:/x/Foo.vi", vi_name="Foo", mode="function", body=body)
    source, header, _, _ = generate_from_ir(module, [], TargetLanguage.C)
    # source 是 .c 体（#include + 函数定义），header 是 .h 守卫
    assert source.lstrip().startswith('#include')
    assert header.lstrip().startswith("#ifndef")
    assert source.rstrip().endswith("}")
    # 声明（带分号）只在头文件，不在源文件
    assert ");" in header

PSEUDO = """\
def demo(x, n):
    y = 0
    if x > 0 and True:
        y = x ** 2
    for i in range(n):
        y = y + i
    while y > 100:
        y = y - 1
    return y
"""

def _gen(pseudo: str = PSEUDO):
    module = build_ir(Path("D:/proj/Demo.vi"), pseudo, "")
    return CGenerator().generate(module, [])

def test_expr_keywords():
    assert py_expr_to_c("a and not b or True") == "a && !b || true"
    assert py_expr_to_c("x is None") == "x is NULL"  # is 保留原样，NULL 已翻

def test_expr_power():
    assert py_expr_to_c("x ** 2") == "pow(x, 2)"
    assert py_expr_to_c("(a + b) ** n") == "pow((a + b), n)"

def test_expr_word_boundary_safe():
    # 变量名包含 and/or/not 子串时不受影响
    assert py_expr_to_c("android + sandbox") == "android + sandbox"
    assert py_expr_to_c("Trueish") == "Trueish"

def test_return_type_inferred_not_void():
    header, source = _gen()
    assert "double Demo(" in header
    assert "double Demo(" in source
    assert "void Demo(" not in header

def test_void_when_no_return():
    header, source = _gen("def go(x):\n    y = x\n")
    assert "void Demo(" in header
    assert "return" not in source

def test_control_flow_blocks():
    _, source = _gen()
    assert "if (x > 0 && true) {" in source
    assert "for (int i = 0; i < n; i++) {" in source
    assert "while (y > 100) {" in source
    assert source.count("{") == source.count("}")

def test_power_translated_in_body():
    _, source = _gen()
    assert "pow(x, 2)" in source
    assert "**" not in source

def test_first_assign_declares_variable():
    _, source = _gen()
    assert "double y = 0;" in source
    # 再次赋值不重复声明
    assert source.count("double y") == 1

def test_params_not_redeclared():
    _, source = _gen("def f(x):\n    x = x + 1\n    return x\n")
    assert "double x = x" not in source
    assert "x = x + 1;" in source

def test_range_two_and_three_args():
    _, source = _gen("def f(n):\n    for k in range(2, n):\n        n = n + k\n")
    assert "for (int k = 2; k < n; k++) {" in source
    _, source3 = _gen("def f(n):\n    for k in range(0, n, 2):\n        n = n + k\n")
    assert "for (int k = 0; k < n; k += 2) {" in source3

def test_math_header_included():
    header, _ = _gen()
    assert "#include <math.h>" in header

def test_vistring_string_length_maps_to_strlen():
    assert py_expr_to_c("vistring.string_length(Content_Out)") == "strlen(Content_Out)"
    assert py_expr_to_c("vistring.string_length(s)") == "strlen(s)"
    # 其余 vistring 无安全C等价，保持可见（不生成非法C）
    assert "vistring.match_pattern" in py_expr_to_c("vistring.match_pattern(s, p)")

def test_math_functions_mapped_to_c():
    # 真实转换产物（starsim IR）中的表达式形态；ctl_X.t 端子取值剥离 .t
    assert py_expr_to_c("vimath.abs(ctl_Phase_shift.t)") == "fabs(ctl_Phase_shift)"
    assert py_expr_to_c("vimath.sin(ter_00C5)") == "sin(ter_00C5)"
    assert py_expr_to_c("math.atan2(y, x)") == "atan2(y, x)"
    assert py_expr_to_c("math.min(a, b) + math.max(c, d)") == "fmin(a, b) + fmax(c, d)"
    assert py_expr_to_c("abs(x)") == "fabs(x)"

def test_math_constants_and_unknown_kept():
    assert py_expr_to_c("2 * math.pi * f") == "2 * M_PI * f"
    # 未知函数保留原样，不静默生成错误C
    assert py_expr_to_c("vimath.reciprocal(x)") == "vimath.reciprocal(x)"
    # fabs 等已是C名称的不受 abs( 替换误伤
    assert py_expr_to_c("fabs(x)") == "fabs(x)"

def test_m_pi_guard_in_header():
    header, _ = _gen()
    assert "#ifndef M_PI" in header

def test_vilogic_select_to_ternary():
    assert (
        py_expr_to_c("vilogic.Select(ctl_s2delta_.t, ter_012B, 1.000000)")
        == "((ctl_s2delta_) ? (ter_012B) : (1.000000))"
    )
    # 嵌套/复杂参数不强行翻译，保留可见
    assert "vilogic.Select" in py_expr_to_c("vilogic.Select(f(a, b), x, y)")

def test_viarray_index_array_mapped():
    # 真实语料形态：尾随 None 是未接线端子
    assert py_expr_to_c("viarray.index_array(ter_194F,3,None)") == "ter_194F[3]"
    assert py_expr_to_c("viarray.index_array(arr, i)") == "arr[i]"
    # 索引未接线（None）不强行翻译
    assert "index_array" in py_expr_to_c("viarray.index_array(a,None,None)")

def test_vilogic_bool01_mapped():
    assert py_expr_to_c("vilogic.BoolTo_0_1(flag)") == "((flag) ? 1 : 0)"

def test_assign_build_array_declares_c_array():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.ASSIGN,
        attrs={"target": "ter_0054", "value": "viarray.build_array(ter_0063,ter_0037)"},
    )
    lines = _emit(node)
    assert lines == ["    double ter_0054[] = {ter_0063,ter_0037};"]

def test_assign_unmapped_viapi_stays_comment():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.ASSIGN,
        attrs={"target": "n", "value": "viarray.array_size(arr)"},
    )
    lines = _emit(node)
    assert lines == ["    /* UNLOWERED: n = viarray.array_size(arr) */"]

def test_named_unbundle_multi_target():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    # 真实语料行（MachineCluster）
    node = TypedIrNode(
        IrNodeKind.RAW,
        attrs={
            "text": (
                'ter_2176,ter_21B6=vicluster.NamedUnbundle('
                'ctl_MachineCluster.t,["MachineType","Num Of Val"])'
            )
        },
    )
    lines = _emit(node)
    assert lines == [
        "    double ter_2176 = ctl_MachineCluster.MachineType;",
        "    double ter_21B6 = ctl_MachineCluster.Num_Of_Val;",  # 空格字段名净化，.t 剥离
    ]

def test_named_bundle_field_assigns():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.RAW,
        attrs={"text": 'ter_0D47=vicluster.NamedBundle(Constant_ter_0C75,{"A":ter_0AE2})'},
    )
    lines = _emit(node)
    assert "    ter_0D47 = Constant_ter_0C75;" in lines
    assert "    ter_0D47.A = ter_0AE2;" in lines

def test_named_unbundle_count_mismatch_stays_comment():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.RAW,
        attrs={"text": 'a,b,c=vicluster.NamedUnbundle(src,["OnlyOne"])'},
        source_line='a,b,c=vicluster.NamedUnbundle(src,["OnlyOne"])',
    )
    lines = _emit(node)
    assert lines == ['    /* UNLOWERED: a,b,c=vicluster.NamedUnbundle(src,["OnlyOne"]) */']

def test_assign_node_named_unbundle_single_target():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.ASSIGN,
        attrs={"target": "ter_0063", "value": 'vicluster.NamedUnbundle(ctl_In.t,["Kp"])'},
    )
    lines = _emit(node)
    assert lines == ["    double ter_0063 = ctl_In.Kp;"]

def test_subvi_call_resolved_and_unresolved(tmp_path):
    from lv_trans.ir.nodes import IrModule, IrNodeKind, TypedIrNode
    from lv_trans.ir.type_codec import terminal_to_dict, type_to_dict
    from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection
    from lv_trans.registry import ConvertedVI

    # A resolved name alone does not prove a callable scalar C ABI.
    unproven = TypedIrNode(
        IrNodeKind.CALL,
        attrs={"call_kind": "subvi", "callee_fn": "get_dbl", "resolved": True, "args": "arr, key"},
    )
    assert _emit(unproven) == [
        "    /* UNLOWERED: SubVI lacks a compatible scalar C call contract */"
    ]

    # The positive case supplies the same declaration proof as production lowering.
    typ = LvType(LvTypeKind.DBL)
    pin = Terminal("Input", TerminalDirection.INPUT, typ)
    output = Terminal("Output", TerminalDirection.OUTPUT, typ)
    callee = tmp_path / "Callee.vi"
    contract = dict(
        abi="legacy-scalar-v1", vi_path=str(callee), symbol="Callee",
        mode="function", return_type="void",
        terminals=[terminal_to_dict(pin), terminal_to_dict(output)],
    )
    resolved = TypedIrNode(
        IrNodeKind.CALL,
        attrs=dict(
            call_kind="subvi", subvi_path=str(callee), callee_fn="python_alias",
            resolved=True, args="ctl_Input.t", targets=["value"],
            c_call_contract=contract,
            call_expression=dict(
                c_abi="legacy-scalar-v1", args=[dict(type=type_to_dict(typ))],
                return_arity=1, generated_slot=None,
                all_return_types=[type_to_dict(typ)], types=[type_to_dict(typ)],
            ),
        ),
    )
    module = IrModule(
        str(tmp_path / "Caller.vi"), "Caller", "function",
        terminals=[pin, output],
        body=[resolved, TypedIrNode(
            IrNodeKind.RAW, attrs=dict(text="value.connectTo(ctl_Output.t)"),
        )],
    )
    record = ConvertedVI(
        str(callee), "Callee", "python_alias", "python", "unused.py",
        header_file="Callee.h",
    )
    _header, source = CGenerator().generate(module, [record])
    assert '#include "Callee.h"' in _header
    assert "Callee(input, &lv_call_result_1);" in source
    assert "double value = lv_call_result_1;" in source
    assert "python_alias(" not in source
    assert "UNLOWERED" not in source

    # 真实语料形态：未解析子VI不能崩溃（此前 KeyError 'callee'）
    unresolved = TypedIrNode(
        IrNodeKind.CALL,
        attrs={
            "call_kind": "subvi",
            "subvi_path": "D:\\lib\\StarSim_File_GetDBL.vi",
            "callee_fn": "",
            "resolved": False,
            "args": "NameValueArr",
        },
    )
    lines = _emit(unresolved)
    assert lines == ["    /* unresolved subvi call: StarSim_File_GetDBL(NameValueArr) */"]

def test_raw_assign_lowered_to_c():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.RAW,
        attrs={"text": "ter_015C=vilogic.Select(ctl_s2delta_.t,ter_012B,1.000000)"},
    )
    lines = _emit(node)
    assert lines == [
        "    double ter_015C = ((ctl_s2delta_) ? (ter_012B) : (1.000000));"
    ]

def test_raw_without_c_equivalent_stays_comment():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.RAW,
        attrs={"text": "arr = viarray.BuildArray(a, b)"},
        source_line="arr = viarray.BuildArray(a, b)",
    )
    lines = _emit(node)
    assert lines == ["    /* UNLOWERED: arr = viarray.BuildArray(a, b) */"]

def test_scaffold_lines_filtered_from_c_body():
    pseudo = (
        "def demo(x):\n"
        '    ctl_btn = panel.addControl(data=True,className="Push Button",label="go")\n'
        "    y = x + 1\n"
        "    return y\n"
    )
    _, source = _gen(pseudo)
    assert "addControl" not in source
    assert "y = x + 1" in source.replace("double y = x + 1;", "y = x + 1")

def _emit(node):
    from lv_trans.ir.nodes import IrModule as _M  # noqa: F401
    gen = CGenerator()
    return gen._emit_node_c(node, "    ", set())

def test_cluster_unbundle_emits_field_access():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.CLUSTER_UNBUNDLE,
        attrs={"source": "cfg", "fields": ["kp", "ki"], "targets": ["kp", "ki"]},
    )
    lines = _emit(node)
    assert lines == ["    double kp = cfg.kp;", "    double ki = cfg.ki;"]

def test_cluster_build_emits_field_assigns():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.CLUSTER_BUILD,
        attrs={"base": "old", "fields": {"kp": "1.5", "en": "True"}, "targets": ["out"]},
    )
    lines = _emit(node)
    assert "    out = old;" in lines
    assert "    out.kp = 1.5;" in lines
    assert "    out.en = true;" in lines

def test_array_build_literal_declares_c_array():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.ARRAY_BUILD,
        attrs={"target": "gains", "value": "[1.0, 2.0, x]"},
    )
    lines = _emit(node)
    assert lines == ["    double gains[] = {1.0, 2.0, x};"]

def test_array_index_emits_assignment():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.ARRAY_INDEX,
        attrs={"target": "v", "value": "gains[0]"},
    )
    lines = _emit(node)
    assert lines == ["    double v = gains[0];"]

def test_cluster_fallback_to_comment_when_attrs_incomplete():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    node = TypedIrNode(
        IrNodeKind.CLUSTER_UNBUNDLE,
        attrs={"source": "cfg", "fields": ["a", "b"], "targets": ["x"]},  # 数量不匹配
        source_line="x = unbundle(cfg)",
    )
    lines = _emit(node)
    assert lines == ["    /* UNLOWERED: x = unbundle(cfg) */"]

def test_shift_register_refs_commented_not_leaked():
    """移位寄存器/循环对象引用无C等价，须注释而非泄漏非法C（NI Shift Registers 语料发现）。"""
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode
    # WhileLoop_N.addShiftRegister(init=...) 含 Python 关键字参数，非法C
    n1 = TypedIrNode(IrNodeKind.ASSIGN,
                     attrs={"target": "reg_63", "value": "WhileLoop_146.addShiftRegister(init=ter_0047)"})
    assert _emit(n1) == ["    /* UNLOWERED: reg_63 = WhileLoop_146.addShiftRegister(init=ter_0047) */"]
    # reg_N.tri/.tro 对标量做成员访问，非法
    n2 = TypedIrNode(IrNodeKind.ASSIGN, attrs={"target": "ter_0044", "value": "reg_63.tri"})
    assert _emit(n2)[0].strip().startswith("/*")

def test_running_average_expressions_lower_to_c():
    from lv_trans.codegen.c_gen import py_expr_to_c

    assert py_expr_to_c("vimath.random()") == "((double)rand() / (double)RAND_MAX)"
    assert py_expr_to_c(
        'vilogic.CompoundArithmetic(inputs=(a,b,c),mode="Add",invert_output=False,)'
    ) == "((a) + (b) + (c))"
    assert py_expr_to_c(
        'vilogic.CompoundArithmetic(inputs=(a,b),mode="And",invert_output=True,)'
    ) == "(!((a) && (b)))"

FIXTURE_real_ir = Path(__file__).resolve().parent / "fixtures" / "ir" / "starsim_fpga_zigzagv1v2v3cal.json"

_PY_MARKERS = ("vimath.", "vilogic.", "viarray.", "vicluster.", "panel.", " ** ")

@pytest.fixture(scope="module")
def zigzag_c() -> tuple[str, str]:
    data = json.loads(FIXTURE_real_ir.read_text(encoding="utf-8"))
    body = [
        TypedIrNode(
            IrNodeKind(n["kind"]),
            attrs=n.get("attrs", {}),
            source_line=n.get("source_line"),
        )
        for n in data["body"]
    ]
    module = IrModule(
        vi_path="D:/starsim/ZigZagV1V2V3Cal.vi",
        vi_name=data.get("vi_name", "ZigZag"),
        mode=data.get("mode", "function"),
        body=body,
    )
    return CGenerator().generate(module, [])

def test_no_python_residue(zigzag_c):
    _, source = zigzag_c
    residue = [
        line for line in source.splitlines()
        if any(m in line for m in _PY_MARKERS)
    ]
    assert residue == []

def test_no_comment_fallback(zigzag_c):
    _, source = zigzag_c
    comments = [l.strip() for l in source.splitlines() if l.strip().startswith("/*")]
    # 本fixture模块未带端子信息，输出接线降级为可见注释——这是唯一允许的注释类别
    assert all(c.startswith("/* output wire:") for c in comments), comments

def test_key_statements_emitted(zigzag_c):
    _, source = zigzag_c
    phase = re.search(r"double (\w+) = fabs\(ctl_Phase_shift\);", source)
    root = re.search(r"double (\w+) = sqrt\(3\.000000\);", source)
    assert phase and root
    assert re.search(r"double \w+ = \(\(ctl_s2delta_\) \? \(" + re.escape(root.group(1)) + r"\) : \(1\.000000\)\);", source)
    assert not phase.group(1).startswith("ter_")
    assert not root.group(1).startswith("ter_")

def test_output_wiring_with_terminals():
    """带输出端子的模块：connectTo 发射为指针参数写。"""
    from lv_trans.codegen.c_gen import CGenerator
    from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection

    data = json.loads(FIXTURE_real_ir.read_text(encoding="utf-8"))
    body = [
        TypedIrNode(IrNodeKind(n["kind"]), attrs=n.get("attrs", {}), source_line=n.get("source_line"))
        for n in data["body"]
    ]
    terminals = [
        Terminal(name="Phase_shift", direction=TerminalDirection.INPUT,
                 lv_type=LvType(kind=LvTypeKind.DBL)),
        Terminal(name="winding3", direction=TerminalDirection.OUTPUT,
                 lv_type=LvType(kind=LvTypeKind.DBL)),
    ]
    module = IrModule(
        vi_path="D:/starsim/ZigZag.vi", vi_name="ZigZag", mode="function",
        terminals=terminals, body=body,
    )
    _, source = CGenerator().generate(module, [])
    assert re.search(r"double\s*\*\s*winding3\b", source)  # Same pointer parameter, independent of spacing
    from lv_trans.codegen.readability_plan import prepare_codegen
    output_value = prepare_codegen(module, []).name_plan.mapping("c")["ter_0175"]
    assert "*winding3 = " + output_value + ";" in source  # Same IR wire feeds pointer output
    assert "/* output wire: ctl_winding3" not in source  # 不再降级

def test_braces_balanced_and_wellformed(zigzag_c):
    header, source = zigzag_c
    assert source.count("{") == source.count("}")
    # 每条语句行以 ; { } 结束；函数签名行（{ 在下一行）以 ) 结束
    for line in source.splitlines():
        s = line.strip()
        if not s or s.startswith(("#", "/*")):
            continue
        assert re.search(r"[;{})]$", s), f"malformed C line: {s}"

def _module_with_terminals():
    terminals = [
        Terminal(name="NameValueArray", direction=TerminalDirection.INPUT,
                 lv_type=LvType(kind=LvTypeKind.CLUSTER)),
        Terminal(name="Name", direction=TerminalDirection.INPUT,
                 lv_type=LvType(kind=LvTypeKind.STRING)),
        Terminal(name="DBL", direction=TerminalDirection.OUTPUT,
                 lv_type=LvType(kind=LvTypeKind.DBL)),
    ]
    body = [
        TypedIrNode(IrNodeKind.ASSIGN,
                    attrs={"target": "NameValueArray", "value": "ctl_NameValueArray.t", "indent": 1}),
        TypedIrNode(IrNodeKind.ASSIGN,
                    attrs={"target": "name", "value": "ctl_Name.t", "indent": 1}),
        TypedIrNode(IrNodeKind.ASSIGN,
                    attrs={"target": "ter_02BE", "value": 'ter_003A.astype("double")', "indent": 1}),
    ]
    return IrModule(vi_path="D:/x/GetDBL.vi", vi_name="GetDBL", mode="function",
                    terminals=terminals, body=body)

def test_astype_maps_to_c_cast():
    assert py_expr_to_c('ter_003A.astype("double")') == "((double)(ter_003A))"
    assert py_expr_to_c('x.astype("int32")') == "((int32_t)(x))"
    # 未知类型名保留可见
    assert "astype" in py_expr_to_c('x.astype("weird")')

def test_cluster_c_type_is_void_ptr_not_bare_struct():
    t_in = Terminal(name="cfg", direction=TerminalDirection.INPUT,
                    lv_type=LvType(kind=LvTypeKind.CLUSTER))
    t_out = Terminal(name="cfg_out", direction=TerminalDirection.OUTPUT,
                     lv_type=LvType(kind=LvTypeKind.CLUSTER))
    assert "struct*" not in terminal_to_c(t_in)
    assert "void*" in terminal_to_c(t_in)
    assert "struct*" not in terminal_to_c(t_out)

def test_ctl_input_mapped_to_param_name():
    _, source = CGenerator().generate(_module_with_terminals(), [])
    # ctl_NameValueArray → 参数 namevaluearray；目标是新本地变量需声明
    assert "double NameValueArray = namevaluearray;" in source
    assert "ctl_NameValueArray" not in source
    assert "((double)(ter_003A))" in source

def test_self_assignment_skipped():
    # name = ctl_Name.t → 映射后 name = name（自赋值）应被跳过
    _, source = CGenerator().generate(_module_with_terminals(), [])
    assert "name = name;" not in source

def test_declared_uses_signature_sanitization():
    gen = CGenerator()
    header, _ = gen.generate(_module_with_terminals(), [])
    # 签名参数为小写净化名
    assert "namevaluearray" in header
    assert "const void*" in header

def _gen_struct(pseudo: str) -> str:
    module = build_ir(Path("D:/x/Demo.vi"), pseudo, "")
    _, source = CGenerator().generate(module, [])
    return source

def test_for_loop_with_resolved_count():
    src = _gen_struct(
        "def demo(n):\n"
        '    ForLoop_1=main_diagram.addForLoop(N=n,Label="For Loop",size=(1,1),position=(0,0))\n'
        "    with ForLoop_1.diagram as diagram_2:\n"
        "        acc = 0\n"
        "        acc = acc + 1\n"
    )
    assert "for (int i_forloop_1 = 0; i_forloop_1 < (int)(n); i_forloop_1++) {" in src
    assert "double acc = 0;" in src
    assert src.count("{") == src.count("}")

def test_for_loop_unresolved_count_todo_block():
    src = _gen_struct(
        "def demo(x):\n"
        '    ForLoop_1=main_diagram.addForLoop(N=None,Label="For Loop",size=(1,1),position=(0,0))\n'
        "    with ForLoop_1.diagram as diagram_2:\n"
        "        y = x\n"
    )
    assert "TODO: loop count unresolved" in src
    assert src.count("{") == src.count("}")

def test_while_end_terminal_emits_real_c_condition():
    src = _gen_struct(
        "def demo(stop):\n"
        '    WhileLoop_2=main_diagram.addWhileLoop(Label="While Loop")\n'
        "    with WhileLoop_2.diagram as diagram_3:\n"
        "        stop.connectTo(WhileLoop_2.End)\n"
        "        value = 1\n"
    )
    assert "TODO: while-loop stop condition unresolved" not in src
    # LabVIEW While Loops are post-tested: the body always runs at least once,
    # then the conditional terminal is evaluated. Lower to while(1) with a
    # break guard instead of a pre-tested while(condition).
    assert "while (1) {" in src
    assert "if (!(!(stop))) break;" in src
    assert "WhileLoop_2.End" not in src

def test_while_shift_register_emits_init_read_and_writeback():
    src = _gen_struct(
        "def demo(stop):\n"
        '    WhileLoop_2=main_diagram.addWhileLoop(Label="While Loop")\n'
        "    reg_3=WhileLoop_2.addShiftRegister(init=0)\n"
        "    write_terminal=reg_3.tri\n"
        "    with WhileLoop_2.diagram as diagram_3:\n"
        "        vitime.WaitMs(0)\n"
        '        current=vilogic.CompoundArithmetic(inputs=(reg_3.tli,1),mode="Add",invert_output=False,)\n'
        "        current.connectTo(write_terminal)\n"
        "        stop.connectTo(WhileLoop_2.End)\n"
        "    final=reg_3.tro\n"
    )
    assert "double reg_3 = 0;" in src
    assert "lv_wait_ms((unsigned long)(0));" in src
    assert "double current = ((reg_3) + (1));" in src
    assert "reg_3 = current;" in src
    assert "double final = reg_3;" in src
    assert ".tri" not in src
    assert ".tli" not in src
    assert ".tro" not in src

def test_shift_register_output_compiles_with_msvc(tmp_path: Path):
    """Compile the generated state loop when a local VS C toolchain exists."""
    vs_root = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft Visual Studio"
    vcvars = next(vs_root.glob("*/*/VC/Auxiliary/Build/vcvars64.bat"), None)
    cl = next(vs_root.glob("*/*/VC/Tools/MSVC/*/bin/Hostx64/x64/cl.exe"), None)
    if vcvars is None or cl is None:
        pytest.skip("MSVC x64 toolchain is not installed")

    module = build_ir(
        Path("D:/x/Demo.vi"),
        "def demo(stop):\n"
        '    WhileLoop_2=main_diagram.addWhileLoop(Label="While Loop")\n'
        "    reg_3=WhileLoop_2.addShiftRegister(init=0)\n"
        "    write_terminal=reg_3.tri\n"
        "    with WhileLoop_2.diagram as diagram_3:\n"
        "        vitime.WaitMs(0)\n"
        '        current=vilogic.CompoundArithmetic(inputs=(reg_3.tli,1),mode="Add",invert_output=False,)\n'
        "        current.connectTo(write_terminal)\n"
        "        stop.connectTo(WhileLoop_2.End)\n",
        "",
    )
    header, source = CGenerator().generate(module, [])
    (tmp_path / "Demo.h").write_text(header, encoding="utf-8")
    source_path = tmp_path / "Demo.c"
    source_path.write_text(source, encoding="utf-8")

    env_script = tmp_path / "msvc_env.bat"
    env_script.write_text(f'@call "{vcvars}" >nul\n@set\n', encoding="utf-8")
    env_dump = subprocess.run(
        ["cmd.exe", "/d", "/c", str(env_script)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout
    env = os.environ.copy()
    env.update(
        line.split("=", 1) for line in env_dump.splitlines() if "=" in line
    )
    result = subprocess.run(
        [str(cl), "/nologo", "/W4", "/WX", "/c", str(source_path), f"/Fo{tmp_path / 'Demo.obj'}"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0, result.stdout + result.stderr

def test_wait_and_compound_arithmetic_emit_real_c():
    src = _gen_struct(
        "def demo(a, b, c):\n"
        "    vitime.WaitMs(0)\n"
        '    total=vilogic.CompoundArithmetic(inputs=(a,b,c),mode="Add",invert_output=False,)\n'
        "    sample=vimath.random()\n"
        "    result=total+sample\n"
    )
    assert "lv_wait_ms((unsigned long)(0));" in src
    assert "double total = ((a) + (b) + (c));" in src
    assert "double sample = ((double)rand() / (double)RAND_MAX);" in src
    assert "vitime." not in src
    assert "CompoundArithmetic" not in src

def test_boolean_case_to_if_else():
    src = _gen_struct(
        "def demo(flag):\n"
        "    CaseStructure_3=main_diagram.addCaseStructure(selector=flag,FrameNames=[False,True])\n"
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        a = 1\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        a = 2\n"
    )
    assert "if (flag) {" in src
    assert "} else {" in src
    # True 分支在前
    assert src.index("a = 2") < src.index("a = 1")
    assert src.count("{") == src.count("}")

def test_numeric_frames_else_if_chain():
    src = _gen_struct(
        "def demo(mode):\n"
        "    CaseStructure_3=main_diagram.addCaseStructure(selector=mode,FrameNames=[0,1,2])\n"
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        r = 10\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        r = 20\n"
        "    with CaseStructure_3.diagrams[2] as diagram_6:\n"
        "        r = 30\n"
    )
    assert "if (mode == 0) {" in src
    assert "} else if (mode == 1) {" in src
    assert "} else if (mode == 2) {" in src
    assert src.count("{") == src.count("}")

def test_string_frames_emit_real_strcmp_branches():
    # 现在字符串帧降为 strcmp if-else-if 链（此前整块注释）；分支内容为真实 C
    src = _gen_struct(
        "def demo(name):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=name,FrameNames=["idle","run"])\n'
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        s = 1\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        s = 2\n"
    )
    assert "TODO case on" not in src
    assert 'strcmp(name, "idle")' in src
    assert "double s = 1;" in src  # 真实语句，非注释
    assert "/* double s = 1; */" not in src

def test_loop_tunnels_lowered_to_array_writes():
    src = _gen_struct(
        "def demo(n):\n"
        '    ForLoop_1=main_diagram.addForLoop(N=n,Label="L",size=(1,1),position=(0,0))\n'
        "    with ForLoop_1.diagram as diagram_2:\n"
        "        x = Tunnel_100.tis[1]\n"
        "        Tunnel_200.append(x*2)\n"
    )
    # tis 读提升为带 TODO 的变量；append 降级为循环体数组写
    assert "double tunnel_100_in_1 = 0; /* TODO: wire from outer scope */" in src
    assert "double tunnel_200[(int)(n)];" in src
    assert "double x = tunnel_100_in_1;" in src
    assert "tunnel_200[i_forloop_1] = x*2;" in src
    assert "Tunnel_" not in src  # 无残留
    assert src.count("{") == src.count("}")

def test_case_tunnel_lowered_to_scalar():
    src = _gen_struct(
        "def demo(flag):\n"
        "    CaseStructure_3=main_diagram.addCaseStructure(selector=flag,FrameNames=[False,True])\n"
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        Tunnel_300.append(1.0)\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        Tunnel_300.append(2.0)\n"
    )
    assert "double tunnel_300 = 0;" in src
    assert "tunnel_300 = 1.0;" in src
    assert "tunnel_300 = 2.0;" in src
    assert src.count("double tunnel_300") == 1  # 只提升一次
    assert "Tunnel_" not in src

def test_unresolved_count_keeps_append_visible():
    src = _gen_struct(
        "def demo(x):\n"
        '    ForLoop_1=main_diagram.addForLoop(N=None,Label="L",size=(1,1),position=(0,0))\n'
        "    with ForLoop_1.diagram as diagram_2:\n"
        "        Tunnel_400.append(x)\n"
    )
    # 尺寸未知不生成数组，保持可见
    assert "tunnel_400[" not in src
    assert "Tunnel_400.append(x)" in src

def test_string_frames_to_strcmp_chain():
    src = _gen_struct(
        "def demo(name):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=name,FrameNames=["idle","run"])\n'
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        s = 1\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        s = 2\n"
    )
    assert 'if (strcmp(name, "idle") == 0) {' in src
    assert '} else if (strcmp(name, "run") == 0) {' in src
    assert "TODO case on" not in src
    assert src.count("{") == src.count("}")

def test_integer_range_frames_emit_comparisons_not_strcmp():
    # LabVIEW 整数范围帧（..-2 / N / 3..）→ 整数比较，非 strcmp（NI Case Structure 语料发现）
    src = _gen_struct(
        "def demo(k):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=k,FrameNames=["..-2","-1","1","3.."])\n'
        "    with CaseStructure_3.diagrams[0] as d0:\n        r = 1\n"
        "    with CaseStructure_3.diagrams[1] as d1:\n        r = 2\n"
        "    with CaseStructure_3.diagrams[2] as d2:\n        r = 3\n"
        "    with CaseStructure_3.diagrams[3] as d3:\n        r = 4\n"
    )
    assert "if (k <= -2) {" in src
    assert "} else if (k == -1) {" in src
    assert "} else if (k >= 3) {" in src
    assert "strcmp" not in src  # 整数选择器不得用 strcmp
    assert src.count("{") == src.count("}")

def test_int_multivalue_list_and_default_frames():
    # 真实 NI 语料：逗号多值列表 + 范围 + Default（引号感知解析 + OR 条件 + else）
    src = _gen_struct(
        "def demo(k):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=k,FrameNames=[" ..-2 "," -1, 1, 3 "," 0, 2, 4..9 "," Default "])\n'
        "    with CaseStructure_3.diagrams[0] as d0:\n        r = 1\n"
        "    with CaseStructure_3.diagrams[1] as d1:\n        r = 2\n"
        "    with CaseStructure_3.diagrams[2] as d2:\n        r = 3\n"
        "    with CaseStructure_3.diagrams[3] as d3:\n        r = 9\n"
    )
    assert "if (k <= -2) {" in src
    assert "(k == -1 || k == 1 || k == 3)" in src
    assert "(k == 0 || k == 2 || (k >= 4 && k <= 9))" in src
    assert "} else {" in src  # Default → else
    assert "strcmp" not in src
    assert src.count("{") == src.count("}")

def test_bounded_range_frame():
    src = _gen_struct(
        "def demo(k):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=k,FrameNames=["1..3","5"])\n'
        "    with CaseStructure_3.diagrams[0] as d0:\n        r = 1\n"
        "    with CaseStructure_3.diagrams[1] as d1:\n        r = 2\n"
    )
    assert "if ((k >= 1 && k <= 3)) {" in src
    assert "} else if (k == 5) {" in src

def test_string_frames_with_empty_frame_still_strcmp():
    # 含空帧 '' 的字符串 Case 不应落 TODO；空帧作字面空串匹配（NI Case Structure 语料发现）
    src = _gen_struct(
        "def demo(sel):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=sel,FrameNames=["apple","lemon",""])\n'
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n        r = 1\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n        r = 2\n"
        "    with CaseStructure_3.diagrams[2] as diagram_6:\n        r = 3\n"
    )
    assert 'strcmp(sel, "apple")' in src
    assert 'strcmp(sel, "")' in src  # 空帧 → 字面空串匹配
    assert "TODO case on" not in src
    assert src.count("{") == src.count("}")

def test_string_frames_default_maps_to_else():
    src = _gen_struct(
        "def demo(name):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=name,FrameNames=["on","Default"])\n'
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        s = 1\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        s = 9\n"
    )
    assert 'if (strcmp(name, "on") == 0) {' in src
    assert "} else {" in src
    assert "Default" not in src  # Default 帧不再作为字符串比较
    assert src.count("{") == src.count("}")

def test_string_frames_tunnel_lowered_in_strcmp_branches():
    """字符串帧改用 strcmp 链后，分支内隧道也正常降低（提升+标量写）。"""
    src = _gen_struct(
        "def demo(name):\n"
        '    CaseStructure_3=main_diagram.addCaseStructure(selector=name,FrameNames=["idle","run"])\n'
        "    with CaseStructure_3.diagrams[0] as diagram_4:\n"
        "        Tunnel_500.append(1.0)\n"
        "    with CaseStructure_3.diagrams[1] as diagram_5:\n"
        "        Tunnel_500.append(2.0)\n"
    )
    assert "double tunnel_500 = 0;" in src  # 提升一次
    assert "tunnel_500 = 1.0;" in src
    assert "tunnel_500 = 2.0;" in src
    assert 'strcmp(name, "idle")' in src
    assert "Tunnel_500.append" not in src  # 无残留
    assert src.count("{") == src.count("}")

def test_unmatched_decl_stays_comment_not_invalid_c():
    """声明无配对with块（提取不完整）：不得发射含图API/关键字实参的非法C。"""
    src = _gen_struct(
        "def f(n):\n"
        '    ForLoop_1=main_diagram.addForLoop(N=n,Label="L",size=(1,1),position=(0,0))\n'
        "    y = 1\n"
    )
    assert "double ForLoop_1" not in src
    assert "addForLoop" not in src or "/*" in [l.strip()[:2] for l in src.splitlines() if "addForLoop" in l][0]
    assert "double y = 1;" in src

def test_diagram_ref_stays_comment():
    src = _gen_struct("def f(x):\n    y = diagram_2.someApi(x)\n")
    assert "double y = diagram_2" not in src
    assert any("diagram_2.someApi" in l and l.strip().startswith("/*") for l in src.splitlines())

def test_nested_case_inside_for():
    src = _gen_struct(
        "def demo(n, flag):\n"
        '    ForLoop_1=main_diagram.addForLoop(N=n,Label="L",size=(1,1),position=(0,0))\n'
        "    with ForLoop_1.diagram as diagram_2:\n"
        "        CaseStructure_9=diagram_2.addCaseStructure(selector=flag,FrameNames=[False,True])\n"
        "        with CaseStructure_9.diagrams[0] as diagram_3:\n"
        "            v = 1\n"
        "        with CaseStructure_9.diagrams[1] as diagram_7:\n"
        "            v = 2\n"
    )
    assert "for (int i_forloop_1" in src
    assert "if (flag) {" in src
    assert src.index("for (") < src.index("if (flag)")
    assert src.count("{") == src.count("}")

pytestmark = pytest.mark.integration
