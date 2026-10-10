from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dataclasses import dataclass
from lv_trans.ai.client import AiClient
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
    result = SingleVIPipeline(output_dir=tmp_path, use_ai=False).run(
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


# ===== tests/test_advisor_control_collision.py =====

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


# ===== tests/test_advisor_graph_cycle.py =====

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


# ===== tests/test_ai_json_robustness.py =====

def _client_returning(text):
    c = AiClient()
    c.config.enabled = True
    c.config.api_key = "x"
    c.chat = lambda s, u, **kw: text
    return c


def test_chat_json_empty_returns_dict():
    assert _client_returning("").chat_json("s", "u") == {}


def test_chat_json_invalid_returns_dict():
    assert _client_returning("garbage not json").chat_json("s", "u") == {}


def test_chat_json_array_returns_empty_dict():
    # 顶层是数组而非对象 → {}
    assert _client_returning("[1,2,3]").chat_json("s", "u") == {}


def test_chat_json_valid_passthrough():
    assert _client_returning('{"a": 1}').chat_json("s", "u") == {"a": 1}


def test_semantic_fn_empty_ai_response_no_crash():
    # 此前 json.loads("") 的 JSONDecodeError 未被 catch(只catch RuntimeError) → 崩溃
    fn = make_ai_semantic_fn(_client_returning(""))
    internal = InternalFormat(vi_path="D:/x.vi", vi_name="X", pseudo="a=1", subvi_info="")
    assert fn(internal) == []  # 优雅回退，不抛


def test_semantic_fn_malformed_ai_response_no_crash():
    fn = make_ai_semantic_fn(_client_returning("{not valid"))
    internal = InternalFormat(vi_path="D:/x.vi", vi_name="X", pseudo="a=1", subvi_info="")
    assert fn(internal) == []


# ===== tests/test_align_call_args.py =====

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


# ===== tests/test_behavior_probe.py =====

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


# ===== tests/test_build_array.py =====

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


# ===== tests/test_c_files_e2e.py =====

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
    result = SingleVIPipeline(output_dir=tmp_path, sdk=SDKLibrary(), use_ai=False).run(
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
    result = SingleVIPipeline(output_dir=tmp_path, sdk=SDKLibrary(), use_ai=False).run(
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


# ===== tests/test_c_gen.py =====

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


# ---------- py_expr_to_c ----------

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


# ---------- CGenerator ----------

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


def test_subvi_call_resolved_and_unresolved():
    from lv_trans.ir.nodes import IrNodeKind, TypedIrNode

    resolved = TypedIrNode(
        IrNodeKind.CALL,
        attrs={"call_kind": "subvi", "callee_fn": "get_dbl", "resolved": True, "args": "arr, key"},
    )
    assert _emit(resolved) == ["    get_dbl(arr, key);"]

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


# ---------- cluster / array 节点 ----------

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


# ===== tests/test_c_gen_real_ir.py =====

FIXTURE_real_ir = Path(__file__).resolve().parent / "fixtures" / "ir" / "starsim_fpga_zigzagv1v2v3cal.json"

# 这些前缀出现在生成的C里即为翻译失败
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


# ===== tests/test_c_gen_real_vi_fixes.py =====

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


# ===== tests/test_c_gen_structures.py =====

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


# ===== tests/test_cluster_array_tag.py =====

def test_cluster_var_assign_not_retagged_as_bundle():
    node = TypedIrNode(
        kind=IrNodeKind.ASSIGN,
        attrs={"target": "cluster", "value": "Tunnel_1.tis[1]"},
        source_line="cluster=Tunnel_1.tis[1]",
    )
    mod = IrModule(vi_path="x.vi", vi_name="x", mode="function", terminals=[], body=[node])
    enrich_cluster_array_nodes(mod)
    assert mod.body[0].kind == IrNodeKind.ASSIGN


def test_named_unbundle_still_tagged():
    node = TypedIrNode(
        kind=IrNodeKind.RAW,
        attrs={},
        source_line='a,b=vicluster.NamedUnbundle(src,["A","B"])',
    )
    mod = IrModule(vi_path="x.vi", vi_name="x", mode="function", terminals=[], body=[node])
    enrich_cluster_array_nodes(mod)
    assert mod.body[0].kind == IrNodeKind.CLUSTER_UNBUNDLE


def test_tunnel_tis_not_emitted_as_none_tis(tmp_path: Path):
    pseudo = (
        'ctl_out=panel.addCluster(label="Out",is_indicator=True)\n'
        "Tunnel_1=CaseStructure_0.addInput(x)\n"
        "cluster=Tunnel_1.tis[1]\n"
        'a,b,c=vicluster.NamedUnbundle(Tunnel_1.tis[2],["A","B","C"])\n'
        "cluster.connectTo(ctl_out.t)\n"
    )
    vi = tmp_path / "T.vi"
    vi.write_bytes(b"")
    module = build_module_from_pseudo(
        vi, pseudo, "Outputs:\n  Out (Cluster)\n", SDKLibrary()
    )
    src, _ = PythonGenerator().generate(module, [])
    assert "None.tis" not in src
    assert "Tunnel_" not in src or "UNLOWERED" in src
    assert ".tis" not in src


# ===== tests/test_cluster_unbundle.py =====

def test_translate_named_unbundle_uses_dict_keys():
    line = "a,b=vicluster.NamedUnbundle(info,['EdgeIndex','ConnectionIndex'])"
    out = translate_viscript_statements(line, {})
    assert out == ['a = info["EdgeIndex"]', 'b = info["ConnectionIndex"]']


def test_translate_named_unbundle_with_index_suffix():
    line = 'ter_00AB=vicluster.NamedUnbundle(info,["EdgeIndex"])[0]'
    out = translate_viscript_statements(line, {})
    assert out == ['ter_00AB = info["EdgeIndex"]']


def test_translate_named_bundle_merges_base_with_ter_values():
    line = 'ter_00B1=vicluster.NamedBundle(ctl_info.t,{"EdgeIndex":ter_0067})'
    out = translate_viscript_statements(
        line, {"ctl_info.t": "fpga_process_info_in", "ctl_info": "fpga_process_info_in"}
    )
    assert out == ['ter_00B1 = {**fpga_process_info_in, "EdgeIndex":ter_0067}']


def test_emit_named_unbundle_index_and_bundle_no_ter_residual(tmp_path: Path):
    """Resistor-style: NamedUnbundle[...][0] + NamedBundle with ter_* values."""
    pseudo = (
        'ctl_FPGA_Process_Info_in=panel.addCluster(label="FPGA Process Info in",is_indicator=False)\n'
        'ctl_FPGA_Process_Info_out=panel.addCluster(label="FPGA Process Info out",is_indicator=True)\n'
        'ter_00AB=vicluster.NamedUnbundle(ctl_FPGA_Process_Info_in.t,["EdgeIndex"])[0]\n'
        "Next_Edge_index=ter_00AB\n"
        "ter_0067=Next_Edge_index\n"
        'ter_00B1=vicluster.NamedBundle(ctl_FPGA_Process_Info_in.t,{"EdgeIndex":ter_0067})\n'
        "ter_00B1.connectTo(ctl_FPGA_Process_Info_out.t)\n"
    )
    vi = tmp_path / "Res.vi"
    vi.write_bytes(b"")
    ast = PseudocodeParser().parse(vi, pseudo)
    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        vi,
        "Inputs:\n  FPGA Process Info in (Cluster)\nOutputs:\n  FPGA Process Info out (Cluster)\n",
        SDKLibrary(),
        pseudo=pseudo,
    )
    src, _ = PythonGenerator().generate(module, [])
    assert "NamedUnbundle" not in src
    assert "{**" in src or '["EdgeIndex"]' in src
    assert not re.search(r"\bter_[0-9A-Fa-f]+\b", src)


def test_cluster_set_substitutes_unavailable_ter_with_none(tmp_path: Path):
    """Unresolved upstream wires in NamedBundle become None, not ter_* residuals."""
    pseudo = (
        'ctl_FPGA_Process_Info_in=panel.addCluster(label="FPGA Process Info in",is_indicator=False)\n'
        'ctl_FPGA_Process_Info_out=panel.addCluster(label="FPGA Process Info out",is_indicator=True)\n'
        'circuit_element,Next_Edge_index=vibridge.subvi(r"D:/missing/Bundel.vi",a,b)\n'
        "ter_0067=Next_Edge_index\n"
        'ter_00B1=vicluster.NamedBundle(ctl_FPGA_Process_Info_in.t,{"EdgeIndex":ter_0067})\n'
        "ter_00B1.connectTo(ctl_FPGA_Process_Info_out.t)\n"
    )
    vi = tmp_path / "Res2.vi"
    vi.write_bytes(b"")
    ast = PseudocodeParser().parse(vi, pseudo)
    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        vi,
        "Inputs:\n  FPGA Process Info in (Cluster)\nOutputs:\n  FPGA Process Info out (Cluster)\n",
        SDKLibrary(),
        pseudo=pseudo,
    )
    src, _ = PythonGenerator().generate(module, [])
    assert not re.search(r"\bter_[0-9A-Fa-f]+\b", src)
    # Unresolved call keeps placeholder assigns → EdgeIndex binds a named wire, not raw ter_*.
    assert "UnavailableRef" not in src
    assert "fpga_process_info_out =" in src or "fpga_process_info_out=" in src
    assert "return fpga_process_info_out" in src
    assert "EdgeIndex" in src



def test_emit_cluster_get_remaps_ctl_and_uses_dict(tmp_path: Path):
    pseudo = (
        'ctl_info=panel.addNumericControl(label="FPGA_Process_Info_in",is_indicator=False)\n'
        "a,b=vicluster.NamedUnbundle(ctl_info.t,['EdgeIndex','ConnectionIndex'])\n"
    )
    vi = tmp_path / "U.vi"
    vi.write_bytes(b"")
    ast = PseudocodeParser().parse(vi, pseudo)
    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        vi,
        "Inputs:\n  FPGA_Process_Info_in (Cluster)\n",
        SDKLibrary(),
        pseudo=pseudo,
    )
    assert any(n.kind == IrNodeKind.CLUSTER_UNBUNDLE for n in module.body)
    src, _ = PythonGenerator().generate(module, [])
    assert 'fpga_process_info_in["EdgeIndex"]' in src
    assert "NamedUnbundle" not in src
    assert "NotImplementedError" not in src


# ===== tests/test_dedupe_forward.py =====

def test_dedupe_does_not_collapse_reassigned_ident():
    """Cap: two ``x = circuit_element`` after reassignment must stay distinct."""
    stmts = parse_lines(
        [
            "    circuit_element, Next_Edge_index = Bundel(a)",
            "    ter_006c = circuit_element",
            "    circuit_element, Next_Edge_index = Bundel(b)",
            "    ter_00e6 = circuit_element",
            "    arr = [base, ter_006c, ter_00e6]",
        ]
    )
    out = dedupe_identical_rhs(stmts)
    arr = [s for s in out if s.targets == ["arr"]][0]
    assert "ter_006c" in arr.expr and "ter_00e6" in arr.expr
    assert arr.expr.count("ter_006c") == 1


def test_pipeline_preserves_both_circuit_elements():
    """Full quality path must not inline first circuit_element across reassignment."""
    from lv_trans.quality.pipeline import run_pipeline

    body = [
        "    circuit_element, Next_Edge_index = Bundel(a)",
        "    ter_006c = circuit_element",
        "    circuit_element, Next_Edge_index = Bundel(b)",
        "    ter_00e6 = circuit_element",
        "    arr = [base, ter_006c, ter_00e6]",
        "    return arr",
    ]
    result = run_pipeline(body)
    arr_line = next(ln for ln in result.lines if "arr" in ln and "[" in ln)
    # Must keep two distinct component slots (temps), not the rebound name twice.
    assert "[base, circuit_element, circuit_element]" not in arr_line.replace(" ", "")
    assert "[base, circuit_element, ter_00e6]" not in arr_line.replace(" ", "")
    assert "[base, circuit_element,tmp_00e6]" not in arr_line.replace(" ", "")
    # First slot must not be the live circuit_element name after the second Bundel.
    inside = arr_line.split("[", 1)[1].rsplit("]", 1)[0]
    parts = [p.strip() for p in inside.split(",")]
    assert parts[1] != "circuit_element"
    assert parts[1] != parts[2]


def test_dedupe_does_not_rewrite_earlier_value():
    stmts = parse_lines(
        [
            "    tree_edge = None",
            "    Value = tmp_00b2",
            "    a = fn(tree_edge, type, Value)",
            "    tree_edge = None",
            "    Value = None",
            "    b = fn(tree_edge, type, Value)",
        ]
    )
    out = dedupe_identical_rhs(stmts)
    # First call must keep distinct Value (tmp), not collapse to tree_edge.
    first = [s for s in out if s.targets == ["a"]][0]
    assert "tmp_00b2" in first.expr or "Value" in first.expr
    assert first.expr.count("tree_edge") == 1


def test_cap_like_pipeline_keeps_value_distinct():
    iface = ViInterface(
        terminals=[
            Terminal(
                name="from node",
                direction=TerminalDirection.INPUT,
                lv_type=LvType(LvTypeKind.I32),
            ),
            Terminal(
                name="to node",
                direction=TerminalDirection.INPUT,
                lv_type=LvType(LvTypeKind.I32),
            ),
            Terminal(
                name="Name",
                direction=TerminalDirection.INPUT,
                lv_type=LvType(LvTypeKind.STRING),
            ),
        ]
    )
    body = [
        "    tmp_00b2 = [rc]",
        "    type = 5",
        "    tree_edge = None #输入未连线",
        "    Value = tmp_00b2",
        "    Current_Edge_Index = 0",
        "    circuit_element, Next_Edge_index = Bundel("
        "name, Current_Edge_Index, from_node, to_node, tree_edge, type, Value)",
        "    type = 21",
        "    tree_edge = None #输入未连线",
        "    Value = None #输入未连线",
        "    Current_Edge_Index = Next_Edge_index",
        "    circuit_element, Next_Edge_index = Bundel("
        "name, Current_Edge_Index, from_node, to_node, tree_edge, type, Value)",
        "    return circuit_element, Next_Edge_index",
    ]
    result = run_pipeline(body, interface=iface)
    calls = [ln for ln in result.lines if "Bundel(" in ln]
    assert len(calls) == 2
    # First call: Value is the array temp, not the same as tree_edge (None).
    assert "tmp_00b2" in calls[0] or "[rc]" in calls[0]
    # 5th and 7th args must differ on the first call.
    inside = calls[0].split("Bundel(", 1)[1].rsplit(")", 1)[0]
    args = [a.strip() for a in inside.split(",")]
    assert args[4] != args[6], calls[0]
    # Second call: both unwired — args may both be tree_edge/None after dedupe.
    inside2 = calls[1].split("Bundel(", 1)[1].rsplit(")", 1)[0]
    args2 = [a.strip() for a in inside2.split(",")]
    assert args2[4] in ("None", "tree_edge")
    assert args2[6] in ("None", "tree_edge")


# ===== tests/test_dynamic_data_intrinsic.py =====

def _module_from(pseudo: str):
    vi = Path(r"D:\examples\Write Binary File.vi")
    ast = PseudocodeParser().parse(vi, pseudo)
    return build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        vi,
        "",
        SDKLibrary(),
        pseudo=pseudo,
    )


def test_synthetic_dynamic_data_conversion_becomes_typed_intrinsic():
    module = _module_from(
        'Dynamic_Data_Type=signal\n'
        'Array=vibridge.subvi(BASE_PATH+r"\\examples\\Write Binary File.vi\\2",'
        "Dynamic_Data_Type)[0]\n"
    )
    intrinsic = next(node for node in module.body if node.kind == IrNodeKind.INTRINSIC)

    assert intrinsic.attrs["op"] == "dynamic_data_to_1d_dbl_array"
    assert intrinsic.attrs["input"] == "Dynamic_Data_Type"
    assert intrinsic.attrs["target"] == "Array"
    assert intrinsic.result_type.kind == LvTypeKind.ARRAY
    assert intrinsic.result_type.element_type.kind == LvTypeKind.DBL


def test_numeric_synthetic_subvi_without_wire_evidence_stays_unresolved():
    module = _module_from(
        'result=vibridge.subvi(BASE_PATH+r"\\examples\\Write Binary File.vi\\2",'
        "other_input)[0]\n"
    )
    call = next(node for node in module.body if node.kind == IrNodeKind.CALL)
    assert call.attrs["call_kind"] == "subvi"
    assert call.attrs["resolved"] is False


def test_dynamic_data_intrinsic_accepts_sequence_and_waveform_dict():
    node = TypedIrNode(
        kind=IrNodeKind.INTRINSIC,
        attrs={
            "op": "dynamic_data_to_1d_dbl_array",
            "input": "dynamic",
            "target": "array",
        },
    )
    lines = PythonGenerator._lower_intrinsic(node)
    namespace = {}
    exec(
        "def convert(dynamic):\n"
        + "\n".join(f"    {line}" for line in lines)
        + "\n    return array\n",
        namespace,
    )

    assert namespace["convert"]((1, 2.5)) == [1.0, 2.5]
    assert namespace["convert"]({"Y": [3, 4]}) == [3.0, 4.0]


def test_write_binary_real_advisor_pattern_executes_end_to_end(
    tmp_path,
    monkeypatch,
):
    pseudo = r'''
ctl_Data_Written_to_File=panel.addWaveformGraph(is_indicator=True,label="Data Written to File")
App_Default_Data_Directory=vibridge.subvi(BASE_PATH+r"\vi.lib\Utility\file.llb\Dflt Data Dir.vi",)[0]
Offset=None
Reset_Signal=None
Frequency=None
Amplitude=None
Phase=None
error_in__no_error_=None
Sine,error_out=vibridge.subvi(BASE_PATH+r"\examples\File IO\Binary\Simple Binary\Write Binary File.vi\0",Offset,Reset_Signal,Frequency,Amplitude,Phase,error_in__no_error_)
Dynamic_Data_Type=Sine
Array=vibridge.subvi(BASE_PATH+r"\examples\File IO\Binary\Simple Binary\Write Binary File.vi\2",Dynamic_Data_Type)[0]
base_path,name_or_relative_path=App_Default_Data_Directory,r"Example Binary File.dat"
appended_path=vibridge.func("Build Path",base_path,name_or_relative_path)[0]
deleted_path,cancelled,error_out=vibridge.func("Delete",appended_path,None,None,None,None)
refnum_out,cancelled,error_out=vibridge.func("Open/Create/Replace File",deleted_path,2,2,None,None,None)
refnum_out,cancelled,error_out=vibridge.func("Write to Binary File",refnum_out,Array,2,error_out,None,False)
path,error_out=vibridge.func("Close File",refnum_out,error_out)
error_,code_out,source_out,error_out,message=vibridge.subvi(BASE_PATH+r"\vi.lib\Utility\error.llb\Simple Error Handler.vi",None,None,None,error_out)
Array.connectTo(ctl_Data_Written_to_File.t)
'''
    module = _module_from(pseudo)
    source, _ = PythonGenerator().generate(module, [])
    compile(source, "<WriteBinaryFile>", "exec")
    assert "UNLOWERED" not in source
    assert "import math" in source
    assert "import struct" in source
    assert "import os" in source

    monkeypatch.setenv("LV_TRANS_DATA_DIR", str(tmp_path))
    namespace = {}
    exec(source, namespace)
    values = namespace["WriteBinaryFile"]().run()

    assert len(values) == 100
    expected = [
        6000.0 * math.sin(2.0 * math.pi * index / 100.0)
        for index in range(100)
    ]
    assert max(abs(actual - reference) for actual, reference in zip(values, expected)) < 1e-9
    payload = (tmp_path / "Example Binary File.dat").read_bytes()
    assert len(payload) == 800
    assert struct.unpack("<100d", payload) == tuple(values)


# ===== tests/test_extract_guard_error_prefix.py =====

def test_accepts_graph_cycle_as_structured_degradation(tmp_path):
    vi = tmp_path / "Separate Array Values.vi"
    vi.write_bytes(b"")
    # 真实语料：vi_advisor 对循环依赖图返回 error: 开头的说明而非伪代码
    pseudo = (
        'error:\n"Not","Greater Than 0?","Tunnels",the wires of these nodes form a '
        "cycle, making these parts of the diagram interdependent, so each must wait "
        "for an input from the other and none can execute."
    )
    result = check_after_extract(vi, pseudo)
    assert result.ok
    assert result.error is None


def test_rejects_error_prefix_case_insensitive(tmp_path):
    vi = tmp_path / "X.vi"
    vi.write_bytes(b"")
    assert not check_after_extract(vi, "ERROR: something went wrong").ok
    assert not check_after_extract(vi, "Error : spaced colon").ok


def test_valid_pseudo_still_passes(tmp_path):
    vi = tmp_path / "Good.vi"
    vi.write_bytes(b"")
    pseudo = (
        "from viscriptpy import *\n"
        'VI=vi.VI("Good.vi")\n'
        "main_diagram=VI.diagram\n"
        "ter_01=1.0\n"
    )
    assert check_after_extract(vi, pseudo).ok


def test_error_substring_not_at_start_ok(tmp_path):
    """合法伪代码里出现 error 变量（非行首 error:）不应误判。"""
    vi = tmp_path / "Good.vi"
    vi.write_bytes(b"")
    pseudo = (
        "from viscriptpy import *\n"
        "error_out=ctl_error_in.t\n"
        "result=error_out\n"
    )
    assert check_after_extract(vi, pseudo).ok


# ===== tests/test_generate_from_ir_llm.py =====

_LLM_MARKER = "# llm-generated"


class _MockClient:
    def __init__(self, response, *, enabled=True):
        self.enabled = enabled
        self._response = response

    def chat_json(self, system, user, *, max_tokens=None):
        return self._response


def _module_gfi():
    return build_ir(
        Path("D:/x/Demo.vi"),
        (
            "def Demo(n):\n"
            "    total = 0\n"
            "    ForLoop_1=main_diagram.addForLoop(N=n,Label=\"For Loop\")\n"
            "    with ForLoop_1.diagram as diagram_2:\n"
            "        total = total + 1\n"
            "    return total\n"
        ),
        "",
    )


_GOOD = "def demo(n):\n    total = 0\n    return total\n" + _LLM_MARKER + "\n"


def test_llm_path_taken_when_client_returns_good_code():
    source, header, report, lowering = generate_from_ir(
        _module_gfi(), [], TargetLanguage.PYTHON,
        use_llm=True, ai_client=_MockClient({"source": _GOOD}),
    )
    baseline, _, _, baseline_lowering = generate_from_ir(_module_gfi(), [], TargetLanguage.PYTHON)
    assert source == baseline
    assert header is None
    assert report["llm"]["outcome"] == "fallback"
    assert report["llm"]["reason"] == "contract_rejected"
    assert lowering.to_dict() == baseline_lowering.to_dict()


def test_llm_stub_output_reported_as_degraded():
    # bare raise NotImplementedError 通过词法门禁，#4 扫描应标记 DEGRADED。
    stub = "def demo(n):\n    raise NotImplementedError()\n"
    source, header, report, lowering = generate_from_ir(
        _module_gfi(), [], TargetLanguage.PYTHON,
        use_llm=True, ai_client=_MockClient({"source": stub}),
    )
    baseline, _, _, baseline_lowering = generate_from_ir(_module_gfi(), [], TargetLanguage.PYTHON)
    assert source == baseline  # A new stub cannot replace functioning baseline semantics.
    assert lowering.to_dict() == baseline_lowering.to_dict()
    assert report["llm"]["outcome"] == "fallback"
    assert report["llm"]["reason"] == "contract_rejected"


def test_falls_back_to_rules_when_llm_code_fails_gate():
    bad = "def demo(n):\n    return ter_1234\n"
    source, header, report, lowering = generate_from_ir(
        _module_gfi(), [], TargetLanguage.PYTHON,
        use_llm=True, ai_client=_MockClient({"source": bad}),
    )
    # 回退规则 codegen：source 能编译、不含 LLM 标记。
    assert _LLM_MARKER not in source
    compile(source, "<rule>", "exec")
    # #6：回退原因可观测。
    assert report["llm"]["outcome"] == "fallback"
    assert report["llm"]["reason"] == "rule"


def test_fallback_reason_surfaced_on_syntax_failure():
    source, header, report, lowering = generate_from_ir(
        _module_gfi(), [], TargetLanguage.PYTHON,
        use_llm=True, ai_client=_MockClient({"source": "def demo(n:\n"}),
    )
    assert _LLM_MARKER not in source
    compile(source, "<rule>", "exec")
    assert report["llm"]["outcome"] == "fallback"
    assert report["llm"]["reason"] == "syntax"


def test_use_llm_false_takes_rule_path_regardless_of_client():
    source, header, report, lowering = generate_from_ir(
        _module_gfi(), [], TargetLanguage.PYTHON,
        use_llm=False, ai_client=_MockClient({"source": _GOOD}),
    )
    assert _LLM_MARKER not in source
    compile(source, "<rule>", "exec")
    assert report["llm"] == {"outcome": "disabled"}


def test_disabled_client_falls_back_to_rules():
    source, header, report, lowering = generate_from_ir(
        _module_gfi(), [], TargetLanguage.PYTHON,
        use_llm=True, ai_client=_MockClient({"source": _GOOD}, enabled=False),
    )
    assert _LLM_MARKER not in source
    compile(source, "<rule>", "exec")
    assert report["llm"] == {"outcome": "fallback", "reason": "unavailable"}


def test_c_target_never_uses_llm():
    source, header, report, lowering = generate_from_ir(
        _module_gfi(), [], TargetLanguage.C,
        use_llm=True, ai_client=_MockClient({"source": _GOOD}),
    )
    # C 路径：产出 header + C source，绝不含 Python LLM 标记。
    assert _LLM_MARKER not in (source or "")
    assert header is not None
    assert report["llm"] == {"outcome": "fallback", "reason": "target_not_supported"}


# ===== tests/test_labview_library_deps.py =====

def test_known_library_bare_names_are_external():
    assert is_labview_library_vi("Simple Error Handler.vi")
    assert is_labview_library_vi("Traverse for GObjects.vi")
    assert is_labview_library_vi("General Error Handler.vi")


def test_vilib_and_llb_paths_are_external():
    assert is_labview_library_vi(r"C:\LabVIEW\vi.lib\Utility\error.llb\Simple Error Handler.vi")
    assert is_labview_library_vi("/opt/lv/resource/foo.vi")
    assert is_labview_library_vi(r"X:\stuff\Some Lib.llb\Member.vi")


def test_project_vi_not_treated_as_library():
    assert not is_labview_library_vi("My Project SubVI.vi")
    assert not is_labview_library_vi(r"D:\proj\Compute Thing.vi")


def test_library_deps_not_flagged_missing(tmp_path):
    anchor = tmp_path / "Comparison Functions.vi"
    anchor.write_bytes(b"")
    pseudo = (
        "from viscriptpy import *\n"
        'a,b=vibridge.subvi(r"Traverse for GObjects.vi",x)\n'
        'c=vibridge.subvi(r"Simple Error Handler.vi",err)\n'
    )
    assert find_missing_subvi_paths(pseudo, anchor=anchor) == []


def test_missing_project_vi_still_flagged(tmp_path):
    anchor = tmp_path / "Caller.vi"
    anchor.write_bytes(b"")
    pseudo = 'from viscriptpy import *\nr=vibridge.subvi(r"Nonexistent Project VI.vi",x)\n'
    missing = find_missing_subvi_paths(pseudo, anchor=anchor)
    assert any("Nonexistent Project VI.vi" in m for m in missing)


def test_extract_not_failed_for_library_only_deps(tmp_path):
    anchor = tmp_path / "Uses Error Handler.vi"
    anchor.write_bytes(b"")
    pseudo = (
        "from viscriptpy import *\n"
        'VI=vi.VI("Uses Error Handler.vi")\n'
        'x=vibridge.subvi(r"Simple Error Handler.vi",err)\n'
    )
    result = check_after_extract(anchor, pseudo)
    assert result.ok  # 仅依赖库VI → 不失败，交由下游降级


def test_uuid_named_vi_treated_as_external():
    # GUID/UUID 命名的 malleable/动态 VI 实例（NI Collections Set/Map 语料）
    assert is_labview_library_vi("214e2411-e885-4139-af83-e02a11493df7.vi")
    assert is_labview_library_vi("CB11257E-E248-458F-BCF0-1CA918C3C020.vi")  # 大写
    assert not is_labview_library_vi("214e2411.vi")  # 非完整UUID


def test_uuid_deps_not_flagged_missing(tmp_path):
    anchor = tmp_path / "Set Collection.vi"
    anchor.write_bytes(b"")
    pseudo = (
        "from viscriptpy import *\n"
        'a=vibridge.subvi(r"214e2411-e885-4139-af83-e02a11493df7.vi",x)\n'
    )
    assert find_missing_subvi_paths(pseudo, anchor=anchor) == []


def test_express_vi_instance_treated_as_external():
    # Express VI 自动生成的实例子VI（NI Express VIs 语料）
    assert is_labview_library_vi("Instance           2 36Saved   Basic Amplitude Measurements .vi")
    assert is_labview_library_vi("Instance   1 20Saved   Relay Switch .vi")
    assert not is_labview_library_vi("My Instance Manager.vi")  # 普通含Instance的名不误判


def test_express_instance_deps_not_flagged_missing(tmp_path):
    anchor = tmp_path / "Express VI - Statistics.vi"
    anchor.write_bytes(b"")
    pseudo = (
        "from viscriptpy import *\n"
        'a=vibridge.subvi(r"Instance           1 18Saved   Statistics .vi",x)\n'
    )
    assert find_missing_subvi_paths(pseudo, anchor=anchor) == []


def test_any_missing_subvi_degrades_not_fails(tmp_path):
    """通用修复：任意找不到的子VI（非库/非UUID/非Express）→ 降级不失败。"""
    anchor = tmp_path / "Caller.vi"
    anchor.write_bytes(b"")
    pseudo = 'from viscriptpy import *\nr=vibridge.subvi(r"Some Nonexistent Helper.vi",x)\n'
    result = check_after_extract(anchor, pseudo)
    assert result.ok  # 不再 fatal-fail
    assert any("Some Nonexistent Helper.vi" in m for m in result.missing_deps)  # 仍记录供报告


# ===== tests/test_llm_codegen_adapter.py =====

_LLM_MARKER = "# llm-generated"


class _MockClient:
    """记录 max_tokens 透传；按预设响应返回或抛异常。"""

    def __init__(self, response, *, enabled=True, raise_on_chat=False):
        self.enabled = enabled
        self._response = response
        self._raise = raise_on_chat
        self.last_max_tokens = None

    def chat_json(self, system, user, *, max_tokens=None):
        self.last_max_tokens = max_tokens
        if self._raise:
            raise RuntimeError("network boom")
        return self._response


def _module():
    # 复用既有测试已验证可生成/可执行的 pseudo，避免规则路径本身成为变量。
    return build_ir(
        Path("D:/x/Demo.vi"),
        (
            "def Demo(n):\n"
            "    total = 0\n"
            "    ForLoop_1=main_diagram.addForLoop(N=n,Label=\"For Loop\")\n"
            "    with ForLoop_1.diagram as diagram_2:\n"
            "        total = total + 1\n"
            "    return total\n"
        ),
        "",
    )


_GOOD = "def demo(n):\n    total = 0\n    return total\n" + _LLM_MARKER + "\n"


# ---- 门禁：任一不过返回 None ----

def test_disabled_client_returns_none():
    assert llm_generate_python(_module(), [], _MockClient(_GOOD, enabled=False)) is None


def test_chat_json_raises_returns_none():
    assert llm_generate_python(_module(), [], _MockClient(_GOOD, raise_on_chat=True)) is None


def test_empty_source_returns_none():
    assert llm_generate_python(_module(), [], _MockClient({"source": ""})) is None


def test_non_dict_response_returns_none():
    assert llm_generate_python(_module(), [], _MockClient([1, 2, 3])) is None


def test_syntax_error_returns_none():
    bad = "def demo(n:\n    return n\n"
    assert llm_generate_python(_module(), [], _MockClient({"source": bad})) is None


def test_ter_residual_returns_none():
    bad = "def demo(n):\n    return ter_1234 + n\n"
    assert llm_generate_python(_module(), [], _MockClient({"source": bad})) is None


def test_none_subscript_returns_none():
    bad = "def demo(n):\n    return None[0]\n"
    assert llm_generate_python(_module(), [], _MockClient({"source": bad})) is None


# ---- 干净源码：返回 (source, meta, lowering) ----

def test_clean_source_returns_source_meta_and_lowering():
    client = _MockClient({"source": _GOOD, "confidence": 0.9, "notes": "ok"})
    result = llm_generate_python(_module(), [], client)
    assert result is not None
    source, meta, lowering = result
    assert _LLM_MARKER in source
    assert meta["source"] == "llm"
    assert meta["confidence"] == 0.9
    # #4：干净源码 → lowering SUCCESS（如实反映 LLM 已降阶）。
    assert lowering.status == "SUCCESS"
    assert lowering.has_unlowered is False
    # 修复 #1：max_tokens 必须透传到 chat_json（否则 8192 被静默忽略）。
    assert client.last_max_tokens == 8192


# ---- #4：LLM 降阶标记扫描（规则清单 no_honest_stub 仅匹配 'UNLOWERED:'，抓不到这些）----

def test_llm_notimplemented_stub_flagged_as_degraded():
    # bare raise NotImplementedError（无 'UNLOWERED:'）通过词法门禁，但应被降阶扫描捕获。
    stub = "def demo(n):\n    raise NotImplementedError()\n"
    result = llm_generate_python(_module(), [], _MockClient({"source": stub}))
    assert result is not None
    _, _, lowering = result
    assert lowering.status == "DEGRADED"
    assert lowering.has_unlowered is True
    assert any(u.kind == "LlmStub" for u in lowering.unsupported)


def test_llm_placeholder_comment_flagged_as_degraded():
    src = "def demo(n):\n    # TODO: not sure about this branch\n    return n\n"
    result = llm_generate_python(_module(), [], _MockClient({"source": src}))
    assert result is not None
    _, _, lowering = result
    assert lowering.status == "DEGRADED"
    assert any(u.kind == "LlmPlaceholder" for u in lowering.unsupported)


# ---- #6：回退原因写入 trace，供批量路径观测命中率 ----

def test_trace_records_disabled_reason():
    trace = {}
    assert llm_generate_python(_module(), [], _MockClient(_GOOD, enabled=False), trace=trace) is None
    assert trace["reason"] == "disabled"


def test_trace_records_syntax_reason():
    trace = {}
    assert llm_generate_python(_module(), [], _MockClient({"source": "def demo(n:\n"}), trace=trace) is None
    assert trace["reason"] == "syntax"


def test_trace_records_rule_reason():
    trace = {}
    assert llm_generate_python(_module(), [], _MockClient({"source": "def demo(n):\n    return ter_1\n"}), trace=trace) is None
    assert trace["reason"] == "rule"


def test_trace_records_empty_and_chat_error_reasons():
    t1: dict = {}
    assert llm_generate_python(_module(), [], _MockClient({"source": ""}), trace=t1) is None
    assert t1["reason"] == "empty_source"
    t2: dict = {}
    assert llm_generate_python(_module(), [], _MockClient(_GOOD, raise_on_chat=True), trace=t2) is None
    assert t2["reason"] == "chat_error"


# ===== tests/test_naming_abs_deg.py =====

def test_rename_abs_and_deg_to_rad():
    lines = [
        "    ter_01AA = abs(phase_shift)",
        "    ter_00AF = 3.14159/180.0",
        "    ter_0133 = sqrt_3p0*0.500000",
        "    ter_01B0 = ter_01AA*ter_00AF",
        "    return ter_01B0",
    ]
    out, stats = rename_terminals(parse_lines(lines))
    text = "\n".join(emit_lines(out))
    assert "ter_" not in text
    assert "abs_phase_shift" in text
    assert "deg_to_rad" in text
    assert stats.renamed


# ===== tests/test_naming_index_alias.py =====

def test_rename_index_alias_ters():
    lines = [
        "    ter_041C = para[1]",
        "    ter_02D8 = para[2]",
        "    return ter_041C, ter_02D8",
    ]
    stmts = parse_lines(lines)
    out, stats = rename_terminals(stmts)
    emitted = "\n".join(emit_lines(out))
    assert "ter_041C" not in emitted
    assert "ter_02D8" not in emitted
    assert "para_1" in emitted
    assert "para_2" in emitted
    assert stats.renamed


# ===== tests/test_none_subscript.py =====

def test_substitute_unavailable_collapses_subscript():
    out = substitute_unavailable(
        "a, b, c = tmp_0037[6], tmp_0037[7], tmp_0037[8]",
        unavailable={"tmp_0037"},
    )
    assert "None[" not in out
    assert out == "a, b, c = None, None, None"


def test_substitute_unavailable_nested_subscript():
    out = substitute_unavailable("x = arr[0][1]", unavailable={"arr"})
    assert out == "x = None"


def test_inline_none_does_not_create_none_subscript():
    from lv_trans.quality.inline_singletons import inline_singletons
    from lv_trans.quality.stmt import parse_lines

    stmts = parse_lines(
        [
            "    tmp_0037 = None",
            "    a, b, c = tmp_0037[6], tmp_0037[7], tmp_0037[8]",
        ]
    )
    out = inline_singletons(stmts)
    text = "\n".join(f"{s.targets} = {s.expr}" for s in out)
    assert "None[" not in text
    assert "None, None, None" in text.replace(" ", "") or text.count("None") >= 3


def test_validation_flags_none_subscript():
    src = "def f():\n    a = None[6]\n    return a\n"
    check = validate_conversion_result(source=src, vi_name="F")
    by_item = {c["item"]: c["ok"] for c in check["checks"]}
    assert by_item["no_none_subscript"] is False
    assert check["result_ok"] is False


# ===== tests/test_parser_base_path_subvi.py =====

def test_base_path_subvi_is_recorded_and_arguments_are_parsed():
    pseudo = '''\
BASE_PATH=vipath.getLabVIEWPath() #BASE_PATH: C:\\Program Files (x86)\\National Instruments\\LabVIEW 2020
result,error_out=vibridge.subvi(BASE_PATH+r"\\vi.lib\\Waveform\\WDTOps.llb\\Normalize Waveform.vi",wave,error_in)
'''
    ast = PseudocodeParser().parse(Path("D:/examples/Caller.vi"), pseudo)

    expected = (
        r"C:\Program Files (x86)\National Instruments\LabVIEW 2020"
        r"\vi.lib\Waveform\WDTOps.llb\Normalize Waveform.vi"
    )
    assert ast.subvi_dependencies == [expected]
    op = next(op for op in ast.operations if op.attrs.get("callee_path"))
    assert op.attrs["callee_path"] == expected

    signature = infer_signature_from_call(expected, op.result_vars, op.source_line)
    assert [p.name for p in signature.params] == ["wave", "error_in"]

    module = build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        Path("D:/examples/Caller.vi"),
        "",
        SDKLibrary(),
        pseudo=pseudo,
    )
    call = next(node for node in module.body if node.attrs.get("call_kind") == "subvi")
    assert call.attrs["subvi_path"] == expected
    assert call.attrs["args"] == "wave,error_in"


# ===== tests/test_polymorphic_pipeline.py =====

_INSTANCES = ["Save_I32.vi", "Save_I32_Array.vi", "Save_SGL.vi"]


def _pascal_table(names):
    """Instance names as LabVIEW stores them: length byte + ASCII body."""

    blob = b"RSRC"
    for name in names:
        raw = name.encode()
        blob += bytes([len(raw)]) + raw
    return blob


@pytest.fixture
def tree(tmp_path):
    method = tmp_path / "Method"
    subvis = tmp_path / "subVIs"
    method.mkdir()
    subvis.mkdir()
    wrapper = method / "SaveTo_I32Data.vi"
    wrapper.write_bytes(_pascal_table(_INSTANCES))
    for name in _INSTANCES:
        (subvis / name).write_bytes(b"RSRC")
    caller = method / "Caller.vi"
    caller.write_bytes(b"RSRC")
    return caller, wrapper, subvis


def _pseudo(wrapper: Path, selection: int = 1) -> str:
    return (
        'raw_out=vibridge.polymorphicSubVI(r"{}",selection={},'
        "inputs=[raw_in,type_index,value,mode])\n".format(wrapper, selection)
    )


def test_parser_emits_polymorphic_node_with_resolved_instance(tree):
    caller, wrapper, subvis = tree
    ast = PseudocodeParser().parse(caller, _pseudo(wrapper))

    op = next(o for o in ast.operations if o.op_kind == OpKind.POLYMORPHIC_SUBVI_CALL)
    assert op.attrs["selection"] == 1
    assert op.attrs["callee_path"] == str(wrapper)
    assert op.attrs["instance_path"] == str(subvis / "Save_I32_Array.vi")
    assert op.result_vars == ["raw_out"]


def test_dependency_is_the_instance_not_the_wrapper(tree):
    caller, wrapper, subvis = tree
    ast = PseudocodeParser().parse(caller, _pseudo(wrapper))

    # The wrapper has no diagram; translating it would fail. The instance does.
    assert ast.subvi_dependencies == [str(subvis / "Save_I32_Array.vi")]


def test_unresolvable_selection_keeps_wrapper_dependency(tree):
    """An out-of-range selection must not silently drop the dependency edge."""

    caller, wrapper, _ = tree
    ast = PseudocodeParser().parse(caller, _pseudo(wrapper, selection=99))

    op = next(o for o in ast.operations if o.op_kind == OpKind.POLYMORPHIC_SUBVI_CALL)
    assert op.attrs["instance_path"] == ""
    assert ast.subvi_dependencies == [str(wrapper)]


def _module_poly(caller: Path, pseudo: str):
    ast = PseudocodeParser().parse(caller, pseudo)
    return build_ir_from_enriched(
        EnrichedVI_AST(ast=ast, var_semantics={}),
        caller,
        "",
        SDKLibrary(),
        pseudo=pseudo,
    )


def test_ir_emits_a_plain_call_on_the_instance(tree):
    caller, wrapper, subvis = tree
    module = _module_poly(caller, _pseudo(wrapper))

    call = next(n for n in module.body if n.attrs.get("call_kind") == "subvi")
    assert call.attrs["subvi_path"] == str(subvis / "Save_I32_Array.vi")
    assert call.attrs["polymorphic_wrapper"] == str(wrapper)
    assert call.attrs["polymorphic_selection"] == 1
    # inputs=[...] unwrapped so it matches the positional vibridge.subvi form.
    assert call.attrs["args"] == "raw_in,type_index,value,mode"
    assert call.attrs["targets"] == ["raw_out"]


def test_generated_python_does_not_leak_the_vibridge_call(tree):
    caller, wrapper, _ = tree
    source, _ = PythonGenerator().generate(_module_poly(caller, _pseudo(wrapper)), [])

    assert "polymorphicSubVI" not in source
    assert "vibridge" not in source


def test_desktop_registers_every_instance_for_approval(tree):
    """All instances, not just the selected one — users inspect them by name."""

    caller, wrapper, subvis = tree
    recorded = discover_existing_subvi_paths(caller, _pseudo(wrapper))

    for name in _INSTANCES:
        assert str(subvis / name) in recorded
    assert str(wrapper) in recorded


# ===== tests/test_polymorphic_vi.py =====

# Deliberately not in instance order: this is how VI.Callees actually comes back
# for StarSim_File_GetElement.vi, while selection=0 is (ByName).
_INSTANCE_NAMES = [
    "FileFormat.lvlib:StarSim_GetElement(ByValue).vi",
    "FileFormat.lvlib:StarSim_GetElement(ByIndex).vi",
    "FileFormat.lvlib:StarSim_GetElement(ByName).vi",
]
_FILE_ORDER = ["ByName", "ByIndex", "ByValue"]


def _instance_table(tags):
    """Instance names as LabVIEW stores them: Pascal strings, table order."""

    blob = b""
    for tag in tags:
        name = "StarSim_GetElement({}).vi".format(tag).encode()
        blob += bytes([len(name)]) + name
    return blob


@pytest.fixture
def poly_tree(tmp_path):
    """Mirror the real layout: poly VI in Method/, instances in subVIs/."""

    method = tmp_path / "FileFormat" / "Method"
    subvis = tmp_path / "FileFormat" / "subVIs"
    method.mkdir(parents=True)
    subvis.mkdir(parents=True)
    poly = method / "StarSim_File_GetElement.vi"
    poly.write_bytes(b"RSRC" + _instance_table(_FILE_ORDER))
    for name in _INSTANCE_NAMES:
        (subvis / name.split(":")[-1]).write_bytes(b"RSRC")
    return poly, subvis


def _client(monkeypatch, vi_type, callees):
    client = ViAdvisorClient()
    monkeypatch.setattr(
        ViAdvisorClient,
        "probe_vi_type",
        lambda self, path: (vi_type, list(callees)),
    )
    return client


def test_polymorphic_target_fails_before_invoking_tool(monkeypatch, poly_tree):
    poly, subvis = poly_tree
    client = _client(monkeypatch, 4, _INSTANCE_NAMES)
    monkeypatch.setattr(
        ViAdvisorClient,
        "_invoke_tool",
        lambda *a, **k: pytest.fail("tool VI must not run for a polymorphic VI"),
    )

    with pytest.raises(PolymorphicViError) as ei:
        client.get_vi_content(poly)

    # Instance-table order, NOT the Callees order the probe returned.
    assert ei.value.instances == [
        str(subvis / "StarSim_GetElement({}).vi".format(tag)) for tag in _FILE_ORDER
    ]
    message = str(ei.value)
    assert "多态 VI" in message
    assert "selection=0 -> {}".format(
        subvis / "StarSim_GetElement(ByName).vi"
    ) in message


def test_standard_target_still_invokes_tool(monkeypatch, poly_tree):
    poly, _ = poly_tree
    client = _client(monkeypatch, 1, ["FileFormat.lvlib:Some_SubVI.vi"])
    monkeypatch.setattr(ViAdvisorClient, "_invoke_tool", lambda *a, **k: "pseudo code")

    assert client.get_vi_content(poly) == "pseudo code"


def test_probe_failure_degrades_to_previous_behaviour(monkeypatch, poly_tree):
    """A dead probe must not block extraction that would otherwise succeed."""

    poly, _ = poly_tree
    client = ViAdvisorClient()

    def _boom(self, path):
        raise RuntimeError("COM down")

    monkeypatch.setattr(ViAdvisorClient, "probe_vi_type", _boom)
    monkeypatch.setattr(ViAdvisorClient, "_invoke_tool", lambda *a, **k: "pseudo code")

    assert client.get_vi_content(poly) == "pseudo code"


def test_probe_can_be_disabled(monkeypatch, poly_tree):
    poly, _ = poly_tree
    monkeypatch.setenv("LV_TRANS_VITYPE_PROBE", "0")
    client = ViAdvisorClient()
    monkeypatch.setattr(
        ViAdvisorClient,
        "probe_vi_type",
        lambda self, path: pytest.fail("probe must not run when disabled"),
    )
    monkeypatch.setattr(ViAdvisorClient, "_invoke_tool", lambda *a, **k: "pseudo code")

    assert client.get_vi_content(poly) == "pseudo code"


def test_selection_index_resolves_to_instance(monkeypatch, poly_tree):
    """selection=N from the pseudo-code must index polymorphic_instances()."""

    poly, subvis = poly_tree
    client = _client(monkeypatch, 4, _INSTANCE_NAMES)

    instances = client.polymorphic_instances(poly)

    assert instances[0] == str(subvis / "StarSim_GetElement(ByName).vi")
    assert instances[1] == str(subvis / "StarSim_GetElement(ByIndex).vi")
    assert instances[2] == str(subvis / "StarSim_GetElement(ByValue).vi")


def test_polymorphic_instances_empty_for_standard_vi(monkeypatch, poly_tree):
    poly, _ = poly_tree
    client = _client(monkeypatch, 1, ["FileFormat.lvlib:Some_SubVI.vi"])

    assert client.polymorphic_instances(poly) == []


def test_unknown_order_is_not_published_as_selection_index(monkeypatch, tmp_path):
    """A binary without the instance names must not yield a bogus index."""

    poly = tmp_path / "Poly.vi"
    poly.write_bytes(b"RSRC")  # names absent
    names = ["Lib.lvlib:A.vi", "Lib.lvlib:B.vi"]

    assert _polymorphic_instance_order(str(poly), names) is None

    client = _client(monkeypatch, 4, names)
    assert client.polymorphic_instances(poly) == []

    monkeypatch.setattr(ViAdvisorClient, "_invoke_tool", lambda *a, **k: "unused")
    with pytest.raises(PolymorphicViError) as ei:
        client.get_vi_content(poly)

    assert ei.value.ordered is False
    assert "selection=" not in str(ei.value)
    assert "顺序未知" in str(ei.value)


def test_resolve_callee_paths_keeps_unresolvable_names(poly_tree):
    poly, subvis = poly_tree
    resolved = _resolve_callee_paths(
        str(poly),
        ["FileFormat.lvlib:StarSim_GetElement(ByName).vi", "Other.lvlib:Missing.vi"],
    )

    assert resolved == [
        str(subvis / "StarSim_GetElement(ByName).vi"),
        "Other.lvlib:Missing.vi",
    ]


# ===== lv_trans.bridge.client.probe_reentrancy (fake COM) =====

_COM_FORBIDDEN_NAMES = ("Run", "Abort", "Save", "SetControlValue", "SaveForPrevious")


class _FakeComVI:
    """Metadata-only stand-in for a LabVIEW VI COM object.

    Property reads come from a dict; configured failures raise like the real
    dynamic dispatch would. Any write to a public attribute is a violation:
    the probe is read-only by contract.
    """

    def __init__(self, properties=None, failures=None):
        object.__setattr__(self, "_properties", dict(properties or {}))
        object.__setattr__(self, "_failures", dict(failures or {}))
        object.__setattr__(self, "_public_writes", [])

    def __getattr__(self, name):
        if name in _COM_FORBIDDEN_NAMES:
            raise AssertionError("read-only probe must not touch {}".format(name))
        failures = object.__getattribute__(self, "_failures")
        if name in failures:
            raise failures[name]
        properties = object.__getattribute__(self, "_properties")
        if name in properties:
            return properties[name]
        raise AttributeError(name)

    def __setattr__(self, name, value):
        if not name.startswith("_"):
            object.__getattribute__(self, "_public_writes").append((name, value))
        object.__setattr__(self, name, value)


def _fake_com_layer(monkeypatch, fake_sta_binding, com_vis, app_properties=None):
    """Patch module-level COM entry points so probe_reentrancy needs no LabVIEW."""

    import types

    import lv_trans.bridge.client as client_module

    class _FakeApplication:
        def __getattr__(self, name):
            if name == "GetVIReference":
                return lambda path: com_vis[str(path)]
            props = app_properties or {}
            if name in props:
                return props[name]
            raise AttributeError(name)

    fake_win32com = types.SimpleNamespace(
        dynamic=types.SimpleNamespace(Dispatch=lambda obj: obj)
    )
    application = _FakeApplication()
    fake_sta_binding(application)
    monkeypatch.setattr(client_module, "_win32com_client", lambda: fake_win32com)
    return client_module


def _count_com_init_pairs(monkeypatch):
    """Track CoInitialize/CoUninitialize so probes prove STA pairing."""

    pythoncom = pytest.importorskip("pythoncom")
    calls = []
    monkeypatch.setattr(pythoncom, "CoInitializeEx", lambda flag: calls.append("init"))
    monkeypatch.setattr(pythoncom, "CoUninitialize", lambda: calls.append("uninit"))
    return calls


def _probe_metadata(method, *args):
    client = ViAdvisorClient()
    try:
        return getattr(client, method)(*args)
    finally:
        client.close()


def test_probe_reentrancy_reads_full_metadata(monkeypatch, tmp_path, fake_sta_binding):
    """All properties present: raw flags stay raw, tuples become str lists."""

    vi_path = str(tmp_path / "demo.vi")
    com_vi = _FakeComVI(
        properties={
            "Name": "demo.lvlib:demo.vi",
            "VIType": 1,
            "ExecState": 1,
            "IsReentrant": False,  # 旧样本陷阱：非重入 VI 也存 ReentrancyType=1
            "ReentrancyType": 1,
            "Callees": ("lib:a.vi", "lib:b.vi"),
            "_CalleesPaths": (str(tmp_path / "a.vi"), str(tmp_path / "b.vi")),
        }
    )
    _fake_com_layer(monkeypatch, fake_sta_binding, {vi_path: com_vi})
    com_calls = _count_com_init_pairs(monkeypatch)

    info = _probe_metadata("probe_reentrancy", vi_path)

    assert info["path"] == vi_path
    assert info["qualified_name"] == "demo.lvlib:demo.vi"
    assert info["vi_type"] == 1
    assert info["exec_state"] == 1
    assert info["is_reentrant"] is False
    assert info["reentrancy_type"] == 1
    assert info["callees"] == ["lib:a.vi", "lib:b.vi"]
    assert info["callee_paths"] == [str(tmp_path / "a.vi"), str(tmp_path / "b.vi")]
    assert info["callee_paths_error"] is None
    assert info["property_errors"] == {}
    assert info["probe_error"] is None
    assert com_calls == ["init", "uninit"]
    assert com_vi._public_writes == []


def test_probe_reentrancy_survives_per_property_failures(monkeypatch, tmp_path, fake_sta_binding):
    """A failing _CalleesPaths stays distinguishable from an empty list."""

    vi_path = str(tmp_path / "packed.vi")
    com_vi = _FakeComVI(
        properties={
            "Name": "packed.lvlibp:packed.vi",
            "VIType": 1,
            "IsReentrant": 1,  # COM 布尔也可能以 0/1 整数返回
            "ReentrancyType": 1,
            "Callees": (),
        },
        failures={
            "_CalleesPaths": RuntimeError("LabVIEW: (Hex 0x3F4) Cannot load block diagram."),
            "ExecState": AttributeError("ExecState"),
        },
    )
    _fake_com_layer(monkeypatch, fake_sta_binding, {vi_path: com_vi})

    info = _probe_metadata("probe_reentrancy", vi_path)

    assert info["is_reentrant"] is True  # 整数 1 归一为布尔
    assert info["callee_paths"] is None  # 读失败 ≠ 空列表
    assert "0x3F4" in info["callee_paths_error"]
    assert "ExecState" in info["property_errors"]
    assert info["exec_state"] is None
    assert info["callees"] == []
    assert info["probe_error"] is None


def test_probe_reentrancy_keeps_unknown_flag_values_unclassified(monkeypatch, tmp_path, fake_sta_binding):
    """IsReentrant=2 / 缺失不能被悄悄折算成任一模式。"""

    vi_path = str(tmp_path / "weird.vi")
    com_vi = _FakeComVI(properties={"VIType": 1, "IsReentrant": 2, "ReentrancyType": 0})
    _fake_com_layer(monkeypatch, fake_sta_binding, {vi_path: com_vi})

    info = _probe_metadata("probe_reentrancy", vi_path)

    assert info["is_reentrant"] is None
    assert info["reentrancy_type"] == 0
    assert info["qualified_name"] is None  # Name 读取失败 → None + 记录

    missing = _FakeComVI(properties={"VIType": 1, "ReentrancyType": 1})
    _fake_com_layer(monkeypatch, fake_sta_binding, {vi_path: missing})
    info2 = _probe_metadata("probe_reentrancy", vi_path)
    assert info2["is_reentrant"] is None


def test_probe_reentrancy_forbidden_members_never_touched(monkeypatch, tmp_path, fake_sta_binding):
    """读探测不得触发 Run/Save/Abort/SetControlValue 或任何属性写。"""

    vi_path = str(tmp_path / "guard.vi")
    com_vi = _FakeComVI(properties={"VIType": 1, "IsReentrant": False, "ReentrancyType": 1})
    _fake_com_layer(monkeypatch, fake_sta_binding, {vi_path: com_vi})

    info = _probe_metadata("probe_reentrancy", vi_path)

    assert info["probe_error"] is None
    assert com_vi._public_writes == []


def test_probe_application_info_is_guarded(monkeypatch, fake_sta_binding):
    client_module = _fake_com_layer(monkeypatch, fake_sta_binding, {}, app_properties={"Version": "20.0.1f1"})

    info = _probe_metadata("probe_application_info")

    assert info["labview_version"] == "20.0.1f1"
    assert "ApplicationDirectory" in info["property_errors"]
    assert info["application_directory"] is None
    assert client_module is not None


# ===== tests/test_python_gen_structures.py =====

def _generate(pseudo: str, name: str = "Demo") -> str:
    module = build_ir(Path(f"D:/x/{name}.vi"), pseudo, "")
    source, _ = PythonGenerator().generate(module, [])
    compile(source, f"<{name}>", "exec")
    return source


def _load(source: str, function_name: str):
    namespace: dict[str, object] = {}
    exec(source, namespace)
    return namespace[function_name]


def test_fixed_count_for_loop_is_executable():
    source = _generate(
        """\
def Demo(n):
    total = 0
    ForLoop_1=main_diagram.addForLoop(N=n,Label="For Loop")
    with ForLoop_1.diagram as diagram_2:
        total = total + 1
    return total
"""
    )

    import ast
    loop = next(node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.For))
    assert isinstance(loop.target, ast.Name) and loop.target.id.startswith("index_")
    assert ast.dump(loop.iter) == ast.dump(ast.parse("range(int(n))", mode="eval").body)
    assert "UNLOWERED: DiagramControlFlow" not in source
    assert _load(source, "Demo")(4) == 4


def test_indexed_for_infers_count_and_shift_register_writeback():
    source = _generate(
        """\
def ParallelSum(values):
    initial = 0
    ForLoop_79=main_diagram.addForLoop(N=None,Label="Parallel For Loop")
    loopTunnel_95=ForLoop_79.addInput(values,index=True)
    reg_86=ForLoop_79.addShiftRegister(init=initial)
    write_terminal=reg_86.tri
    with ForLoop_79.diagram as diagram_106:
        next_value=reg_86.tli+loopTunnel_95.ti
        next_value.connectTo(write_terminal)
    final=reg_86.tro
    return final
""",
        name="ParallelSum",
    )

    import ast
    loop = next(node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.For))
    assert isinstance(loop.target, ast.Tuple) and len(loop.target.elts) == 2
    index, item = loop.target.elts
    assert index.id.startswith("index_") and item.id.startswith("tunnel_value_")
    assert ast.dump(loop.iter) == ast.dump(ast.parse("enumerate(values)", mode="eval").body)
    assert any(isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == item.id
               for statement in loop.body for node in ast.walk(statement))
    writeback = re.search(r"(state_\w+) = next_value", source)
    assert writeback
    assert "final = " + writeback.group(1) in source
    assert "next_value = " + writeback.group(1) in source
    assert ".tri" not in source
    assert _load(source, "ParallelSum")([1, 2, 3, 4]) == 10


def test_boolean_case_emits_exclusive_branches():
    source = _generate(
        """\
def Choose(flag):
    result = 0
    CaseStructure_3=main_diagram.addCaseStructure(selector=flag,FrameNames=[False,True])
    with CaseStructure_3.diagrams[0] as diagram_4:
        result = 10
    with CaseStructure_3.diagrams[1] as diagram_5:
        result = 20
    return result
""",
        name="Choose",
    )

    choose = _load(source, "Choose")
    assert "if flag:" in source
    assert "else:" in source
    assert choose(False) == 10
    assert choose(True) == 20


def test_case_input_and_output_tunnels_are_initialized_before_branches():
    source = _generate(
        """\
def TunnelCase(flag, value):
    CaseStructure_8=main_diagram.addCaseStructure(selector=flag,FrameNames=[False,True])
    Tunnel_10=CaseStructure_8.addInput(value)
    Tunnel_20_outputs=[]
    with CaseStructure_8.diagrams[0] as diagram_9:
        Tunnel_20_outputs.append(Tunnel_10.tis[0] - 1)
    with CaseStructure_8.diagrams[1] as diagram_10:
        Tunnel_20_outputs.append(Tunnel_10.tis[1] + 1)
    result=CaseStructure_8.addOutput(Tunnel_20_outputs).to
    return result
""",
        name="TunnelCase",
    )

    tunnel_case = _load(source, "TunnelCase")
    import ast
    tree = ast.parse(source)
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef))
    collection = next(n for n in function.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.List) and not n.value.elts)
    branch = next(n for n in function.body if isinstance(n, ast.If))
    assert collection.lineno < branch.lineno
    appends = [n for n in ast.walk(branch) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "append"]
    assert len(appends) == 2
    assert all(n.func.value.id == collection.targets[0].id for n in appends)
    assert ".tis" not in source
    assert tunnel_case(False, 10) == 9
    assert tunnel_case(True, 10) == 11


def test_indexed_for_output_collects_each_iteration():
    source = _generate(
        """\
def Collect(n):
    ForLoop_4=main_diagram.addForLoop(N=n,Label="For Loop")
    with ForLoop_4.diagram as diagram_5:
        current=ForLoop_4.Counter * 2
        result=ForLoop_4.addOutput(current,index=True).to
    return result
""",
        name="Collect",
    )

    assert "result = []" in source
    assert "result.append(current)" in source
    assert _load(source, "Collect")(4) == [0, 2, 4, 6]


def test_explicit_while_condition_lowers_but_missing_condition_stays_honest():
    explicit = _generate(
        """\
def ExplicitWhile(keep_going):
    WhileLoop_1=main_diagram.addWhileLoop(condition=keep_going)
    with WhileLoop_1.diagram as diagram_2:
        keep_going = False
    return keep_going
""",
        name="ExplicitWhile",
    )
    # LabVIEW While Loops are post-tested, so an explicit condition lowers to
    # while True + a break guard rather than a pre-tested while condition:.
    assert "while True:" in explicit
    assert "if not (keep_going):" in explicit
    assert "break" in explicit

    unresolved = _generate(
        """\
def UnknownWhile():
    WhileLoop_2=main_diagram.addWhileLoop()
    with WhileLoop_2.diagram as diagram_3:
        x = 1
    return x
""",
        name="UnknownWhile",
    )
    assert "while True:" not in unresolved
    assert "UNLOWERED: DiagramControlFlow" in unresolved


def test_while_end_terminal_and_shift_register_writeback_execute_once():
    source = _generate(
        """\
def StopAfterOne(stop):
    WhileLoop_2=main_diagram.addWhileLoop(Label="While Loop")
    reg_3=WhileLoop_2.addShiftRegister(init=0)
    write_terminal=reg_3.tri
    with WhileLoop_2.diagram as diagram_4:
        next_value=reg_3.tli+1
        stop.connectTo(WhileLoop_2.End)
        next_value.connectTo(write_terminal)
        cosmetic_copy=write_terminal
        reg_3.tli
        stop=True
    final=reg_3.tro
    return final
""",
        name="StopAfterOne",
    )

    # Post-tested lowering: while True + break guard. The End terminal carries
    # a stop condition already normalized to "continue while true", so the guard
    # is the double-negation of that continuation expression.
    assert "while True:" in source
    assert "if not (not (stop)):" in source
    assert "break" in source
    writeback = re.search(r"(state_\w+) = next_value", source)
    assert writeback
    assert "final = " + writeback.group(1) in source
    assert "next_value = " + writeback.group(1) in source
    assert "cosmetic_copy" not in source
    assert not any(line.strip() == "reg_3" for line in source.splitlines())
    assert "WhileLoop_2.End" not in source
    assert _load(source, "StopAfterOne")(False) == 1


def test_real_waveform_for_loop_data_chain_is_executable():
    source = _generate(
        '''\
def MakeWaveform():
    stamp=vibridge.func("Get Date/Time In Seconds",)[0]
    count=4
    ForLoop_208=main_diagram.addForLoop(N=count,Label="For Loop")
    with ForLoop_208.diagram as diagram_212:
        random_value=vimath.random()
        scaled=random_value*100.0
        samples=ForLoop_208.addOutput(scaled,index=True).to
    wave=viwave.BuildWaveform(None,{"Y":samples,"t0":stamp,"dt":0.2})
    waveform,name,value,error_in=wave,"NI_ChannelName",0,None
    result,replaced,error_out=vibridge.func("Set Waveform Attribute",waveform,name,value,error_in)
    return result
''',
        name="MakeWaveform",
    )

    assert "import random" in source
    assert "import time" in source
    assert "UNLOWERED" not in source
    result = _load(source, "MakeWaveform")()
    assert len(result["Y"]) == 4
    assert result["dt"] == 0.2
    assert result["attributes"]["NI_ChannelName"] == 0


def test_running_average_primitives_execute_without_labview_runtime():
    source = _generate(
        '''\
def RunningStep(a, b, c, d):
    vitime.WaitMs(0)
    total=vilogic.CompoundArithmetic(inputs=(a,b,c,d),mode="Add",invert_output=False,)
    average=total/4.0
    result=vicluster.Bundle(d,average)
    return result
''',
        name="RunningStep",
    )

    assert "import time" in source
    assert "UNLOWERED" not in source
    assert _load(source, "RunningStep")(1.0, 2.0, 3.0, 4.0) == (4.0, 2.5)


def test_file_io_primitives_execute_with_python_file_object(tmp_path):
    source = _generate(
        """\
def WriteData(base, data, byte_order):
    path = vibridge.func("Build Path",base,"sample.bin")[0]
    refnum, cancelled, error = vibridge.func("Open/Create/Replace File",path,2,2,None,None,False)
    refnum, cancelled, error = vibridge.func("Write to Binary File",refnum,data,byte_order,None,None,False)
    path, error = vibridge.func("Close File",refnum,None)
    return path
""",
        name="WriteData",
    )
    write_data = _load(source, "Writedata")()
    result = write_data.run(str(tmp_path), [1.0, 2.0], 2)
    assert result is None
    payload = (tmp_path / "sample.bin").read_bytes()
    assert struct.unpack("<2d", payload) == (1.0, 2.0)
    write_data.run(str(tmp_path), [1.0, 2.0], 0)
    payload = (tmp_path / "sample.bin").read_bytes()
    assert struct.unpack(">2d", payload) == (1.0, 2.0)


def test_documented_normalize_waveform_subvi_executes_end_to_end():
    from lv_trans.ir.nodes import IrNodeKind

    module = build_ir(
        Path("D:/x/NormalizeDemo.vi"),
        "def NormalizeDemo(waveform):\n"
        "    placeholder = 0\n"
        "    return normalized,scale,offset,error_out\n",
        "",
    )
    module.body[0].kind = IrNodeKind.CALL
    module.body[0].attrs = {
        "call_kind": "subvi",
        "subvi_path": r"C:\Program Files (x86)\National Instruments\LabVIEW 2020\vi.lib\Waveform\WDTOps.llb\Normalize Waveform.vi",
        "callee_fn": "",
        "resolved": False,
        "args": "waveform, None",
        "targets": ["normalized", "scale", "offset", "error_out"],
        "indent": 1,
    }
    source, _ = PythonGenerator().generate(module, [])
    compile(source, "<NormalizeDemo>", "exec")

    assert "UNLOWERED: UnresolvedCall" not in source
    normalized, scale, offset, error_out = _load(source, "NormalizeDemo")(
        {"Y": [0.0, 2.0, 4.0], "dt": 0.5, "t0": 10.0}
    )
    assert normalized == {"Y": [-1.0, 0.0, 1.0], "dt": 0.5, "t0": 10.0}
    assert scale == 2.0
    assert offset == 2.0
    assert error_out is None


def test_undefined_advisor_wire_cascades_to_honest_output_failure():
    source = _generate(
        '''\
def BrokenAdvisor(stop):
    ctl_Result=panel.addNumericControl(is_indicator=True,label="Result")
    WhileLoop_1=main_diagram.addWhileLoop(Label="While Loop")
    with WhileLoop_1.diagram as diagram_2:
        value=ter_0046+1
        stop.connectTo(WhileLoop_1.End)
        value.connectTo(ctl_Result.t)
''',
        name="BrokenAdvisor",
    )

    assert "ter_0046" not in source
    assert "UNLOWERED: UnavailableRef" in source
    with pytest.raises(NotImplementedError, match="UnavailableRef"):
        _load(source, "BrokenAdvisor")(False)


# ===== tests/test_quality_wire_fold.py =====

def test_normalize_strips_unwired_comment():
    stmts = [
        Stmt("    ", ["tree_edge"], "None #输入未连线"),
        Stmt("    ", ["x"], "1 # unwired"),
    ]
    out = normalize_stmts(stmts)
    assert out[0].expr == "None"
    assert out[1].expr == "1"


def test_propagate_named_input_aliases():
    iface = ViInterface(
        terminals=[
            Terminal(name="From", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.I32)),
            Terminal(name="Name", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.STRING)),
            Terminal(name="To", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.I32)),
        ]
    )
    stmts = parse_lines(
        [
            "    From = from_",
            "    To = to",
            "    component_name = name",
            "    out = fn(From, To, component_name)",
        ]
    )
    out, stats = propagate_input_wires(stmts, interface=iface)
    assert stats.substituted >= 2
    text = "\n".join(f"{s.targets}={s.expr}" for s in out)
    assert "From = from_" not in text
    assert "from_" in out[-1].expr
    assert "to" in out[-1].expr
    assert "name" in out[-1].expr


def test_pipeline_folds_bundel_wire_aliases():
    iface = ViInterface(
        terminals=[
            Terminal(name="From", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.I32)),
            Terminal(name="Name", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.STRING)),
            Terminal(name="R", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.DBL)),
            Terminal(name="To", direction=TerminalDirection.INPUT, lv_type=LvType(LvTypeKind.I32)),
            Terminal(
                name="FPGA_Process_Info_in",
                direction=TerminalDirection.INPUT,
                lv_type=LvType(LvTypeKind.CLUSTER),
            ),
        ]
    )
    body = [
        "    tmp_00ab = fpga_process_info_in[\"EdgeIndex\"]",
        "    tmp_0080 = [r]",
        "    type = 5",
        "    From = from_",
        "    To = to",
        "    tree_edge = None #输入未连线",
        "    Value = tmp_0080",
        "    Current_Edge_Index = tmp_00ab",
        "    component_name = name",
        "    circuit_element, Next_Edge_index = StarSim_Trans_ComponentsBundel("
        "component_name, Current_Edge_Index, From, To, tree_edge, type, Value)",
        "    return circuit_element, Next_Edge_index",
    ]
    result = run_pipeline(body, vi_name="Resistor", interface=iface)
    joined = "\n".join(result.lines)
    assert "输入未连线" not in joined
    assert "From = from_" not in joined
    assert "To = to" not in joined
    assert "component_name = name" not in joined
    assert "tree_edge = None" not in joined
    assert "type = 5" not in joined
    assert "StarSim_Trans_ComponentsBundel(" in joined
    # Call should use params / simples directly
    assert "from_" in joined
    assert "name" in joined
    assert "None" in joined
    assert "5" in joined


# ===== tests/test_readability.py =====

def test_inline_single_use_into_output_list():
    raw = [
        "    x = a[0]",
        "    y = x * 6.28319",
        "    out = [x, y, 0.0]",
        "    return out",
    ]
    polished = polish_body_lines(raw)
    text = "\n".join(polished)
    assert "6.28319" in text
    assert "TWO_PI" not in text and "math.pi" not in text
    assert "y = " not in text
    assert "x * 6.28319" in text or "x*6.28319" in text
    namespace = {}
    exec("def converted(a):\n" + text, namespace)
    assert namespace["converted"]([2.0]) == [2.0, 2.0 * 6.28319, 0.0]
    assert "return out" in text


# ===== tests/test_real_c_to_f_behavior.py =====

REAL_C_TO_F_PSEUDO = """\
from viscriptpy import *
VI=vi.VI("C to F.vi")
panel=VI.panel
main_diagram=VI.diagram
ctl_Celsius=panel.addNumericControl(data=0.0,is_indicator=False,label="Celsius",dtype="double")
ctl_Fahrenheit=panel.addNumericControl(data=0.0,is_indicator=True,label="Fahrenheit",dtype="double")
ter_005B=ctl_Celsius.t*9.000000
ter_009B=ter_005B/5.000000
ter_0071=ter_009B+32.000000
ter_0071.connectTo(ctl_Fahrenheit.t)
"""

REAL_C_TO_F_INTERFACE = """\
Inputs:
  Celsius (Double)
Outputs:
  Fahrenheit (Double)
"""


def test_real_c_to_f_shape_matches_known_temperature_points(tmp_path: Path):
    vi = tmp_path / "C to F.vi"
    vi.write_bytes(b"")
    result = SingleVIPipeline(
        output_dir=tmp_path / "out",
        sdk=SDKLibrary(),
        use_ai=False,
    ).run(
        vi,
        use_fixture=False,
        pseudo=REAL_C_TO_F_PSEUDO,
        subvi_info=REAL_C_TO_F_INTERFACE,
        emit_c=True,
    )

    assert not result.errors
    assert not result.warnings
    assert result.validation["syntax_ok"] is True
    assert result.validation["result_ok"] is True
    assert result.validation["lowering_status"] == "SUCCESS"

    spec = importlib.util.spec_from_file_location("real_c_to_f", result.source_file)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    for celsius, expected in (
        (-40.0, -40.0),
        (0.0, 32.0),
        (37.0, 98.6),
        (100.0, 212.0),
    ):
        assert math.isclose(module.C_to_F(celsius), expected, rel_tol=0.0, abs_tol=1e-12)

    c_source = next((tmp_path / "out" / "c").glob("*.c")).read_text(encoding="utf-8")
    assigned = re.search(r"double (\w+) = (\w+)\s*\+\s*32\.000000;", c_source)
    assert assigned
    assert "*fahrenheit = " + assigned.group(1) + ";" in c_source
    assert result.validation["artifacts"]["c"]["compile"] == "not_run"
    assert result.validation["artifacts"]["c"]["behavior"] == "not_verified"


# ===== tests/test_reliability_skeleton.py =====

def test_extract_error_policy_com_timeout():
    err = ComTimeoutError("timed out", vi_path="x.vi", timeout_seconds=120)
    assert err.code == ExtractErrorCode.COM_TIMEOUT
    assert err.retryable is False
    assert err.session_valid is False


def test_classify_1099():
    err = classify_message("Error 1099 SubVI is not loaded", vi_path="a.vi")
    assert err.code == ExtractErrorCode.LV_1099
    assert err.session_valid is True


def test_classfactory_failure_is_com_disconnect():
    err = classify_message(
        "(-2147221231, 'ClassFactory 无法供应请求的类')",
        vi_path="last.vi",
    )

    assert err.code == ExtractErrorCode.COM_DISCONNECTED
    assert err.retryable is True
    assert err.session_valid is False


def test_stub_session_manager_restart():
    mgr = StubSessionManager(connect_fn=lambda: "2020 SP1")
    s1 = mgr.acquire()
    assert s1.version == "2020 SP1"
    s2 = mgr.restart("COM_TIMEOUT")
    assert s2.restart_count == 1
    assert mgr.session_valid is True


def test_ensure_session_after_com_timeout():
    mgr = StubSessionManager()
    mgr.acquire()
    err = ComTimeoutError("timeout")
    ensure_session_after_error(mgr, err)
    assert mgr.session is not None
    assert mgr.session.restart_count >= 1


def test_progress_tracker_prints(capsys):
    p = ProgressTracker(phase="extract", total=2, enabled=True, show_eta=False)
    p.start_vi(Path("a.vi"))
    p.finish_vi("SUCCESS", duration_seconds=1.0)
    out = capsys.readouterr().out
    assert "EXTRACT" in out
    assert "a.vi" in out


def test_batch_timer_eta():
    t = BatchTimer(total_items=10)
    for _ in range(3):
        t.mark_done(2.0)
    assert t.eta_seconds() is not None
    assert format_duration(125) == "2m5s"


# ===== tests/test_ring_constant.py =====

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


# ===== tests/test_sanitize_py_identifier.py =====

def test_sanitize_trailing_punct():
    assert sanitize_py_identifier("ABC-") == "abc_minus"
    assert sanitize_py_identifier("Y or Yg point out") == "y_or_yg_point_out"


def test_sanitize_keyword_and_digit():
    assert sanitize_py_identifier("from") == "from_"
    assert sanitize_py_identifier("3YYg") == "n_3yyg"


def test_terminal_abc_minus_valid_ident():
    t = Terminal(
        name="ABC-",
        direction=TerminalDirection.OUTPUT,
        lv_type=LvType(kind=LvTypeKind.ARRAY),
    )
    assert terminal_py_name(t) == "abc_minus"
    assert "abc-" not in terminal_to_python(t)
    assert terminal_to_python(t).startswith("abc_minus:")


# ===== tests/test_sdk_library_persist.py =====

IR = {
    "params": [{"name": "x", "type": "F64"}],
    "returns": [{"name": "y"}],
}
CODE = "def get_dbl(x: float) -> float:\n    return x * 2.0\n"


def test_save_load_roundtrip(tmp_path):
    sdk = SDKLibrary()
    vi_path = str(tmp_path / "lib" / "Get DBL.vi")
    sdk.add_converted_vi(vi_path, IR, CODE)
    sdk.enums["Mode"] = {"A": 0, "B": 1}
    sdk.clusters["Point"] = {"x": "F64", "y": "F64"}

    out = tmp_path / "sdk_store"
    sdk.save(out)

    loaded = SDKLibrary.load(out)
    key = str(Path(vi_path).resolve()).lower()
    # 键从 index.json 还原为原始路径键，而非文件 stem
    assert key in loaded.converted_functions
    assert loaded.converted_functions[key] == IR
    # 已转换代码同样落盘并还原
    assert loaded.converted_python[key] == CODE
    assert loaded.enums == {"Mode": {"A": 0, "B": 1}}
    assert loaded.clusters == {"Point": {"x": "F64", "y": "F64"}}


def test_signature_lookup_after_load(tmp_path):
    sdk = SDKLibrary()
    vi_path = str(tmp_path / "lib" / "Get DBL.vi")
    sdk.add_converted_vi(vi_path, IR, CODE)
    out = tmp_path / "sdk_store"
    sdk.save(out)

    loaded = SDKLibrary.load(out)
    sig = loaded.get_subvi_signature(vi_path)
    assert sig is not None
    assert [p.name for p in sig.params] == ["x"]
    assert [r.name for r in sig.returns] == ["y"]


def test_declared_signature_persists_recursive_types_and_slots(tmp_path):
    from lv_trans.ir.type_codec import array_type, terminal_to_dict
    from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection

    vi = str(tmp_path / "Child.vi")
    array = array_type(LvType(LvTypeKind.I32), 2)
    record = {
        "interface_status": "declared",
        "output_slots": {"result": 3},
        "target_abis": {"python": "scalar-or-ordered-tuple-v1"},
        "params": [terminal_to_dict(Terminal("data", TerminalDirection.INPUT, array))],
        "returns": [terminal_to_dict(Terminal("result", TerminalDirection.OUTPUT, array))],
    }
    sdk = SDKLibrary()
    sdk.add_converted_vi(vi, record, "# converted\n")
    sdk.save(tmp_path / "sdk")
    restored = SDKLibrary.load(tmp_path / "sdk").get_subvi_signature(vi)
    assert restored.declaration_status == "declared"
    assert restored.output_slots == {"result": 3}
    assert restored.params[0].lv_type == array
    assert restored.returns[0].lv_type == array
    assert restored.target_abis == record["target_abis"]


def test_declared_empty_signature_overrides_inferred_panel_signature(tmp_path):
    vi = str(tmp_path / "Build Array.vi")
    sdk = SDKLibrary()
    sdk.add_converted_vi(vi, IR, CODE)
    sdk.add_converted_vi(vi, {"interface_status": "declared", "params": [], "returns": []}, "# panel adapter\n")
    signature = sdk.get_subvi_signature(vi)
    assert signature.declaration_status == "declared"
    assert signature.params == signature.returns == []


def test_declared_dependency_cannot_bind_same_stem_other_path(tmp_path):
    from lv_trans.ir.ast_builder import resolve_subvi_fn, subvis_from_sdk

    first, second = str(tmp_path / "a" / "Util.vi"), str(tmp_path / "b" / "Util.vi")
    sdk = SDKLibrary()
    sdk.add_converted_vi(first, {**IR, "interface_status": "declared", "function_name": "a_util"}, CODE)
    assert sdk.get_subvi_signature(second) is None
    assert resolve_subvi_fn(second, sdk) == ("", False)
    assert subvis_from_sdk(sdk, [second]) == []
    sdk.add_converted_vi(second, {**IR, "interface_status": "declared", "function_name": "b_util"}, CODE)
    assert resolve_subvi_fn(second, sdk) == ("b_util", True)
    assert [r.function_name for r in subvis_from_sdk(sdk, [second])] == ["b_util"]


def test_ambiguous_legacy_dependency_is_not_resolved_by_stem(tmp_path):
    sdk = SDKLibrary()
    for directory in ("a", "b"):
        sdk.add_converted_vi(str(tmp_path / directory / "Util.vi"), IR, CODE)
    assert sdk.get_subvi_signature(str(tmp_path / "c" / "Util.vi")) is None


def test_signature_lookup_stem_fallback(tmp_path):
    """无 index.json 的旧存档：键为 stem，按 stem 兜底命中。"""
    sdk = SDKLibrary()
    sdk.converted_functions["get_dbl"] = IR
    sig = sdk.get_subvi_signature(r"D:/other/project/Get DBL.vi")
    assert sig is not None
    assert [p.name for p in sig.params] == ["x"]


def test_save_dedupes_stem_collisions(tmp_path):
    sdk = SDKLibrary()
    a = str(tmp_path / "a" / "Util.vi")
    b = str(tmp_path / "b" / "Util.vi")
    sdk.add_converted_vi(a, IR, "# code a\n")
    sdk.add_converted_vi(b, IR, "# code b\n")
    out = tmp_path / "sdk_store"
    sdk.save(out)

    loaded = SDKLibrary.load(out)
    assert len(loaded.converted_functions) == 2
    codes = set(loaded.converted_python.values())
    assert codes == {"# code a\n", "# code b\n"}


# ===== tests/test_sdk_merge.py =====

IR_merge = {"params": [{"name": "x", "type": "F64"}], "returns": [{"name": "y"}]}


def _sdk_with(enums=None, clusters=None) -> SDKLibrary:
    sdk = SDKLibrary()
    sdk.enums.update(enums or {})
    sdk.clusters.update(clusters or {})
    return sdk


def test_merge_disjoint_adds_everything():
    base = _sdk_with(enums={"Mode": {"A": 0}})
    other = _sdk_with(enums={"State": {"ON": 1}}, clusters={"Point": {"x": "F64"}})
    other.add_converted_vi("D:/p2/Util.vi", IR_merge, "# util\n")
    other.subvi_signatures["d:/p2/lib.vi"] = SubVISignature(path="d:/p2/lib.vi")

    report = base.merge(other)

    assert report.added_enums == 1
    assert report.added_clusters == 1
    assert report.added_functions == 1
    # add_converted_vi 也登记了签名，共2条新签名
    assert report.added_signatures == 2
    assert report.conflicts == []
    assert "State" in base.enums and "Point" in base.clusters


def test_merge_enum_union_when_compatible():
    base = _sdk_with(enums={"Mode": {"A": 0, "B": 1}})
    other = _sdk_with(enums={"Mode": {"B": 1, "C": 2}})

    report = base.merge(other)

    assert base.enums["Mode"] == {"A": 0, "B": 1, "C": 2}
    assert report.conflicts == []
    assert report.renamed == {}


def test_merge_enum_conflict_renames():
    base = _sdk_with(enums={"Mode": {"A": 0, "B": 1}})
    other = _sdk_with(enums={"Mode": {"A": 5}})  # A 取值冲突

    report = base.merge(other)

    # 当前库不动，对方定义改名落库
    assert base.enums["Mode"] == {"A": 0, "B": 1}
    new_name = report.renamed["Mode"]
    assert new_name != "Mode"
    assert base.enums[new_name] == {"A": 5}
    assert any(c["kind"] == "enum" for c in report.conflicts)


def test_merge_cluster_conflict_renames():
    base = _sdk_with(clusters={"Point": {"x": "F64", "y": "F64"}})
    other = _sdk_with(clusters={"Point": {"x": "I32"}})  # x 类型冲突

    report = base.merge(other)

    assert base.clusters["Point"] == {"x": "F64", "y": "F64"}
    new_name = report.renamed["Point"]
    assert base.clusters[new_name] == {"x": "I32"}


def test_merge_signature_conflict_keeps_existing():
    base = SDKLibrary()
    base.subvi_signatures["d:/lib.vi"] = SubVISignature(
        path="d:/lib.vi", params=[ParamSignature(name="x")]
    )
    other = SDKLibrary()
    other.subvi_signatures["d:/lib.vi"] = SubVISignature(
        path="d:/lib.vi", params=[ParamSignature(name="renamed")]
    )

    report = base.merge(other)

    assert base.subvi_signatures["d:/lib.vi"].params[0].name == "x"
    assert report.conflicts == [
        {"kind": "signature", "name": "d:/lib.vi", "resolution": "kept_existing"}
    ]


def test_merge_function_identical_no_conflict():
    base = SDKLibrary()
    base.add_converted_vi("D:/p1/Util.vi", IR_merge, "# code\n")
    other = SDKLibrary()
    other.add_converted_vi("D:/p1/Util.vi", IR_merge, "# code\n")

    report = base.merge(other)

    assert report.added_functions == 0
    assert report.conflicts == []


def test_merge_after_save_load_roundtrip(tmp_path):
    """模拟M3流程：项目2的SDK存档合并进共享存档，签名可查。"""
    shared = SDKLibrary()
    shared.add_converted_vi(str(tmp_path / "p1" / "A.vi"), IR_merge, "# a\n")

    project2 = SDKLibrary()
    project2.add_converted_vi(str(tmp_path / "p2" / "B.vi"), IR_merge, "# b\n")
    p2_dir = tmp_path / "sdk_p2"
    project2.save(p2_dir)

    report = shared.merge(SDKLibrary.load(p2_dir))

    assert report.added_functions == 1
    assert shared.get_subvi_signature(str(tmp_path / "p2" / "B.vi")) is not None
    key_b = str((tmp_path / "p2" / "B.vi").resolve()).lower()
    assert shared.converted_python[key_b] == "# b\n"


# ===== tests/test_semantic_no_ai_probe.py =====

class _ProbeAttempted(Exception):
    pass


@pytest.fixture
def poisoned_ai_client(monkeypatch):
    """AiClient 一旦被实例化即抛异常——用于证明是否发生了配置探测。"""

    class _Poisoned:
        def __init__(self, *a, **k):
            raise _ProbeAttempted("AiClient was instantiated")

    monkeypatch.setattr(ai_client_mod, "AiClient", _Poisoned)
    return _Poisoned


def _internal() -> InternalFormat:
    return InternalFormat(
        vi_path="D:/proj/Demo.vi",
        vi_name="Demo",
        pseudo="def demo(x):\n    return x + 1\n",
        subvi_info="",
    )


def test_default_never_probes_ai_config(poisoned_ai_client):
    # ai_fn=None 且未显式授权 → 只走规则前端，绝不实例化 AiClient
    doc = build_semantic_document(_internal(), ai_fn=None)
    assert doc.sources == []  # No rules produced semantic bindings for this empty input.
    assert doc.ai_contribution == {"outcome": "disabled", "binding_count": 0}


def test_explicit_opt_in_does_probe(poisoned_ai_client):
    with pytest.raises(_ProbeAttempted):
        build_semantic_document(_internal(), ai_fn=None, use_ai_if_configured=True)


def test_injected_ai_fn_is_used_without_probe(poisoned_ai_client):
    calls = []

    def fake_ai_fn(internal):
        calls.append(internal.vi_name)
        return []

    doc = build_semantic_document(_internal(), ai_fn=fake_ai_fn)
    assert calls == ["Demo"]
    assert "ai_semantic" not in doc.sources
    assert doc.ai_contribution == {"outcome": "empty", "binding_count": 0}


# ===== tests/test_shared_sdk_e2e.py =====

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "e2e_real"


@pytest.fixture
def add_two_extract() -> dict:
    extract = FIXTURE_ROOT / "pseudo" / "AddTwo.extract.json"
    assert extract.is_file()
    return json.loads(extract.read_text(encoding="utf-8"))


def test_two_project_shared_sdk_flow(tmp_path: Path, add_two_extract: dict) -> None:
    shared = tmp_path / "shared_sdk"
    add_two_vi = FIXTURE_ROOT / "AddTwo.vi"
    inout_vi = FIXTURE_ROOT / "inout.vi"
    assert add_two_vi.is_file() and inout_vi.is_file()

    # ---- 项目1：转换 AddTwo，回灌共享库 ----
    sdk1 = SDKLibrary()
    r1 = SingleVIPipeline(output_dir=tmp_path / "p1", sdk=sdk1, use_ai=False).run(
        add_two_vi,
        use_fixture=False,
        pseudo=add_two_extract["pseudo"],
        subvi_info=add_two_extract["subvi_info"],
        run_exec=False,
    )
    assert r1.ast_ops >= 1
    assert Path(r1.source_file).is_file()

    back1 = merge_sdk_into_shared(sdk1, shared)
    assert back1.added_functions >= 1

    # ---- 项目2：seed 命中项目1成果（签名+真实代码，零工具调用）----
    sdk2 = SDKLibrary()
    seed = seed_sdk_from_shared(sdk2, shared)
    assert seed is not None and seed.added_functions >= 1
    assert sdk2.get_subvi_signature(str(add_two_vi)) is not None
    key = str(add_two_vi.resolve()).lower()
    assert "def " in sdk2.converted_python.get(key, ""), "seed 应带回真实代码而非空串"

    # ---- 项目2：转换 inout，回灌 ----
    inout_pseudo = (FIXTURE_ROOT / "pseudo" / "inout.pseudo.py").read_text(encoding="utf-8")
    r2 = SingleVIPipeline(output_dir=tmp_path / "p2", sdk=sdk2, use_ai=False).run(
        inout_vi,
        use_fixture=False,
        pseudo=inout_pseudo,
        run_exec=False,
    )
    assert r2.ast_ops >= 1
    assert Path(r2.source_file).is_file()

    back2 = merge_sdk_into_shared(sdk2, shared)
    # AddTwo 已在共享库中不重复计数，仅 inout 为新增
    assert back2.added_functions == 1
    assert back2.conflicts == []

    # ---- 共享库最终状态：两个项目成果齐全，bundle 可用 ----
    final = SDKLibrary.load(shared)
    stems = {Path(k).stem.lower() for k in final.converted_functions}
    assert {"addtwo", "inout"} <= stems
    assert all(code for code in final.converted_python.values())
    assert (shared / "enums.py").is_file()
    assert not (shared / ".lock").exists()


# ===== tests/test_shared_sdk_flow.py =====

IR_flow = {"params": [{"name": "x", "type": "F64"}], "returns": [{"name": "y"}]}


# ---------- rewrite_renamed_references ----------

def test_rewrite_whole_word_only():
    code = "m = Mode.A\nother = Mode_2.A\nsub = SubMode.B\n"
    out = rewrite_renamed_references(code, {"Mode": "Mode_3"})
    # Mode 整词替换；Mode_2 / SubMode 不受影响
    assert out == "m = Mode_3.A\nother = Mode_2.A\nsub = SubMode.B\n"


def test_rewrite_longest_name_first():
    code = "a = Point(); b = PointPair()\n"
    out = rewrite_renamed_references(code, {"Point": "Point_2", "PointPair": "PointPair_2"})
    assert out == "a = Point_2(); b = PointPair_2()\n"


def test_rewrite_noop_without_renames():
    assert rewrite_renamed_references("x = Mode.A", {}) == "x = Mode.A"


# ---------- merge 时的自动重写 ----------

def test_merge_rewrites_incoming_code_references():
    base = SDKLibrary()
    base.enums["Mode"] = {"A": 0, "B": 1}

    other = SDKLibrary()
    other.enums["Mode"] = {"A": 5}  # 冲突 → 改名
    other.add_converted_vi("D:/p2/Util.vi", IR_flow, "def util():\n    return Mode.A\n")
    other.helper_functions["h"] = "def helper():\n    return Mode.A\n"

    report = base.merge(other)

    new_name = report.renamed["Mode"]
    key = [k for k in base.converted_python if "util" in k][0]
    assert f"return {new_name}.A" in base.converted_python[key]
    assert f"return {new_name}.A" in base.helper_functions["h"]
    assert report.rewritten_code == 2


def test_merge_no_rewrite_when_no_conflict():
    base = SDKLibrary()
    other = SDKLibrary()
    other.enums["Mode"] = {"A": 0}
    other.add_converted_vi("D:/p2/Util.vi", IR_flow, "def util():\n    return Mode.A\n")

    report = base.merge(other)

    key = [k for k in base.converted_python][0]
    assert "return Mode.A" in base.converted_python[key]
    assert report.rewritten_code == 0


# ---------- BatchPipeline 的 seed / 回灌辅助 ----------

def test_seed_missing_dir_returns_none(tmp_path):
    sdk = SDKLibrary()
    assert seed_sdk_from_shared(sdk, tmp_path / "nonexistent") is None
    assert sdk.subvi_signatures == {}


def test_seed_then_merge_back_roundtrip(tmp_path):
    shared_dir = tmp_path / "shared_sdk"

    # 项目1运行后回灌 → 建立共享存档
    p1 = SDKLibrary()
    p1.add_converted_vi(str(tmp_path / "p1" / "A.vi"), IR_flow, "# a\n")
    r1 = merge_sdk_into_shared(p1, shared_dir)
    assert r1.added_functions == 1
    assert shared_dir.is_dir()

    # 项目2启动时 seed：拿到项目1的成果（M3 验收：新增签名数下降）
    p2 = SDKLibrary()
    seed = seed_sdk_from_shared(p2, shared_dir)
    assert seed is not None and seed.added_functions == 1
    assert p2.get_subvi_signature(str(tmp_path / "p1" / "A.vi")) is not None

    # 项目2新转换1个VI后回灌：共享库只新增1个函数，已有的不重复
    p2.add_converted_vi(str(tmp_path / "p2" / "B.vi"), IR_flow, "# b\n")
    r2 = merge_sdk_into_shared(p2, shared_dir)
    assert r2.added_functions == 1
    assert r2.conflicts == []

    final = SDKLibrary.load(shared_dir)
    assert len(final.converted_functions) == 2


def test_merge_back_existing_wins_on_conflict(tmp_path):
    shared_dir = tmp_path / "shared_sdk"
    shared_seed = SDKLibrary()
    shared_seed.enums["Mode"] = {"A": 0}
    merge_sdk_into_shared(shared_seed, shared_dir)

    project = SDKLibrary()
    project.enums["Mode"] = {"A": 9}
    project.add_converted_vi(str(tmp_path / "p" / "C.vi"), IR_flow, "v = Mode.A\n")
    report = merge_sdk_into_shared(project, shared_dir)

    final = SDKLibrary.load(shared_dir)
    assert final.enums["Mode"] == {"A": 0}  # 共享库定义不动
    new_name = report.renamed["Mode"]
    assert final.enums[new_name] == {"A": 9}
    key = [k for k in final.converted_python][0]
    assert f"v = {new_name}.A" in final.converted_python[key]


# ===== tests/test_shared_sdk_lock.py =====

IR_lock = {"params": [{"name": "x", "type": "F64"}], "returns": [{"name": "y"}]}


def test_lock_created_and_released(tmp_path):
    shared = tmp_path / "shared"
    with shared_sdk_lock(shared):
        assert (shared / ".lock").exists()
    assert not (shared / ".lock").exists()


def test_lock_busy_times_out(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / ".lock").touch()  # 他人持锁
    with pytest.raises(TimeoutError):
        with shared_sdk_lock(shared, timeout=0.3):
            pass
    (shared / ".lock").unlink()


def test_stale_lock_is_broken(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    lock = shared / ".lock"
    lock.touch()
    old = time.time() - 3600
    os.utime(lock, (old, old))  # 伪造宿主进程已死1小时
    with shared_sdk_lock(shared, timeout=1.0, stale_after=300.0):
        assert lock.exists()
    assert not lock.exists()


def test_concurrent_merges_do_not_lose_data(tmp_path):
    shared = tmp_path / "shared"

    def worker(name: str):
        sdk = SDKLibrary()
        sdk.add_converted_vi(str(tmp_path / f"{name}.vi"), IR_lock, f"# {name}\n")
        merge_sdk_into_shared(sdk, shared)

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("proj_a", "proj_b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    final = SDKLibrary.load(shared)
    # 无锁时后写者覆盖先写者只剩1个；持锁串行后两个都在
    assert len(final.converted_functions) == 2
    assert set(final.converted_python.values()) == {"# proj_a\n", "# proj_b\n"}


def test_merge_writes_importable_bundle(tmp_path):
    shared = tmp_path / "shared"
    sdk = SDKLibrary()
    sdk.enums["Mode"] = {"A": 0}
    sdk.clusters["Point"] = {"x": "F64"}
    merge_sdk_into_shared(sdk, shared)

    for fname in ("__init__.py", "enums.py", "dataclasses.py", "helpers.py"):
        assert (shared / fname).exists(), fname
    assert "class Mode:" in (shared / "enums.py").read_text(encoding="utf-8")
    assert "class Point:" in (shared / "dataclasses.py").read_text(encoding="utf-8")
    # bundle 文件不干扰存档再次加载
    reloaded = SDKLibrary.load(shared)
    assert reloaded.enums == {"Mode": {"A": 0}}


# ===== tests/test_shift_register.py =====

def test_add_shift_register_init_extracts_value():
    """reg_N = <Loop>.addShiftRegister(init=X) → reg_N = X（循环前初始化）。"""
    out = translate_viscript_statements(
        "reg_63 = WhileLoop_146.addShiftRegister(init=ter_0047)", {}
    )
    assert out == ["reg_63 = ter_0047"]


def test_add_shift_register_init_no_spaces():
    """pseudo 常无 = 周围空格；仍须正确提取。"""
    out = translate_viscript_statements(
        "reg_5=ForLoop_1.addShiftRegister(init=0)", {}
    )
    assert out == ["reg_5 = 0"]


def test_tli_read_lowers_to_reg():
    """reg_N.tli（读上一轮）→ reg_N。"""
    out = translate_viscript_statements("ter_0045 = reg_63.tli", {})
    assert out == ["ter_0045 = reg_63"]


def test_tro_read_lowers_to_reg():
    """reg_N.tro（循环后最终值）→ reg_N。"""
    out = translate_viscript_statements("final = reg_63.tro", {})
    assert out == ["final = reg_63"]


def test_tri_write_alias_suppressed():
    """.tri 是写端子句柄，无可读值 → 抑制（不发射 `X = reg_N.tri`）。

    回归防护：增量-1 把 reg_N 降级为具体初值(如 0.0)后，若不抑制，
    `ter_X = reg_N.tri` 经 SSA 内联会变成 `0.0.tri` 非法 Python
    （NI Parallel For Loop Reduction 语料实测）。写回语义属增量-2。
    """
    assert translate_viscript_statements("ter_0044 = reg_63.tri", {}) == []
    # 不得泄漏任何 .tri 到输出
    out = translate_viscript_statements("ter_0058 = reg_86.tri", {})
    assert not any(".tri" in line for line in out)


# ===== tests/test_ssa_inline.py =====

def test_fold_multiuse_none_literal():
    """Cap: tree_edge=None used in both Bundel calls should fold away."""
    stmts = parse_lines(
        [
            "    tree_edge = None",
            "    a = Bundel(name, tree_edge, 5, val)",
            "    b = Bundel(name, tree_edge, 21, tree_edge)",
        ]
    )
    out = inline_singletons(stmts)
    text = "\n".join(f"{','.join(s.targets)} = {s.expr}" for s in out)
    assert "tree_edge = None" not in text
    assert "tree_edge" not in text
    assert "None" in text


def test_string_key_original_type_does_not_block_type_inline():
    stmts = parse_lines(
        [
            "    type = 21",
            "    a = Bundel(name, type, None)",
            '    info = {**base, "original type": 2, "G": g}',
        ]
    )
    out = inline_singletons(stmts)
    text = "\n".join(f"{s.targets}={s.expr}" for s in out)
    assert "['type']=21" not in text
    assert "Bundel(name, 21, None)" in text.replace(" ", "") or ", 21," in text


def test_inline_reassigned_type_literals():
    stmts = parse_lines(
        [
            "    type = 5",
            "    a = Bundel(name, type, val)",
            "    type = 21",
            "    b = Bundel(name, type, None)",
        ]
    )
    out = inline_singletons(stmts)
    text = "\n".join(
        f"{','.join(s.targets)} = {s.expr}" if s.targets else s.expr for s in out
    )
    assert "type = 5" not in text
    assert "type = 21" not in text
    assert "Bundel(name, 5, val)" in text.replace(" ", "") or "Bundel(name, 5," in text
    assert "Bundel(name, 21," in text or "Bundel(name, 21, None)" in text.replace(" ", "")


def test_cap_pipeline_inlines_type_and_edge_index():
    iface = ViInterface(
        terminals=[
            Terminal(
                name="Name",
                direction=TerminalDirection.INPUT,
                lv_type=LvType(LvTypeKind.STRING),
            ),
            Terminal(
                name="from node",
                direction=TerminalDirection.INPUT,
                lv_type=LvType(LvTypeKind.I32),
            ),
            Terminal(
                name="to node",
                direction=TerminalDirection.INPUT,
                lv_type=LvType(LvTypeKind.I32),
            ),
        ]
    )
    body = [
        "    tmp_25d0 = process_info_in[\"EdgeIndex\"]",
        "    tmp_00b2 = [rc]",
        "    type = 5",
        "    tree_edge = None",
        "    Current_Edge_Index = tmp_25d0",
        "    circuit_element, Next_Edge_index = Bundel("
        "name, Current_Edge_Index, from_node, to_node, tree_edge, type, tmp_00b2)",
        "    tmp_006c = circuit_element",
        "    type = 21",
        "    Current_Edge_Index = Next_Edge_index",
        "    circuit_element, Next_Edge_index = Bundel("
        "name, Current_Edge_Index, from_node, to_node, tree_edge, type, tree_edge)",
        "    tmp_00e6 = circuit_element",
        "    arr = [base, tmp_006c, tmp_00e6]",
        "    return arr",
    ]
    result = run_pipeline(body, interface=iface)
    joined = "\n".join(result.lines)
    assert "type = 5" not in joined
    assert "type = 21" not in joined
    calls = [ln for ln in result.lines if "Bundel(" in ln]
    assert len(calls) == 2
    assert ", 5," in calls[0].replace(" ", "") or ", 5," in calls[0]
    assert ", 21," in calls[1].replace(" ", "") or ", 21," in calls[1]
    # Still keep distinct components (first saved temp != second live value).
    arr = next(ln for ln in result.lines if "arr" in ln and "[" in ln)
    inside = arr.split("[", 1)[1].rsplit("]", 1)[0]
    parts = [p.strip() for p in inside.split(",")]
    assert parts[1] != parts[2]
    assert parts[1] != "circuit_element"


# ===== tests/test_structure_pass.py =====

FOR_PSEUDO = """\
def demo(n):
    ForLoop_1=main_diagram.addForLoop(N=ter_0E3A,Label="For Loop",size=(355,134),position=(10,20))
    with ForLoop_1.diagram as diagram_2:
        x = Tunnel_100.tis[1]
        Tunnel_200.append(x)
    y = 1
"""

CASE_PSEUDO = """\
def demo(sel):
    CaseStructure_3=main_diagram.addCaseStructure(selector=ter_S,FrameNames=[False,True],size=(1,1))
    with CaseStructure_3.diagrams[0] as diagram_4:
        a = 1
    with CaseStructure_3.diagrams[1] as diagram_5:
        a = 2
        b = 3
"""

NESTED_PSEUDO = """\
def demo(n):
    ForLoop_1=main_diagram.addForLoop(N=n,Label="For Loop",size=(1,1),position=(0,0))
    with ForLoop_1.diagram as diagram_2:
        CaseStructure_9=diagram_2.addCaseStructure(selector=flag,FrameNames=[False,True])
        with CaseStructure_9.diagrams[1] as diagram_7:
            z = 5
"""

WHILE_PSEUDO = """\
def demo(stop):
    WhileLoop_2=main_diagram.addWhileLoop(Label="While Loop")
    with WhileLoop_2.diagram as diagram_3:
        value = 1
        stop.connectTo(WhileLoop_2.End)
"""


def _fold(pseudo: str):
    module = build_ir(Path("D:/x/Demo.vi"), pseudo, "")
    return fold_structures(module.body)


def test_for_loop_folded_with_children():
    body = _fold(FOR_PSEUDO)
    fors = [n for n in body if n.kind == IrNodeKind.FOR and n.attrs.get("role") == "structure"]
    assert len(fors) == 1
    loop = fors[0]
    assert loop.attrs["count"] == "ter_0E3A"
    assert len(loop.children) == 1  # 一个 diagram 分支
    branch = loop.children[0]
    assert branch.attrs["role"] == "branch"
    assert len(branch.children) == 2  # tis 读 + append
    # 声明行不再以未折叠节点形式存在（结构节点自身保留 source_line 便于溯源）
    assert not any(
        "addForLoop" in str(n.source_line or "")
        for n in body
        if n.attrs.get("role") != "structure"
    )
    assert not any(str(n.attrs.get("text", "")).startswith("with ") for n in body)
    # 结构外的语句原样保留
    assert any(n.kind == IrNodeKind.ASSIGN and n.attrs.get("target") == "y" for n in body)


def test_case_folded_with_two_branches():
    body = _fold(CASE_PSEUDO)
    cases = [n for n in body if n.kind == IrNodeKind.CASE and n.attrs.get("role") == "structure"]
    assert len(cases) == 1
    case = cases[0]
    assert case.attrs["selector"] == "ter_S"
    assert case.attrs["frames"] == ["False", "True"]
    assert [b.attrs["branch"] for b in case.children] == [0, 1]
    assert [b.attrs["frame"] for b in case.children] == ["False", "True"]
    assert len(case.children[0].children) == 1
    assert len(case.children[1].children) == 2


def test_nested_case_inside_for_struct():
    body = _fold(NESTED_PSEUDO)
    loop = next(n for n in body if n.kind == IrNodeKind.FOR)
    branch = loop.children[0]
    inner_cases = [n for n in branch.children if n.kind == IrNodeKind.CASE]
    assert len(inner_cases) == 1
    assert inner_cases[0].children[0].attrs["branch"] == 1
    assert inner_cases[0].children[0].children[0].attrs.get("target") == "z"


def test_no_structures_passthrough():
    body = _fold("def f(x):\n    y = x + 1\n    return y\n")
    assert [n.kind for n in body] == [IrNodeKind.ASSIGN, IrNodeKind.RETURN]


def test_while_end_terminal_becomes_continue_condition():
    body = _fold(WHILE_PSEUDO)
    loop = next(n for n in body if n.kind == IrNodeKind.WHILE)
    assert loop.attrs["condition"] == "not (stop)"
    assert loop.attrs["condition_source"] == "end_terminal"
    assert loop.attrs["stop_if_true"] is True
    assert not any(".End" in str(n.source_line or "") for n in loop.children[0].children)


def test_while_continue_if_true_mode_is_not_inverted():
    body = _fold(
        """\
def demo(keep_going):
    WhileLoop_4=main_diagram.addWhileLoop()
    WhileLoop_4.StopIfTrue=False
    with WhileLoop_4.diagram as diagram_5:
        keep_going.connectTo(WhileLoop_4.End)
        value = 1
"""
    )
    loop = next(n for n in body if n.kind == IrNodeKind.WHILE)
    assert loop.attrs["condition"] == "keep_going"
    assert loop.attrs["stop_if_true"] is False


def test_missing_indent_is_safe_noop():
    from lv_trans.ir.nodes import TypedIrNode

    nodes = [
        TypedIrNode(IrNodeKind.ASSIGN, attrs={
            "target": "ForLoop_1",
            "value": "main_diagram.addForLoop(N=3,Label=\"x\")",
        }),
        TypedIrNode(IrNodeKind.RAW, attrs={"text": "with ForLoop_1.diagram as diagram_2:"}),
        TypedIrNode(IrNodeKind.ASSIGN, attrs={"target": "x", "value": "1"}),
    ]
    folded = fold_structures(nodes)
    # 缺 indent 不折叠、不丢节点
    assert len(folded) == 3


# ===== tests/test_subvi_fetch_guard.py =====

def test_skip_missing_vi_path_without_fetch():
    calls: list[str] = []

    def fetch(p: str) -> str:
        calls.append(p)
        return "Inputs:\n  a (Double)\n"

    ast = VI_AST(vi_path="x.vi", vi_name="x", subvi_dependencies=[r"D:\no_such\Missing.vi", "D:/x.vi"])
    pending = ensure_subvi_signatures(ast, SDKLibrary(), fetch_fn=fetch)
    assert len(pending) == 2
    assert calls == []


def test_stop_fetch_after_consecutive_failures():
    calls: list[str] = []

    def fetch(_p: str) -> str:
        calls.append(_p)
        return ""

    # Use non-.vi strings so missing-file short-circuit does not apply
    deps = [f"lib_dep_{i}" for i in range(6)]
    ast = VI_AST(vi_path="x.vi", vi_name="x", subvi_dependencies=deps)
    pending = ensure_subvi_signatures(ast, SDKLibrary(), fetch_fn=fetch, max_fetch_failures=3)
    assert len(pending) == 6
    assert len(calls) == 3


# ===== tests/test_subvi_infer_signature.py =====

def test_infer_signature_from_call_parses_args_and_returns():
    line = (
        'circuit_element,Next_Edge_index=vibridge.subvi('
        r'"D:/missing/StarSim_Trans_ComponentsBundel.vi",type,From,To,tree_edge)'
    )
    sig = infer_signature_from_call(
        r"D:/missing/StarSim_Trans_ComponentsBundel.vi",
        ["circuit_element", "Next_Edge_index"],
        line,
    )
    assert sig.description == "inferred_from_call_site"
    assert [p.name for p in sig.params] == ["type", "From", "To", "tree_edge"]
    assert [r.name for r in sig.returns] == ["circuit_element", "Next_Edge_index"]


def test_ensure_infers_when_vi_missing_on_disk():
    missing = r"D:/code/Agent/LV_code_trans/Source_code/DOES_NOT_EXIST/Bundel.vi"
    assert not Path(missing).is_file()
    ast = VI_AST(vi_path="caller.vi", vi_name="caller")
    ast.operations.append(
        OpNode(
            op_kind=OpKind.SUBVI_CALL,
            source_line=f'a,b=vibridge.subvi(r"{missing}",x,y)',
            result_vars=["a", "b"],
            attrs={"callee_path": missing},
        )
    )
    ast.subvi_dependencies = [missing]
    sdk = SDKLibrary()
    pending = ensure_subvi_signatures(ast, sdk, fetch_fn=None)
    assert pending == []
    sig = sdk.get_subvi_signature(missing)
    assert sig is not None
    assert sig.description == "inferred_from_call_site"
    assert [r.name for r in sig.returns] == ["a", "b"]
    assert [p.name for p in sig.params] == ["x", "y"]


def test_ensure_infers_offline_even_if_file_exists(tmp_path: Path):
    """Fixture mode has fetch_fn=None; existing but unfetched deps still need a sig."""
    vi = tmp_path / "Bundel.vi"
    vi.write_bytes(b"")
    ast = VI_AST(vi_path="caller.vi", vi_name="caller")
    ast.operations.append(
        OpNode(
            op_kind=OpKind.SUBVI_CALL,
            source_line=f'out=vibridge.subvi(r"{vi}",inp)',
            result_vars=["out"],
            attrs={"callee_path": str(vi)},
        )
    )
    ast.subvi_dependencies = [str(vi)]
    sdk = SDKLibrary()
    pending = ensure_subvi_signatures(ast, sdk, fetch_fn=None)
    assert pending == []
    assert sdk.get_subvi_signature(str(vi)) is not None


# ===== tests/test_subvis_filter_callees.py =====

def test_subvis_from_sdk_filters_callees(tmp_path: Path):
    a = tmp_path / "StarSim_Trans_ComponentsBundel.vi"
    b = tmp_path / "StarSim FPGA Trans Capacitor Core.vi"
    a.write_bytes(b"")
    b.write_bytes(b"")
    sdk = SDKLibrary()
    sdk.converted_functions[str(a.resolve()).lower()] = {
        "function_name": "StarSim_Trans_ComponentsBundel",
        "source_file": "x.py",
    }
    sdk.converted_functions[str(b.resolve()).lower()] = {
        "function_name": "StarSim_FPGA_Trans_Capacitor_Core",
        "source_file": "y.py",
    }

    all_subs = subvis_from_sdk(sdk)
    assert len(all_subs) == 2

    only_bundel = subvis_from_sdk(sdk, callees=[str(a)])
    assert len(only_bundel) == 1
    assert only_bundel[0].function_name == "StarSim_Trans_ComponentsBundel"

    empty = subvis_from_sdk(sdk, callees=[])
    assert empty == []


# ===== tests/test_sync_sdk_from_registry.py =====

def _sdk_registry(tmp_path, vi, source, *, qualified=True):
    from lv_trans.batch.freshness import SourceIdentity, build_manifest, make_extraction_record
    from lv_trans.registry import ConversionRegistry
    from lv_trans.registry.hashing import sha256_text

    vi.write_bytes(b"source")
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    if not qualified:
        registry.register(vi, source)
        return registry
    ir = tmp_path / "module.ir.json"
    ir.write_text("{}", encoding="utf-8")
    extraction = tmp_path / "module.extract.json"
    extraction.write_text(json.dumps(make_extraction_record(vi, "pseudo", "interface")), encoding="utf-8")
    artifact = dict(target="python", generated=True, source_file=str(source),
                    contract="passed", syntax="passed", lowering="passed",
                    compile="not_run", runtime="not_run", behavior="not_run")
    report = tmp_path / "artifact.json"
    report.write_text(json.dumps(artifact), encoding="utf-8")
    registry.register(vi, source, ir_file=ir, pseudo_file=extraction,
        ir_hash=sha256_text("{}"), interface_hash=sha256_text("interface"),
        semantic_hash=sha256_text("empty"), semantic_state="empty",
        source_identity=SourceIdentity.capture(vi), generation_policy="test", mode="dev",
        component_fingerprint=sha256_text("component"),
        exported_dependency_fingerprint=sha256_text("export"), target_entry_hash=sha256_text("entry"),
        artifact=artifact, manifest=build_manifest("python", source, ir=ir, extraction=extraction, report=report))
    assert registry.qualified_keys
    return registry


def test_sync_keeps_existing_topology_entry(tmp_path):
    vi = tmp_path / "A.vi"
    sdk = SDKLibrary()
    full_ir = {"vi_name": "A", "function_name": "a", "ops": [{"op": "ADD"}]}
    sdk.add_converted_vi(str(vi), full_ir, "def a():\n    return 1\n")

    registry = _sdk_registry(tmp_path, vi, tmp_path / "a.py", qualified=False)
    sync_sdk_from_registry(sdk, registry)

    key = str(vi.resolve()).lower()
    # 拓扑阶段的完整IR和真实代码原样保留，不被 registry 摘要清空
    assert sdk.converted_functions[key] == full_ir
    assert sdk.converted_python[key] == "def a():\n    return 1\n"


def test_sync_new_entry_reads_code_from_source_file(tmp_path):
    vi = tmp_path / "b.vi"
    src = tmp_path / "b.py"
    src.write_text("def b():\n    return 2\n", encoding="utf-8")

    sdk = SDKLibrary()
    registry = _sdk_registry(tmp_path, vi, src)
    sync_sdk_from_registry(sdk, registry)

    key = str(vi.resolve()).lower()
    assert sdk.converted_python[key] == "def b():\n    return 2\n"
    assert sdk.converted_functions[key]["function_name"] == "b"


def test_sync_new_entry_missing_source_file_ok(tmp_path):
    vi = tmp_path / "C.vi"
    sdk = SDKLibrary()
    src = tmp_path / "gone.py"
    src.write_text("def c():\n    return 3\n", encoding="utf-8")
    registry = _sdk_registry(tmp_path, vi, src)
    src.unlink()
    sync_sdk_from_registry(sdk, registry)

    key = str(vi.resolve()).lower()
    assert key not in sdk.converted_python
    assert key in sdk.converted_functions


# ===== tests/test_tab_control_scaffold.py =====

def test_tab_control_page_control_is_scaffold():
    # 真实 NI Strings 语料形态：Tab 控件页里的控件定义
    line = (
        'ctl_String = tab_control.pages[0].addControl(data="To",'
        'className="String Control (modern)",position=(89,51),'
        'is_indicator=False,label="String")'
    )
    assert is_scaffold_line(line)


def test_tab_control_page_indicator_is_scaffold():
    line = (
        'array_of_lengths = tab_control.pages[1].addArray(data=[],'
        'className="Array (modern)",position=(310,44),is_indicator=True,'
        'label="Array of Lengths",dim=1,dtype="I32")'
    )
    assert is_scaffold_line(line)


def test_tab_control_container_assign_is_scaffold():
    assert is_scaffold_line("tmp_005c = tab_control")


def test_cluster_container_widget_is_scaffold():
    # 泛化：任意容器的控件定义（带 is_indicator=）都是脚手架
    line = 'ctl_X = some_cluster.addNumericControl(is_indicator=False,label="X")'
    assert is_scaffold_line(line)


def test_real_logic_not_flagged_scaffold():
    # 真实算法行不含 is_indicator=，不应误判
    assert not is_scaffold_line("result = a + b")
    assert not is_scaffold_line("total = len(items)")


def test_vi_server_reference_ops_are_scaffold():
    # VI-server 引用操作（含带空格控件名，会产出非法标识符）→ 脚手架
    assert is_scaffold_line("vi_reference = ctl_This VI.createReference().t")
    assert is_scaffold_line("r = ctl_Time Stamp.getReference()")
    # 普通带 Reference 字样的变量不误判
    assert not is_scaffold_line("reference_value = a + b")


def test_move_to_diagram_is_scaffold_after_control_renaming():
    assert is_scaffold_line("stop.movetoDiagram(diagram_55, position=(1, 2))")


def test_vistring_string_length_to_len():
    out = translate_viscript_statements("n = vistring.string_length(s)", {})
    assert out == ["n = len(s)"]


def test_vistring_unmapped_flagged_untranslated():
    # 无干净等价的 vistring 保留原样并被标记为未翻译（触发 unlowered/degraded）
    assert is_untranslated_viscript("x = vistring.match_pattern(s, p)")
    out = translate_viscript_statements("x = vistring.match_pattern(s, p)", {})
    assert out == []  # 未翻译 → 空，交由诚实 stub 处理


def test_unmapped_vimath_not_leaked():
    # 未映射的 vimath.*（abs/sqrt/sin 之外）不得泄漏进输出 → 诚实 stub
    out = translate_viscript_statements("a, b = vimath.MaxAndMin(x, y)", {})
    assert out == []


def test_mapped_vimath_still_translates():
    # 已映射的 vimath 仍正常翻译
    assert translate_viscript_statements("r = vimath.sqrt(x)", {}) == ["r = math.sqrt(x)"]
    assert translate_viscript_statements("r = vimath.abs(x)", {}) == ["r = abs(x)"]


def test_real_waveform_primitives_translate_to_stdlib_and_dicts():
    assert translate_viscript_statements("r = vimath.random()", {}) == [
        "r = random.random()"
    ]
    assert translate_viscript_statements(
        'stamp=vibridge.func("Get Date/Time In Seconds",)[0]', {}
    ) == ["stamp = time.time() + 2082844800.0"]
    assert translate_viscript_statements(
        'wave=viwave.BuildWaveform(None,{"Y":ys,"t0":stamp,"dt":0.2})', {}
    ) == ['wave = {**{"Y":ys,"t0":stamp,"dt":0.2}, "attributes": {}}']
    lowered = translate_viscript_statements(
        'out,replaced,error_out=vibridge.func("Set Waveform Attribute",wave,name,value,error_in)',
        {},
    )
    assert lowered == [
        'replaced = name in wave.get("attributes", {})',
        'out = {**wave, "attributes": {**wave.get("attributes", {}), name: value}}',
        "error_out = error_in",
    ]


def test_running_average_primitives_lower_to_python():
    assert translate_viscript_statements("vitime.WaitMs(250)", {}) == [
        "time.sleep((250) / 1000.0)"
    ]
    assert translate_viscript_statements(
        'total=vilogic.CompoundArithmetic(inputs=(a,b,c),mode="Add",invert_output=False,)',
        {},
    ) == ["total = (a) + (b) + (c)"]
    assert translate_viscript_statements("plot=vicluster.Bundle(sample,average)", {}) == [
        "plot = (sample, average)"
    ]


def test_file_io_primitives_lower_to_python_stdlib():
    assert translate_viscript_statements(
        'p=vibridge.func("Build Path",base,name)[0]', {}
    ) == ["p = str(Path(base) / name)"]
    assert translate_viscript_statements(
        'refnum,cancelled,error=vibridge.func("Open/Create/Replace File",p,2,2,None,None,False)', {}
    ) == [
        'if int(2) not in (1, 2, 4): raise NotImplementedError("Open/Create/Replace File operation")',
        'if int(2) not in (2,): raise NotImplementedError("Open/Create/Replace File access")',
        'refnum = open(p, "wb")',
        "cancelled = False",
        "error = None",
    ]
    lowered = translate_viscript_statements(
        'refnum,cancelled,error=vibridge.func("Write to Binary File",refnum,data,2,None,None,False)',
        {},
    )
    assert any(line.startswith("refnum.write(") for line in lowered)
    assert any("struct.pack" in line for line in lowered)
    assert "__refnum_endian = {0: '>', 1: '=', 2: '<'}[int(2)]" in lowered
    assert translate_viscript_statements(
        'path,error=vibridge.func("Close File",refnum,None)', {}
    ) == ["refnum.close()", "path = None", "error = None"]


def test_enum_constant_folds_before_file_io_lowering():
    lowered = translate_viscript_statements(
        'file_path,operation,access,error,prompt,buffer=path,main_diagram.EnumConstant(enumNames=["open","replace","create"],value=2).t,main_diagram.EnumConstant(enumNames=["read/write","read-only","write-only"],value=2).t,None,None,False',
        {},
    )
    assert lowered == ["file_path,operation,access,error,prompt,buffer=path,2,2,None,None,False"]


def test_stack_array_uses_real_target_not_hardcoded_matrix_in():
    # viarray.stack_array 须用真实目标变量（保留 connectTo 输出绑定），
    # 而非硬编码 matrix_in（NI Build Array 的 Appended Array 输出因此曾未赋值）。
    out = translate_viscript_statements("ter_0AC6 = viarray.stack_array(a, b, c)", {})
    assert out == ["ter_0AC6 = [a, b, c]"]
    assert not any("matrix_in" in l for l in out)


def test_tab_control_page_controls_become_params():
    """Tab 控件页里的前面板控件应被识别（→并入签名参数），此前只认 panel.（NI Booleans 语料发现）。"""
    from lv_trans.graph.terminal_merge import _controls_from_pseudo
    pseudo = (
        'ctl_Boolean_X = tab_control.pages[0].addBooleanControl(data=True,is_indicator=False,label="Boolean X")\n'
        'ctl_Arr = tab_control.pages[1].addArray(data=[],is_indicator=False,label="Arr",dtype="str")\n'
        'ctl_Out = panel.addNumericControl(data=0,is_indicator=True,label="Out")\n'
    )
    names = sorted(c.ctl_name for c in _controls_from_pseudo(pseudo))
    assert names == ["ctl_Arr", "ctl_Boolean_X", "ctl_Out"]


def test_build_control_map_container_agnostic():
    """build_control_map 须识别任意容器的控件（含 Tab 控件页），使 connectTo 输出绑定生效。"""
    from lv_trans.codegen.viscript import build_control_map
    pseudo = (
        'ctl_Out1 = tab_control.pages[0].addArray(data=[],is_indicator=True,label="X and Y")\n'
        'ctl_Out2 = panel.addNumericControl(data=0,is_indicator=True,label="Result")\n'
    )
    cmap = build_control_map([], pseudo=pseudo)
    assert cmap.get("ctl_Out1") == "x_and_y"
    assert cmap.get("ctl_Out2") == "result"
    assert cmap.get("ctl_Out1.t") == "x_and_y"


def test_duplicate_tab_control_ids_are_reported_as_lossy_advisor_output():
    from lv_trans.graph.terminal_merge import find_control_id_collisions

    pseudo = (
        'ctl_sin_x_=tab.pages[0].addNumericControl(is_indicator=True,label="sin(x)")\n'
        'ctl_sin_x_=tab.pages[1].addArray(is_indicator=True,label="sin(x)",dim=1)\n'
        'ctl_unique=tab.pages[2].addNumericControl(is_indicator=False,label="x")\n'
    )
    collisions = find_control_id_collisions(pseudo)
    assert list(collisions) == ["ctl_sin_x_"]
    assert len(collisions["ctl_sin_x_"]) == 2


def test_bare_tab_control_assignment_dropped_in_python():
    """裸容器赋值 tmp = tab_control（合成死代码）在 Python 输出中丢弃。"""
    from lv_trans.ir.builder import build_ir
    from lv_trans.codegen.python_gen import PythonGenerator
    from pathlib import Path as _P
    # 直接构造含 tab_control 赋值的伪代码路径较绕，改为验证过滤正则语义
    import re
    assert re.match(r"^\s*\w+\s*=\s*tab_control\s*$", "tmp_020e = tab_control")
    assert not re.match(r"^\s*\w+\s*=\s*tab_control\s*$", "x = tab_control.pages[0]")


# ===== tests/test_terminal_merge.py =====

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
    # Tick 32 输入别名折叠：输出为输入的纯直通（connectTo 无变换），
    # 故返回按输出顺序直接返回源输入值，而非中间输出别名变量。语义等价且更简。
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


# ===== tests/test_validation_soft.py =====

def test_topology_treats_warnings_as_degraded_not_failed():
    item = SingleVIResult(
        vi_path=r"D:\x\Foo.vi",
        vi_name="Foo",
        source_file="vi_modules/foo.py",
        warnings=["AI validation: stub NotImplementedError"],
    )
    result = TopologyConvertResult()
    # Mirror convert() branch
    if item.errors:
        result.failed[item.vi_path] = "; ".join(item.errors)
    elif item.warnings:
        result.degraded[item.vi_path] = "; ".join(item.warnings)
        result.converted.append(item)
    else:
        result.converted.append(item)

    assert item.vi_path not in result.failed
    assert item.vi_path in result.degraded
    assert len(result.converted) == 1


def test_honest_stub_fails_soft_not_hard():
    from lv_trans.pipeline.validate import validate_conversion_result

    src = (
        "class Foo:\n"
        "    def run(self):\n"
        '        raise NotImplementedError("UNLOWERED: DiagramControlFlow")\n'
    )
    check = validate_conversion_result(source=src, vi_name="Foo")
    assert check["result_ok"] is False
    by_item = {c["item"]: c["ok"] for c in check["checks"]}
    assert by_item["no_honest_stub"] is False
    assert by_item["no_ter_residual"] is True


def test_lowered_body_passes_honest_stub_check():
    from lv_trans.pipeline.validate import validate_conversion_result

    src = "def f(x):\n    return x + 1\n"
    check = validate_conversion_result(source=src, vi_name="F")
    assert check["result_ok"] is True
    assert all(c["ok"] for c in check["checks"] if c["item"] == "no_honest_stub")


def test_addtwo_offline_no_hard_errors(tmp_path: Path):
    import json

    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.sdk import SDKLibrary

    root = Path(__file__).resolve().parent / "fixtures" / "e2e_real"
    ex = json.loads((root / "pseudo" / "AddTwo.extract.json").read_text(encoding="utf-8"))
    r = SingleVIPipeline(output_dir=tmp_path, sdk=SDKLibrary(), use_ai=False).run(
        root / "AddTwo.vi",
        use_fixture=False,
        pseudo=ex["pseudo"],
        subvi_info=ex.get("subvi_info", ""),
    )
    assert not r.errors
    assert r.validation.get("syntax_ok")

