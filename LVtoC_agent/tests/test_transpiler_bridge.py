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

pytestmark = pytest.mark.integration
