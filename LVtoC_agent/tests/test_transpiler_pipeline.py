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
    r = SingleVIPipeline(output_dir=tmp_path, sdk=SDKLibrary(), use_ai=False, ai_client=_offline_ai_client()).run(
        root / "AddTwo.vi",
        use_fixture=False,
        pseudo=ex["pseudo"],
        subvi_info=ex.get("subvi_info", ""),
    )
    assert not r.errors
    assert r.validation.get("syntax_ok")

def _require_c_reviews(monkeypatch, single):
    review = single.run_code_quality_gate

    def checked(**kwargs):
        assert kwargs["target"] == "c"
        return review(**kwargs)

    monkeypatch.setattr(single, "run_code_quality_gate", checked)


@pytest.mark.parametrize("target", [TargetLanguage.PYTHON, TargetLanguage.C])
def test_single_explicit_target_generates_only_requested_artifact(tmp_path, monkeypatch, target):
    import importlib
    from lv_trans.sdk import SDKLibrary

    single = importlib.import_module("lv_trans.pipeline.single_vi")
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    generated = []
    original = single.generate_from_ir
    def generate(module, subvis, requested, **kwargs):
        generated.append(requested)
        return original(module, subvis, requested, **kwargs)
    monkeypatch.setattr(single, "generate_from_ir", generate)
    if target is TargetLanguage.C:
        _require_c_reviews(monkeypatch, single)
        def forbidden(*args, **kwargs):
            pytest.fail("C-only must not enter Python generation review or validation")
        for name in ("validate_conversion_result", "validate_python_file",
                     "exec_python_file", "try_auto_fix", "ai_validate_conversion"):
            monkeypatch.setattr(single, name, forbidden)
    sdk = SDKLibrary()
    pipe = SingleVIPipeline(output_dir=tmp_path / "out", sdk=sdk,
                            use_ai=False, ai_client=_offline_ai_client())
    path = tmp_path / "AddTwo.vi"
    result = pipe.run_target(path, target, pseudo=data["pseudo"],
                             subvi_info=data.get("subvi_info") or "")
    assert generated == [target]
    assert not result.errors
    assert set(result.validation["artifacts"]) == {target.value}
    request, outcome = pipe._application.last_request, pipe._application.last_outcome
    assert request.targets == (target,) and request.options.target is target
    assert [item.target for item in outcome.targets] == [target]
    assert all(ref.target is target for ref in outcome.candidates if ref.role == "candidate")
    artifact = result.validation["artifacts"][target.value]
    assert artifact["compile"] == artifact["runtime"] == "not_run"
    assert artifact["behavior"] == "not_verified"
    assert pipe._application.context.ledger.observation()["stage_attempt"] == (
        3 if target is TargetLanguage.PYTHON else 4)
    assert [stage.stage for stage in pipe._application.stage_results] == (
        ["semantic", "codegen", "review"] if target is TargetLanguage.PYTHON else ["semantic", "codegen", "review", "review"])
    key = str(path.resolve()).lower()
    assert sdk.get_subvi_signature(str(path)) is not None
    if target is TargetLanguage.C:
        assert result.source_file == "" and "python" not in result.registration_facts["artifacts"]
        assert key not in sdk.converted_functions and key not in sdk.converted_python
        assert "syntax_ok" not in result.validation and "ai_validation" not in result.validation
        assert artifact["syntax"] == "not_run"
        assert [check.state for check in outcome.targets[0].checks] == ["not_run"] * 4
        assert not result.registration_facts["ai_identity"]["llm_codegen"]
        assert not (tmp_path / "out" / "vi_modules" / "add_two.py").exists()
    else:
        assert result.source_file == artifact["source_file"]
        assert key in sdk.converted_functions and key in sdk.converted_python
        assert artifact["syntax"] == "passed"

@pytest.mark.parametrize("target", [TargetLanguage.PYTHON, TargetLanguage.C])
def test_single_explicit_target_bytes_match_legacy_target_slot(tmp_path, target):
    from lv_trans.sdk import SDKLibrary

    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    path = tmp_path / "AddTwo.vi"
    old_sdk, new_sdk = SDKLibrary(), SDKLibrary()
    legacy = SingleVIPipeline(output_dir=tmp_path / "legacy", sdk=old_sdk,
                              use_ai=False, ai_client=_offline_ai_client())
    explicit = SingleVIPipeline(output_dir=tmp_path / "explicit", sdk=new_sdk,
                                use_ai=False, ai_client=_offline_ai_client())
    kwargs = dict(pseudo=data["pseudo"], subvi_info=data.get("subvi_info") or "")
    old = legacy.run(path, emit_c=target is TargetLanguage.C, **kwargs)
    new = explicit.run_target(path, target, **kwargs)
    assert not old.errors and not new.errors
    old_artifact = old.validation["artifacts"][target.value]
    new_artifact = new.validation["artifacts"][target.value]
    assert Path(old_artifact["source_file"]).read_bytes() == Path(new_artifact["source_file"]).read_bytes()
    if target is TargetLanguage.C:
        assert Path(old_artifact["header_file"]).read_bytes() == Path(new_artifact["header_file"]).read_bytes()
        assert set(old.validation["artifacts"]) == {"python", "c"}
        assert old.source_file == old.validation["artifacts"]["python"]["source_file"]
        key = str(path.resolve()).lower()
        assert old_sdk.converted_python[key] == Path(old.source_file).read_text(encoding="utf-8")
        assert key not in new_sdk.converted_functions and key not in new_sdk.converted_python
        assert legacy._application.context.ledger.observation()["stage_attempt"] == 6
        assert explicit._application.context.ledger.observation()["stage_attempt"] == 4

@pytest.mark.parametrize("target", ["c", None, 1, True, ("c",), ["c"]])
def test_single_explicit_target_rejects_nonnominal_before_work(tmp_path, target):
    pipe = SingleVIPipeline(output_dir=tmp_path / "out", use_ai=False,
                            ai_client=_offline_ai_client())
    before = pipe._application.context.ledger.observation()
    with pytest.raises(TypeError, match="Expected a TargetLanguage"):
        pipe.run_target(tmp_path / "one.vi", target, pseudo="result = 1")
    assert pipe._application.last_request is None
    assert pipe._application.context.ledger.observation() == before
    assert not (tmp_path / "out").exists()

def test_single_explicit_c_rejects_python_exec_before_work(tmp_path):
    pipe = SingleVIPipeline(output_dir=tmp_path / "out", use_ai=False,
                            ai_client=_offline_ai_client())
    before = pipe._application.context.ledger.observation()
    with pytest.raises(ValueError, match="run_exec requires the Python target"):
        pipe.run_target(tmp_path / "one.vi", TargetLanguage.C, run_exec=True, pseudo="result = 1")
    assert pipe._application.last_request is None
    assert pipe._application.context.ledger.observation() == before
    assert not (tmp_path / "out").exists()

def test_single_explicit_c_unresolved_call_keeps_honest_candidate(tmp_path):
    from lv_trans.sdk import SDKLibrary

    sdk = SDKLibrary()
    pipe = SingleVIPipeline(output_dir=tmp_path / "out", sdk=sdk,
                            use_ai=False, ai_client=_offline_ai_client())
    result = pipe.run_target(tmp_path / "Caller.vi", TargetLanguage.C,
                             pseudo='result = vibridge.subvi(r"Missing.vi")')
    artifact = result.validation["artifacts"]["c"]
    assert result.validation["unlowered"] and result.warnings
    assert artifact["compile"] == artifact["runtime"] == artifact["syntax"] == "not_run"
    assert artifact["behavior"] == "not_verified"
    assert pipe._application.last_outcome.targets[0].status != "success"
    assert not sdk.converted_functions and not sdk.converted_python
    assert sdk.get_converted_function("Missing.vi") is None

@pytest.mark.parametrize("existing_rich", [False, True])
def test_sdk_signature_only_keeps_implementation_tables_and_richer_declaration(tmp_path, existing_rich):
    from copy import deepcopy
    from lv_trans.sdk import SDKLibrary
    from lv_trans.sdk.library import SubVISignature, ParamSignature

    sdk = SDKLibrary()
    path = str(tmp_path / "one.vi")
    key = str(Path(path).resolve()).lower()
    sdk.converted_functions[key] = {"function_name": "existing_python"}
    sdk.converted_python[key] = "def existing_python(): return 1"
    before_functions, before_python = deepcopy(sdk.converted_functions), dict(sdk.converted_python)
    existing = SubVISignature(path, params=[ParamSignature("x", "x", "DBL")]) if existing_rich else None
    if existing is not None:
        sdk.subvi_signatures[key] = existing
    sdk.add_converted_signature(path, {"params": [], "returns": [], "target_abis": {"c": "candidate"}})
    assert sdk.converted_functions == before_functions and sdk.converted_python == before_python
    if existing_rich:
        assert sdk.subvi_signatures[key] is existing
    else:
        assert sdk.subvi_signatures[key].target_abis == {"c": "candidate"}

def test_sdk_legacy_registration_still_writes_implementations_before_signature(tmp_path, monkeypatch):
    from lv_trans.sdk import SDKLibrary

    sdk = SDKLibrary()
    path = str(tmp_path / "one.vi")
    key = str(Path(path).resolve()).lower()
    metadata = {"function_name": "one", "params": [], "returns": []}
    events = []
    original = SDKLibrary._store_converted_signature
    def signature(self, requested_path, ir, canonical_key):
        assert requested_path == path and ir is metadata and canonical_key == key
        assert self.converted_functions[key] is metadata
        assert self.converted_python[key] == "source"
        events.append("signature")
        return original(self, requested_path, ir, canonical_key)
    monkeypatch.setattr(SDKLibrary, "_store_converted_signature", signature)
    sdk.add_converted_vi(path, metadata, "source")
    assert events == ["signature"] and sdk.subvi_signatures[key].path == path

def test_single_explicit_c_signature_error_propagates_once(tmp_path, monkeypatch):
    from lv_trans.sdk import SDKLibrary

    sdk = SDKLibrary()
    pipe = SingleVIPipeline(output_dir=tmp_path / "out", sdk=sdk,
                            use_ai=False, ai_client=_offline_ai_client())
    failure, calls = RuntimeError("owned signature failure"), []
    def fail(*args):
        calls.append(True)
        raise failure
    monkeypatch.setattr(sdk, "add_converted_signature", fail)
    with pytest.raises(RuntimeError) as raised:
        pipe.run_target(tmp_path / "one.vi", TargetLanguage.C, pseudo="result = 1")
    assert raised.value is failure and calls == [True]
    assert not sdk.converted_functions and not sdk.converted_python

@pytest.mark.parametrize("kind", ["legacy", "signature_only"])
def test_sdk_signature_paths_resolve_once_and_share_same_canonical_key(tmp_path, monkeypatch, kind):
    import importlib
    from lv_trans.sdk import SDKLibrary

    module = importlib.import_module("lv_trans.sdk.library")
    resolved = tmp_path / "first.vi"
    calls = []
    class PathProbe:
        def __init__(self, value):
            assert value == "requested.vi"
        def resolve(self):
            calls.append(True)
            return resolved if len(calls) == 1 else tmp_path / "changed.vi"
    monkeypatch.setattr(module, "Path", PathProbe)
    sdk = SDKLibrary()
    metadata = {"params": [], "returns": []}
    if kind == "legacy":
        sdk.add_converted_vi("requested.vi", metadata, "source")
        assert set(sdk.converted_functions) == set(sdk.converted_python) == {str(resolved).lower()}
    else:
        sdk.add_converted_signature("requested.vi", metadata)
        assert not sdk.converted_functions and not sdk.converted_python
    assert calls == [True] and set(sdk.subvi_signatures) == {str(resolved).lower()}

def test_single_explicit_c_with_synthetic_enabled_ai_keeps_semantic_not_python_work(tmp_path, monkeypatch):
    import importlib
    single = importlib.import_module("lv_trans.pipeline.single_vi")
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    client = AiClient(AiConfig(enabled=True, api_key="synthetic-offline-target-test"))
    calls, generated = [], []
    monkeypatch.setattr(client, "chat_json", lambda *a, **k: calls.append("synthetic_semantic") or {})
    _require_c_reviews(monkeypatch, single)
    original_prepare, original_generate = single.prepare_vi, single.generate_from_ir
    def prepare(*args, **kwargs):
        assert callable(kwargs["ai_fn"])
        calls.append("prepare")
        return original_prepare(*args, **kwargs)
    def generate(module, subvis, target, **kwargs):
        generated.append(target)
        assert target is TargetLanguage.C and kwargs["use_llm"] is False
        assert kwargs["ai_client"] is pipe._application.model_runtime.client
        return original_generate(module, subvis, target, **kwargs)
    def forbidden(*args, **kwargs):
        pytest.fail("C-only cannot enter Python gate, execution or AI result review")
    monkeypatch.setattr(single, "prepare_vi", prepare)
    monkeypatch.setattr(single, "generate_from_ir", generate)
    for name in ("validate_conversion_result", "validate_python_file",
                 "exec_python_file", "try_auto_fix", "ai_validate_conversion"):
        monkeypatch.setattr(single, name, forbidden)
    pipe = SingleVIPipeline(output_dir=tmp_path / "out", use_ai=True, ai_client=client)
    result = pipe.run_target(tmp_path / "AddTwo.vi", TargetLanguage.C,
                             pseudo=data["pseudo"], subvi_info=data.get("subvi_info") or "")
    assert calls.count("prepare") == 1 and generated == [TargetLanguage.C]
    assert not result.errors and not result.registration_facts["ai_identity"]["llm_codegen"]
    assert pipe._application.model_runtime.effective
    assert [stage.stage for stage in pipe._application.stage_results] == ["semantic", "codegen", "review", "review"]
    assert pipe._application.context.ledger.observation()["stage_attempt"] == 4

pytestmark = pytest.mark.integration
