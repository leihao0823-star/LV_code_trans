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

def test_single_frontend_runs_real_normalized_stages_once(tmp_path: Path, monkeypatch):
    import importlib
    from collections import Counter
    from lv_trans.semantic import SemanticAnalyzer

    preparation = importlib.import_module("lv_trans.pipeline.prepare_vi")
    single = importlib.import_module("lv_trans.pipeline.single_vi")
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    pseudo = "\r\n" + data["pseudo"].replace("\n", "  \r\n") + "\r\n"
    info = (data.get("subvi_info") or "").replace("Input/Output", "InputOutput")
    events, seen = [], {}

    def spy(owner, name):
        original = getattr(owner, name)
        def wrapped(*args, **kwargs):
            events.append(name)
            value = original(*args, **kwargs)
            seen[name] = (args, value)
            return value
        monkeypatch.setattr(owner, name, wrapped)

    for name in ("parse_raw_output", "normalize_advisor_output", "register_subvi_from_info",
                 "ensure_subvi_signatures", "build_semantic_document"):
        spy(preparation, name)
    spy(PseudocodeParser, "parse")
    for name in ("verify_params", "trace_variables", "apply_semantic_bindings", "enrich"):
        spy(SemanticAnalyzer, name)
    spy(single, "build_module_from_enriched")
    spy(single, "apply_semantic_to_ir")
    result = SingleVIPipeline(output_dir=tmp_path, use_ai=False, ai_client=_offline_ai_client()).run(
        tmp_path / "AddTwo.vi", pseudo=pseudo, subvi_info=info, use_fixture=True,
    )
    assert result.validation["syntax_ok"], result.errors
    assert all(count == 1 for count in Counter(events).values()), events
    assert events == ["parse_raw_output", "normalize_advisor_output", "parse",
                      "register_subvi_from_info", "ensure_subvi_signatures", "verify_params",
                      "trace_variables", "build_semantic_document", "apply_semantic_bindings",
                      "enrich", "build_module_from_enriched", "apply_semantic_to_ir"]
    internal = seen["normalize_advisor_output"][1]
    ast = seen["parse"][1]
    enriched = seen["enrich"][1]
    assert internal.pseudo != pseudo
    assert seen["parse"][0][2] == internal.pseudo
    assert seen["register_subvi_from_info"][0][2] == internal.subvi_info
    assert enriched.ast is ast
    assert seen["build_module_from_enriched"][0][0] is enriched
    assert result.ast_ops == len(ast.operations)
    assert result.subvi_deps == list(ast.subvi_dependencies)
    assert result.validation["connector_ok"] == enriched.validation.connector_ok
    assert result.validation["named_vars"] == len(enriched.var_semantics)

def test_preparation_fetches_before_enrich_and_registers_types_once(tmp_path: Path, monkeypatch):
    from lv_trans.pipeline.prepare_vi import prepare_vi
    from lv_trans.semantic import SemanticAnalyzer

    callee = tmp_path / "Child.vi"
    callee.write_bytes(b"fake VI identity; never extracted")
    sdk = SDKLibrary()
    events = []
    class TypedParser(PseudocodeParser):
        def parse(self, path, pseudo):
            ast = super().parse(path, pseudo)
            ast.input_controls.extend([
                ControlNode(ctl_name="ctl_mode", control_type="Ring", label="Mode",
                            attrs={"ring_names": ["Off", "On"], "ring_values": [0, 1]}),
                ControlNode(ctl_name="ctl_config", control_type="Cluster", label="Config",
                            attrs={"cluster_fields": {"value": "DBL"}}),
            ])
            return ast

    def fetch(path):
        events.append("fetch")
        assert path == str(callee)
        return "Input: value (DBL)\nOutput: result (DBL)"

    original = SemanticAnalyzer.enrich
    def enrich(self, ast, fixes, semantics, library, **kwargs):
        events.append("enrich")
        assert library.get_subvi_signature(str(callee)) is not None
        return original(self, ast, fixes, semantics, library, **kwargs)
    monkeypatch.setattr(SemanticAnalyzer, "enrich", enrich)
    for name in ("get_or_create_enum", "get_or_create_cluster"):
        original_method = getattr(sdk, name)
        def counted(*args, _name=name, _original=original_method, **kwargs):
            events.append(_name)
            return _original(*args, **kwargs)
        monkeypatch.setattr(sdk, name, counted)
    prepared = prepare_vi(
        tmp_path / "Parent.vi", 'result = vibridge.subvi(r"' + str(callee) + '", value)',
        "", sdk, parser=TypedParser(), fetch_fn=fetch,
    )
    from lv_trans.pipeline.ir_stage import build_module_from_enriched
    build_module_from_enriched(prepared.enriched, tmp_path / "Parent.vi", "", sdk,
                               pseudo=prepared.internal.pseudo)
    assert events == ["fetch", "enrich", "get_or_create_enum", "get_or_create_cluster"]
    assert not prepared.pending_signatures
    assert prepared.report.subvi_checks[0]["status"] == "ok"

def test_single_disabled_runtime_blocks_all_ai_surfaces(tmp_path: Path, monkeypatch):
    import importlib
    from lv_trans.ai.client import AiConfig
    from lv_trans.ai.service import resolve_ai_runtime
    single = importlib.import_module("lv_trans.pipeline.single_vi")
    shared = AiClient(AiConfig(enabled=True, api_key="offline-test-key"))
    runtime = resolve_ai_runtime(shared, use_ai=False)
    def forbidden(*args, **kwargs):
        raise AssertionError("disabled request must not call AI or resolve configuration again")
    monkeypatch.setattr(AiClient, "chat_json", forbidden)
    monkeypatch.setattr(single, "resolve_ai_runtime", forbidden)
    monkeypatch.setattr(single, "make_ai_semantic_fn", forbidden)
    monkeypatch.setattr(single, "ai_validate_conversion", forbidden)
    monkeypatch.setenv("LV_AGENT_CODE_OPTIMIZER", "1")
    monkeypatch.setenv("LV_AGENT_CODE_REVIEWER", "1")
    original_codegen = single.generate_from_ir
    def generate(*args, **kwargs):
        assert kwargs["ai_client"] is runtime.client
        assert kwargs["ai_client"] is not None
        assert not kwargs["use_llm"]
        return original_codegen(*args, **kwargs)
    monkeypatch.setattr(single, "generate_from_ir", generate)
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    result = SingleVIPipeline(output_dir=tmp_path, ai_runtime=runtime).run(
        tmp_path / "AddTwo.vi", pseudo=data["pseudo"],
        subvi_info=data.get("subvi_info") or "", emit_c=True,
    )
    assert result.validation["syntax_ok"], result.errors
    assert result.validation["semantic_ai_contribution"]["outcome"] == "disabled"
    assert result.validation["ai_validation"]["outcome"] == "disabled"
    assert result.validation["ai_validation"]["source"] == "rules"
    assert result.validation["ai_validation"]["passed"] == all(
        c["ok"] for c in result.validation["result_checks"]
    )
    assert shared.config.enabled and shared.enabled

def test_python_validation_does_not_write_bytecode(tmp_path: Path, monkeypatch):
    from lv_trans.pipeline.validate import validate_python_file, validate_python_source
    import py_compile
    import tempfile

    def forbidden(*args, **kwargs):
        raise AssertionError("syntax validation must stay in memory")

    monkeypatch.setattr(py_compile, "compile", forbidden)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", forbidden)
    source_file = tmp_path / "module.py"
    source_file.write_text("def value():\n    return 42\n", encoding="utf-8")
    assert validate_python_file(source_file)["syntax_ok"]
    assert validate_python_source("x = 42", label="candidate")["syntax_ok"]
    assert not (tmp_path / "__pycache__").exists()
    bad = validate_python_source("return 42", label="candidate")
    assert not bad["syntax_ok"]
    assert bad["label"] == "candidate"
    assert bad["error_kind"] == "syntax"
    assert bad["line"] == 1

def test_python_validation_retains_read_errors(tmp_path: Path, monkeypatch):
    from lv_trans.pipeline.validate import validate_python_file

    missing = validate_python_file(tmp_path / "missing.py")
    assert not missing["syntax_ok"]
    assert missing["error_kind"] == "missing_file"
    assert missing["path"].endswith("missing.py")

    source_file = tmp_path / "invalid.py"
    source_file.write_bytes(b"\xff")
    assert validate_python_file(source_file)["error_kind"] == "decode"

    def unreadable(*args, **kwargs):
        raise PermissionError("source unavailable")

    monkeypatch.setattr(Path, "read_text", unreadable)
    failed = validate_python_file(source_file)
    assert not failed["syntax_ok"]
    assert failed["error_kind"] == "io"
    assert "PermissionError" in failed["error"]

def test_long_vi_output_names_are_bounded_and_unique():
    from lv_trans.types.naming import bounded_path_component, normalize_filename

    assert normalize_filename("Simple VI.vi") == "simple_vi.py"
    first = "Long VI " * 30 + "first.vi"
    second = "Long VI " * 30 + "second.vi"
    assert len(normalize_filename(first)) <= 67
    assert normalize_filename(first) != normalize_filename(second)
    assert normalize_filename(first) == normalize_filename(first)
    assert bounded_path_component("short") == "short"
    assert len(bounded_path_component("a" * 300, 40)) <= 40

def test_long_source_path_never_creates_cache_path(tmp_path: Path):
    from lv_trans.pipeline.validate import validate_python_file
    from importlib.util import cache_from_source

    # The .py remains below legacy MAX_PATH; its .pyc.<id> would cross it.
    folder = tmp_path / "long_source"
    folder.mkdir()
    stem_length = max(1, 239 - len(str(folder)) - 4)
    source_file = folder / (("m" * stem_length) + ".py")
    source_file.write_text("answer = 42\n", encoding="utf-8")
    assert len(cache_from_source(str(source_file))) > len(str(source_file))
    assert validate_python_file(source_file)["syntax_ok"]
    assert not (folder / "__pycache__").exists()

def test_duplicate_advisor_control_identifier_forces_honest_stub(tmp_path: Path):
    vi = tmp_path / "Sine.vi"
    vi.write_bytes(b"")
    pseudo = """\
from viscriptpy import *
VI=vi.VI("Sine.vi")
panel=VI.panel
main_diagram=VI.diagram
ctl_x=panel.addNumericControl(is_indicator=False,label="x",dtype="double")
ctl_sin_x_=panel.pages[0].addNumericControl(is_indicator=True,label="sin(x)",dtype="double")
ctl_sin_x_=panel.pages[1].addArray(is_indicator=True,label="sin(x)",dim=1,dtype="double")
ter_a=vimath.sin(ctl_x.t)
ter_a.connectTo(ctl_sin_x_.t)
"""
    result = SingleVIPipeline(
        output_dir=tmp_path / "out",
        sdk=SDKLibrary(),
        use_ai=False,
        ai_client=_offline_ai_client(),
    ).run(
        vi,
        use_fixture=False,
        pseudo=pseudo,
        subvi_info="Inputs:\n  x (Double)\nOutputs:\n  sin(x) (Double)\n",
    )
    assert not result.errors
    assert result.validation["lowering_status"] == "DEGRADED"
    source = Path(result.source_file).read_text(encoding="utf-8")
    assert "UNLOWERED: AdvisorControlIdCollision" in source
    namespace: dict[str, object] = {}
    exec(source, namespace)
    with pytest.raises(NotImplementedError, match="AdvisorControlIdCollision"):
        namespace["Sine"](0.0)

def test_unresolved_subvi_outputs_poison_dependent_output(tmp_path: Path):
    vi = tmp_path / "Uses Missing.vi"
    vi.write_bytes(b"")
    pseudo = """\
from viscriptpy import *
VI=vi.VI("Uses Missing.vi")
panel=VI.panel
main_diagram=VI.diagram
ctl_input=panel.addNumericControl(is_indicator=False,label="input",dtype="double")
ctl_output=panel.addNumericControl(is_indicator=True,label="output",dtype="double")
X,Y=vibridge.subvi(r"Missing.vi",ctl_input.t)
ter_result=X+Y
ter_result.connectTo(ctl_output.t)
"""
    result = SingleVIPipeline(
        output_dir=tmp_path / "out",
        sdk=SDKLibrary(),
        use_ai=False,
        ai_client=_offline_ai_client(),
    ).run(
        vi,
        use_fixture=True,
        pseudo=pseudo,
        subvi_info="Inputs:\n  input (Double)\nOutputs:\n  output (Double)\n",
    )
    assert not result.errors
    assert result.validation["lowering_status"] == "DEGRADED"
    source = Path(result.source_file).read_text(encoding="utf-8")
    assert "X + Y" not in source
    assert "UNLOWERED:" in source
    namespace: dict[str, object] = {}
    exec(source, namespace)
    with pytest.raises(NotImplementedError):
        namespace["Uses_Missing"](1.0)

REAL_CYCLE = (
    'error:\n"Release Queue","SubVI","MergeError","FlatSequence",'
    '"Obtain Queue",the wires of these nodes form a cycle, making these '
    "parts of the diagram interdependent, so each must wait for an input "
    "from the other and none can execute."
)

def test_cycle_parser_keeps_advisor_node_order_and_multiplicity():
    info = parse_advisor_graph_cycle(REAL_CYCLE)
    assert info is not None
    assert info.nodes == (
        "Release Queue",
        "SubVI",
        "MergeError",
        "FlatSequence",
        "Obtain Queue",
    )
    assert info.to_dict()["kind"] == "AdvisorGraphCycle"
    assert parse_advisor_graph_cycle("error: vi_advisor has no license") is None
    assert parse_advisor_graph_cycle("x = 'form a cycle'") is None

    repeated = parse_advisor_graph_cycle(
        'error: "Invoke","Property","Property","Invoke",'
        "the wires of these nodes form a cycle."
    )
    assert repeated is not None
    assert repeated.nodes == ("Invoke", "Property", "Property", "Invoke")

def test_cycle_becomes_one_typed_ast_operation(tmp_path: Path):
    ast = PseudocodeParser().parse(tmp_path / "Timed Loop Mode.vi", REAL_CYCLE)
    assert len(ast.operations) == 1
    op = ast.operations[0]
    assert op.op_kind == OpKind.ADVISOR_GRAPH_CYCLE
    assert op.attrs["nodes"][0] == "Release Queue"

def test_cycle_pipeline_completes_with_honest_python_and_c_stub(tmp_path: Path):
    vi = tmp_path / "Timed Loop Mode.vi"
    vi.write_bytes(b"")
    out = tmp_path / "out"

    result = SingleVIPipeline(
        output_dir=out,
        sdk=SDKLibrary(),
        use_ai=False,
        ai_client=_offline_ai_client(),
    ).run(
        vi,
        use_fixture=False,
        pseudo=REAL_CYCLE,
        subvi_info="Inputs:\n  mode (I32)\nOutputs:\n  status (I32)\n",
        emit_c=True,
    )

    assert not result.errors
    assert "1.11 result_validate" in result.steps
    assert result.validation["syntax_ok"] is True
    assert result.validation["lowering_status"] == "DEGRADED"
    assert result.validation["advisor_graph_cycle"]["nodes"][-1] == "Obtain Queue"
    assert any("AdvisorGraphCycle" in warning for warning in result.warnings)

    source = Path(result.source_file).read_text(encoding="utf-8")
    assert 'raise NotImplementedError("UNLOWERED: AdvisorGraphCycle")' in source

    ir = json.loads(Path(result.validation["ir_file"]).read_text(encoding="utf-8"))
    assert len(ir["body"]) == 1
    assert ir["body"][0]["kind"] == IrNodeKind.UNSUPPORTED_INTRINSIC.value
    assert ir["body"][0]["attrs"]["nodes"][2] == "MergeError"

    c_source = next((out / "c").glob("*.c")).read_text(encoding="utf-8")
    assert "UNLOWERED: AdvisorGraphCycle" in c_source
    assert "Release Queue" in c_source

    namespace: dict[str, object] = {}
    exec(compile(source, result.source_file, "exec"), namespace)
    fn = namespace["Timed_Loop_Mode"]
    with pytest.raises(NotImplementedError, match="AdvisorGraphCycle"):
        fn(0)

def _offline_ai_client():
    return AiClient(config=AiConfig(enabled=False, api_key=""))

def _client_returning(text):
    c = AiClient(config=AiConfig(enabled=True, api_key="x"))
    c.chat = Mock(return_value=text)
    return c

def test_chat_json_empty_returns_dict():
    client = _client_returning("")
    assert client.chat_json("s", "u") == {}
    client.chat.assert_called_once()

def test_chat_json_invalid_returns_dict():
    client = _client_returning("garbage not json")
    assert client.chat_json("s", "u") == {}
    client.chat.assert_called_once()

def test_chat_json_array_returns_empty_dict():
    # 顶层是数组而非对象 → {}
    client = _client_returning("[1,2,3]")
    assert client.chat_json("s", "u") == {}
    client.chat.assert_called_once()

def test_chat_json_valid_passthrough():
    client = _client_returning('{"a": 1}')
    assert client.chat_json("s", "u") == {"a": 1}
    client.chat.assert_called_once()

def test_semantic_fn_empty_ai_response_no_crash():
    # 此前 json.loads("") 的 JSONDecodeError 未被 catch(只catch RuntimeError) → 崩溃
    client = _client_returning("")
    fn = make_ai_semantic_fn(client)
    internal = InternalFormat(vi_path="D:/x.vi", vi_name="X", pseudo="a=1", subvi_info="")
    assert fn(internal) == []
    client.chat.assert_called_once()  # 优雅回退，不抛

def test_semantic_fn_malformed_ai_response_no_crash():
    client = _client_returning("{not valid")
    fn = make_ai_semantic_fn(client)
    internal = InternalFormat(vi_path="D:/x.vi", vi_name="X", pseudo="a=1", subvi_info="")
    assert fn(internal) == []
    client.chat.assert_called_once()

def test_align_matches_codegen_param_order():
    """Codegen sorts From/To before Value; COM Inputs may not."""
    params = [
        ParamSignature(name="component_name"),
        ParamSignature(name="Current_Edge_Index"),
        ParamSignature(name="From"),
        ParamSignature(name="To"),
        ParamSignature(name="tree_edge"),
        ParamSignature(name="type"),
        ParamSignature(name="Value"),
    ]
    wire = "type,From,To,tree_edge,Value,Current_Edge_Index,component_name"
    assert align_call_args_to_signature(wire, params) == (
        "component_name, Current_Edge_Index, From, To, tree_edge, type, Value"
    )

def test_converted_vi_signature_overwrites_com_order(tmp_path: Path):
    """After convert, SDK params must match generated def order (not COM Inputs)."""
    vi = tmp_path / "StarSim_Trans_ComponentsBundel.vi"
    vi.write_bytes(b"")
    sdk = SDKLibrary()
    # Simulate COM Inputs order (Value before From).
    sdk.subvi_signatures[str(vi.resolve()).lower()] = SubVISignature(
        path=str(vi),
        params=[
            ParamSignature(name="component_name"),
            ParamSignature(name="Current_Edge_Index"),
            ParamSignature(name="Value"),
            ParamSignature(name="From"),
        ],
    )
    sdk.add_converted_vi(
        str(vi),
        {
            "function_name": "StarSim_Trans_ComponentsBundel",
            "params": [
                {"name": "component_name", "type": "STRING"},
                {"name": "Current_Edge_Index", "type": "I32"},
                {"name": "From", "type": "I32"},
                {"name": "Value", "type": "ARRAY"},
            ],
            "returns": [{"name": "circuit_element", "type": "CLUSTER"}],
        },
        "def StarSim_Trans_ComponentsBundel():\n    pass\n",
    )
    sig = sdk.get_subvi_signature(str(vi))
    assert [p.name for p in sig.params] == [
        "component_name",
        "Current_Edge_Index",
        "From",
        "Value",
    ]

def test_align_leaves_ambiguous_blob():
    params = [ParamSignature(name="a"), ParamSignature(name="b")]
    assert align_call_args_to_signature("x, y", params) == "x, y"
    assert align_call_args_to_signature("a, b, c", params) == "a, b, c"
    assert align_call_args_to_signature("a, f(b)", params) == "a, f(b)"

def test_resistor_like_call_aligned_in_codegen(tmp_path: Path):
    bundel = tmp_path / "StarSim_Trans_ComponentsBundel.vi"
    bundel.write_bytes(b"")
    sdk = SDKLibrary()
    key = str(bundel.resolve()).lower()
    sdk.subvi_signatures[key] = SubVISignature(
        path=str(bundel),
        params=[
            ParamSignature(name="component_name"),
            ParamSignature(name="Current_Edge_Index"),
            ParamSignature(name="From"),
            ParamSignature(name="To"),
            ParamSignature(name="tree_edge"),
            ParamSignature(name="type"),
            ParamSignature(name="Value"),
        ],
        returns=[
            ParamSignature(name="circuit_element", is_indicator=True),
            ParamSignature(name="Next_Edge_index", is_indicator=True),
        ],
    )
    sdk.converted_functions[key] = {
        "function_name": "StarSim_Trans_ComponentsBundel",
        "vi_name": "StarSim_Trans_ComponentsBundel",
        "params": [
            {"name": "component_name"},
            {"name": "Current_Edge_Index"},
            {"name": "From"},
            {"name": "To"},
            {"name": "tree_edge"},
            {"name": "type"},
            {"name": "Value"},
        ],
    }

    pseudo = (
        'ctl_from=panel.addNumericControl(label="From",is_indicator=False,dtype="I32")\n'
        'ctl_to=panel.addNumericControl(label="To",is_indicator=False,dtype="I32")\n'
        'ctl_name=panel.addStringControl(label="Name",is_indicator=False)\n'
        "type=5\n"
        "From=ctl_from.t\n"
        "To=ctl_to.t\n"
        "tree_edge=None\n"
        "Value=[1.0]\n"
        "Current_Edge_Index=0\n"
        "component_name=ctl_name.t\n"
        f'circuit_element,Next_Edge_index=vibridge.subvi(r"{bundel}",'
        "type,From,To,tree_edge,Value,Current_Edge_Index,component_name)\n"
    )
    caller = tmp_path / "Caller.vi"
    caller.write_bytes(b"")
    ast = PseudocodeParser().parse(caller, pseudo)
    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        caller,
        "Inputs:\n  From (I32)\n  To (I32)\n  Name (String)\n",
        sdk,
        pseudo=pseudo,
    )
    src, _ = PythonGenerator().generate(module, [])
    assert "StarSim_Trans_ComponentsBundel(" in src
    call = next(ln for ln in src.splitlines() if "StarSim_Trans_ComponentsBundel(" in ln)
    # 参数按 SDK 签名顺序对齐（component_name, Current_Edge_Index, From, To,
    # tree_edge, type, Value），值经 Tick 32/36/37 折叠：
    #   component_name→name（输入别名）, Current_Edge_Index→0, type→5, tree_edge→None。
    # wire 顺序会是 (5, from_, to, None, Value, 0, name)，与此不同 → 证明对齐生效。
    assert "StarSim_Trans_ComponentsBundel(component_name, Current_Edge_Index, From, To, tree_edge, type, Value)" in call
    captured = []
    def record_call(*args):
        captured.append(args)
        return {}, 1
    namespace = {"StarSim_Trans_ComponentsBundel": record_call}
    exec(src, namespace)
    namespace["Caller"](2, 3, "component")
    assert captured == [("component", 0, 2, 3, None, 5, [1.0])]

def test_generated_call_maps_labview_names_case_insensitively():
    def C_to_F(celsius):
        return celsius * 9.0 / 5.0 + 32.0

    assert _run_generated(
        C_to_F,
        {"Celsius": 37.0},
        ["Fahrenheit"],
    ) == {"Fahrenheit": 98.6}

def test_behavior_comparison_is_recursive_and_tolerant():
    labview = {"out": [1.0, {"x": 2.0}]}
    generated = {"out": [1.0 + 1e-13, {"x": 2.0}]}
    assert _values_match(labview, generated, rel_tol=0.0, abs_tol=1e-12)
    assert not _values_match(labview, {"out": [1.1]}, rel_tol=0.0, abs_tol=1e-12)

def test_build_array_flattens_slice():
    line = "para_out=viarray.build_array(a,para[1:5],b)"
    out = translate_viscript_statements(line, {})
    assert out == ["para_out = [a, *para[1:5], b]"]

def test_build_array_scalars_unchanged():
    line = "xs=viarray.build_array(1,2,3)"
    out = translate_viscript_statements(line, {})
    assert out == ["xs = [1, 2, 3]"]

def test_build_array_list_literal_unpacked():
    line = "xs=viarray.build_array(0,[1,2],3)"
    out = translate_viscript_statements(line, {})
    assert out == ["xs = [0, *[1,2], 3]"]

def test_dfig_inverse_matrix_rows_are_algorithm_not_scaffold():
    line = (
        "ter_0565,ter_056E="
        "viarray.index_array(inverse_matrix,"
        "(0,None,ter_056E,1,None),(1,None))"
    )

    assert is_scaffold_line(line) is False
    assert translate_viscript_statements(line, {}) == [
        "ter_0565 = inverse_matrix[0]",
        "ter_056E = inverse_matrix[1]",
    ]

def test_array_subset_uses_start_plus_length():
    assert translate_viscript_statements(
        "ter_0256=viarray.array_subset(para,(1,5))",
        {},
    ) == ["ter_0256=para[1:1+5]"]

def test_dfig_output_has_no_ter_residual_and_flattens_subset():
    result = run_pipeline(
        [
            "ter_0565 = inverse_matrix[0]",
            "ter_056E = inverse_matrix[1]",
            "ter_0256 = para[1:1+5]",
            "ter_059A, ter_05A0 = ter_0565[0], ter_0565[1]",
            "ter_0580 = ter_056E[1]",
            (
                "para_out = [para[0], ter_0256, ter_059A, "
                "ter_05A0, ter_0580]"
            ),
            "return para_out",
        ]
    )
    source = "\n".join(result.lines)

    assert "ter_" not in source
    assert "*para[1:1+5]" in source
    assert "inverse_matrix[0]" in source
    assert "inverse_matrix[1]" in source

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "e2e_real" / "pseudo" / "AddTwo.extract.json"

pytestmark = pytest.mark.integration
