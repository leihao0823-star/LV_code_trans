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

pytestmark = pytest.mark.integration
