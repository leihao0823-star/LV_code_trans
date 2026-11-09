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

def test_compact_sdk_filenames_preserve_long_vi_identity_and_code(tmp_path):
    sdk = SDKLibrary()
    paths = [str(tmp_path / folder / (("Long_VI_" * 24) + ".vi"))
             for folder in ("first", "second")]
    for path in paths:
        sdk.add_converted_vi(path, IR, CODE)
    out = tmp_path / "compact"
    sdk.save(out, compact_filenames=True)
    assert all(len(path.stem) == 19 for path in (out / "converted_python").glob("*.py"))
    assert len(list((out / "converted_python").glob("*.py"))) == 2
    loaded = SDKLibrary.load(out)
    assert loaded.converted_python == sdk.converted_python
    assert loaded.converted_functions == sdk.converted_functions
    for path in paths:
        assert loaded.get_subvi_signature(path) == sdk.get_subvi_signature(path)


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
    r1 = SingleVIPipeline(output_dir=tmp_path / "p1", sdk=sdk1, use_ai=False, ai_client=_offline_ai_client()).run(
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
    r2 = SingleVIPipeline(output_dir=tmp_path / "p2", sdk=sdk2, use_ai=False, ai_client=_offline_ai_client()).run(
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

IR_flow = {"params": [{"name": "x", "type": "F64"}], "returns": [{"name": "y"}]}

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

def test_sdk_merge_coherent_global_literal_scope_attribute_and_keyword():
    from types import SimpleNamespace
    code = ('message="Mode"\n# Mode stays literal\n'
            'def use():\n    return Mode.A\n'
            'def local(Mode):\n    return Mode\n'
            'def attr(holder):\n    return holder.Mode\n'
            'def keyword_call(call):\n    return call(Mode="Mode")\n')
    base = SDKLibrary(enums={"Mode": {"A": 0}})
    incoming = SDKLibrary(enums={"Mode": {"A": 9}}, helper_functions={"h": code})
    report = base.merge(incoming)
    changed = base.helper_functions["h"]
    assert 'message="Mode"\n# Mode stays literal\n' in changed
    namespace = {report.renamed["Mode"]: SimpleNamespace(A=9)}
    exec(compile(changed, "<controlled-sdk-bindings>", "exec"), namespace)
    assert namespace["use"]() == 9
    assert namespace["local"](Mode=7) == 7
    assert namespace["attr"](SimpleNamespace(Mode=8)) == 8
    assert namespace["keyword_call"](lambda **kwargs: kwargs) == {"Mode": "Mode"}

@pytest.mark.parametrize("code, expected", [
    ("def f(Mode=Mode.A):\n    return Mode\n",
     "def f(Mode=Mode_2.A):\n    return Mode\n"),
    ("def f(values):\n    return [Mode.A+x for x in values], [Mode for Mode in values]\n",
     "def f(values):\n    return [Mode_2.A+x for x in values], [Mode for Mode in values]\n"),
    ("def outer(Mode):\n    def inner():\n        return Mode\n    return inner()\n",
     "def outer(Mode):\n    def inner():\n        return Mode\n    return inner()\n"),
    ('π="Mode"; value=Mode.A\n', 'π="Mode"; value=Mode_2.A\n'),
])
def test_sdk_merge_reference_resolution_uses_actual_python_scope_and_utf8(code, expected):
    assert rewrite_renamed_references(code, {"Mode": "Mode_2"}) == expected

def test_sdk_merge_reference_map_is_simultaneous():
    assert rewrite_renamed_references("a=Mode.A; b=Mode_2.B\n",
                                     {"Mode": "Mode_2", "Mode_2": "Mode_3"}) == "a=Mode_2.A; b=Mode_3.B\n"

@pytest.mark.parametrize("source", [
    "def f():\n    return eval('Mode.A')\n",
    "from sdk.enums import Mode\nvalue=Mode.A\n",
    "from elsewhere import *\nvalue=Mode.A\n",
    "def f(value: 'Mode'):\n    return value\n",
    "def f():\n    global Mode\n    Mode=1\n",
    "def broken(:\n    return Mode.A\n",
])
def test_sdk_merge_ambiguous_references_refuse_before_destination_changes(source):
    from dataclasses import asdict
    from lv_trans.sdk.merge import SDKMergeError
    base = SDKLibrary(enums={"Mode": {"A": 0}})
    incoming = SDKLibrary(enums={"Mode": {"A": 9}}, helper_functions={"h": source})
    before, fields_before = asdict(base), tuple(vars(base).values())
    with pytest.raises(SDKMergeError):
        base.merge(incoming)
    assert asdict(base) == before
    assert tuple(vars(base).values()) == fields_before
    assert base.publication_owner() is None

def test_sdk_merge_metadata_is_detached_and_only_snapshot_names_change():
    from lv_trans.sdk.library import SubVISignature, ParamSignature
    details = {"kind": "Cluster", "fields": [{"name": "Mode", "type": {"kind": "I32"}}]}
    signature = SubVISignature("Leaf.vi", description="Mode",
        params=[ParamSignature("Mode", label="Mode", type_name="I32", default_value=["Mode"],
                               type_details=details)], enums={"Mode": {"A": 9}})
    ir = {"params": [{"name": "Mode", "type": "I32"}], "description": "Mode", "source_line": "Mode.A"}
    incoming = SDKLibrary(enums={"Mode": {"A": 9}}, subvi_signatures={"leaf": signature},
                          converted_functions={"leaf": ir}, converted_python={"leaf": "def leaf():\n    return Mode.A\n"})
    base = SDKLibrary(enums={"Mode": {"A": 0}})
    report = base.merge(incoming)
    target = base.subvi_signatures["leaf"]
    assert list(target.enums) == [report.renamed["Mode"]]
    assert target.params[0].name == target.params[0].label == target.description == "Mode"
    assert target.params[0].default_value == ["Mode"]
    assert target.params[0].type_details == details
    assert base.converted_functions["leaf"] == ir
    signature.params[0].default_value.append("changed")
    signature.params[0].type_details["fields"][0]["name"] = "changed"
    ir["params"][0]["name"] = "changed"
    assert target.params[0].default_value == ["Mode"]
    assert target.params[0].type_details["fields"][0]["name"] == "Mode"
    assert base.converted_functions["leaf"]["params"][0]["name"] == "Mode"

def test_sdk_merge_invalid_material_does_not_leave_partial_declarations():
    from dataclasses import asdict
    from lv_trans.sdk.merge import SDKMergeError
    base = SDKLibrary(enums={"Mode": {"A": 0}})
    before = asdict(base)
    with pytest.raises(SDKMergeError, match="unsupported_sdk_code"):
        base.merge(SDKLibrary(enums={"Mode": {"A": 9}}, helper_functions={"bad": 17}))
    assert asdict(base) == before

def test_sdk_merge_existing_winner_record_identity_and_input_are_preserved():
    signature = SubVISignature("Leaf.vi", params=[ParamSignature("x")])
    ir = {"params": [{"name": "x", "type": "I32"}]}
    base = SDKLibrary(subvi_signatures={"leaf": signature}, converted_functions={"leaf": ir})
    incoming = SDKLibrary(subvi_signatures={"leaf": SubVISignature("Leaf.vi", params=[ParamSignature("other")])},
                          converted_functions={"leaf": {"params": []}})
    report = base.merge(incoming)
    assert base.subvi_signatures["leaf"] is signature
    assert base.converted_functions["leaf"] is ir
    assert {item["resolution"] for item in report.conflicts} == {"kept_existing"}

def test_sdk_merge_shared_backflow_seed_and_formal_cli_preserve_bindings(tmp_path, monkeypatch, capsys):
    from scripts import merge_sdk
    shared, project = tmp_path / "shared", tmp_path / "project"
    base = SDKLibrary(enums={"Mode": {"A": 0}})
    merge_sdk_into_shared(base, shared)
    incoming = SDKLibrary(enums={"Mode": {"A": 9}},
        helper_functions={"h": 'text="Mode"\ndef helper(Mode):\n    return Mode\n'})
    incoming.add_converted_vi(str(tmp_path / "Leaf.vi"), {"params": [], "returns": []},
                              "def leaf():\n    return Mode.A\n")
    incoming.save(project)
    monkeypatch.setattr(sys, "argv", ["merge_sdk.py", str(shared), str(project), "--dry-run"])
    before = {p.relative_to(shared).as_posix(): p.read_bytes() for p in shared.rglob("*") if p.is_file()}
    assert merge_sdk.main() == 0
    capsys.readouterr()
    assert before == {p.relative_to(shared).as_posix(): p.read_bytes() for p in shared.rglob("*") if p.is_file()}
    monkeypatch.setattr(sys, "argv", ["merge_sdk.py", str(shared), str(project)])
    assert merge_sdk.main() == 0
    text = capsys.readouterr().out
    assert '"saved": true' in text
    loaded = SDKLibrary.load(shared)
    assert 'text="Mode"' in loaded.helper_functions["__bundle__"]
    assert "def helper(Mode):" in loaded.helper_functions["__bundle__"]
    assert any("return Mode_2.A" in code for code in loaded.converted_python.values())
    seeded = SDKLibrary()
    report = seed_sdk_from_shared(seeded, shared)
    assert report.added_functions == 1
    assert seeded.enums == loaded.enums
    assert seeded.converted_python == loaded.converted_python
    back = merge_sdk_into_shared(seeded, shared)
    assert back.added_functions == 0
    assert not (shared / ".lock").exists()

@pytest.mark.parametrize("conflict", ["enum", "cluster"])
def test_sdk_merge_same_name_kinds_cannot_diverge_when_only_one_is_renamed(conflict):
    from dataclasses import asdict
    from lv_trans.sdk.merge import SDKMergeError
    incoming = SDKLibrary(enums={"Status": {"A": 9}}, clusters={"Status": {"x": "I32"}},
                          helper_functions={"h": "def make():\n    return Status()\n"})
    base = SDKLibrary(enums={"Status": {"A": 0}}) if conflict == "enum" else SDKLibrary(clusters={"Status": {"x": "F64"}})
    before = asdict(base)
    with pytest.raises(SDKMergeError, match="ambiguous_type_namespace"):
        base.merge(incoming)
    assert asdict(base) == before

@pytest.mark.parametrize("source", [
    "def use(Mode_2):\n    return Mode.A\n",
    "def outer(Mode_2):\n    def use():\n        return Mode.A\n    return use()\n",
    "def use(values):\n    return [Mode.A for Mode_2 in values]\n",
    "Mode_2=7\nvalue=Mode.A\n",
    "value=Mode.A\nMode=7\n",
    "def use(value=Mode.A):\n    return value\nMode=7\n",
])
def test_sdk_merge_rename_capture_and_module_binding_timing_refuse(source):
    from lv_trans.sdk.merge import SDKMergeError
    with pytest.raises(SDKMergeError):
        rewrite_renamed_references(source, {"Mode": "Mode_2"})

@pytest.mark.parametrize("location", ["expression", "call_args", "outputs"])
def test_sdk_merge_typed_ir_unknown_namespace_is_not_silently_retained(location):
    from dataclasses import asdict
    from lv_trans.sdk.merge import SDKMergeError
    expression = {"op": "symbol", "name": "Mode", "args": [],
                  "type": {"kind": "I32", "element_type": None, "fields": [], "rank": None, "shape": []}}
    ir = {"params": [], "body": []}
    if location == "expression":
        ir["body"] = [{"kind": "assign", "attrs": {"target": "v", "expression": expression}}]
    elif location == "call_args":
        ir["body"] = [{"kind": "call", "attrs": {"call_expression": {"function": "helper", "args": [expression]}}}]
    else:
        ir["execution_outputs"] = {"result": expression}
    incoming = SDKLibrary(enums={"Mode": {"A": 9}}, converted_functions={"leaf": ir},
                          converted_python={"leaf": "def leaf():\n    return Mode.A\n"})
    base = SDKLibrary(enums={"Mode": {"A": 0}})
    before = asdict(base)
    with pytest.raises(SDKMergeError, match="unmodelled_ir_expression_reference"):
        base.merge(incoming)
    assert asdict(base) == before

@pytest.mark.parametrize("source", [
    "from sdk import enums as E\ndef use():\n    return E.Mode.A\n",
    "from . import enums as E\ndef use():\n    return E.Mode.A\n",
    "import project.sdk.enums as E\ndef use():\n    return E.Mode.A\n",
])
def test_sdk_merge_namespace_aliases_refuse_atomic_rename(source):
    from dataclasses import asdict
    from lv_trans.sdk.merge import SDKMergeError
    base = SDKLibrary(enums={"Mode": {"A": 0}})
    before = asdict(base)
    with pytest.raises(SDKMergeError, match="ambiguous_sdk_import"):
        base.merge(SDKLibrary(enums={"Mode": {"A": 9}}, helper_functions={"h": source}))
    assert asdict(base) == before

@pytest.mark.parametrize("existing", [False, True])
def test_sdk_merge_final_helper_module_cannot_capture_incoming_reference(existing):
    from dataclasses import asdict
    from lv_trans.sdk.merge import SDKMergeError
    base = SDKLibrary(enums={"Mode": {"A": 0}}, helper_functions={"a": "Mode_2=7\n"} if existing else {})
    helpers = {"b": "def use():\n    return Mode.A\n"}
    if not existing:
        helpers["a"] = "Mode_2=7\n"
    before = asdict(base)
    with pytest.raises(SDKMergeError, match="renamed_reference_captured"):
        base.merge(SDKLibrary(enums={"Mode": {"A": 9}}, helper_functions=helpers))
    assert asdict(base) == before

@pytest.mark.parametrize("location", ["initial", "bounds", "selector"])
def test_sdk_merge_structured_ir_expression_reference_is_not_ignored(location):
    from lv_trans.sdk.merge import SDKMergeError
    from dataclasses import asdict
    value = {"op": "symbol", "name": "Mode", "args": [], "type": {"kind": "I32"}}
    attrs = {"states": [{"target": "state", "initial": value}], "bounds": []} if location == "initial" else {
        "bounds": [value]} if location == "bounds" else {"selector_expression": value}
    ir = {"body": [{"kind": "for" if location != "selector" else "case", "attrs": attrs}]}
    base = SDKLibrary(enums={"Mode": {"A": 0}})
    before = asdict(base)
    with pytest.raises(SDKMergeError, match="unmodelled_ir_expression_reference"):
        base.merge(SDKLibrary(enums={"Mode": {"A": 9}}, converted_functions={"leaf": ir},
                             converted_python={"leaf": "def leaf():\n    return Mode.A\n"}))
    assert asdict(base) == before

def test_sdk_merge_known_ir_parameter_text_is_not_an_sdk_type_reference():
    ir = {"params": [{"name": "Mode", "type": "I32"}],
          "body": [{"kind": "assign", "attrs": {"target": "x", "value": "Mode + 1"}}]}
    base = SDKLibrary(enums={"Mode": {"A": 0}})
    base.merge(SDKLibrary(enums={"Mode": {"A": 9}}, converted_functions={"leaf": ir},
                         converted_python={"leaf": "def leaf(Mode):\n    return Mode + 1\n"}))
    assert base.converted_functions["leaf"] == ir
    assert "def leaf(Mode):" in base.converted_python["leaf"]

def test_sdk_merge_shared_existing_helper_keeps_its_original_enum_reference():
    base = SDKLibrary(enums={"Mode": {"A": 0}},
                      helper_functions={"old": "def old():\n    return Mode.A\n"})
    report = base.merge(SDKLibrary(enums={"Mode": {"A": 9}},
                        helper_functions={"new": "def new():\n    return Mode.A\n"}))
    assert base.helper_functions["old"] == "def old():\n    return Mode.A\n"
    assert "return " + report.renamed["Mode"] + ".A" in base.helper_functions["new"]

def test_sdk_merge_existing_winner_local_name_does_not_block_incoming_global():
    base = SDKLibrary(enums={"Mode": {"A": 0}},
                      helper_functions={"old": "def old(Mode_2):\n    return Mode_2\n"})
    report = base.merge(SDKLibrary(enums={"Mode": {"A": 9}},
                        helper_functions={"new": "def new():\n    return Mode.A\n"}))
    assert base.helper_functions["old"] == "def old(Mode_2):\n    return Mode_2\n"
    assert "return " + report.renamed["Mode"] + ".A" in base.helper_functions["new"]

def test_sdk_merge_existing_winner_global_writer_cannot_capture_new_reference():
    from lv_trans.sdk.merge import SDKMergeError
    base = SDKLibrary(enums={"Mode": {"A": 0}},
        helper_functions={"old": "def reset():\n    global Mode_2\n    Mode_2=7\n"})
    with pytest.raises(SDKMergeError, match="renamed_reference_captured"):
        base.merge(SDKLibrary(enums={"Mode": {"A": 9}},
                             helper_functions={"new": "def new():\n    return Mode.A\n"}))

@pytest.mark.parametrize("node", [
    {"kind": "return", "attrs": {}, "source_line": "return Mode.A"},
    {"kind": "assign", "attrs": {"target": "x", "value": "1"}, "source_line": "x = Mode.A"},
])
def test_sdk_merge_actual_legacy_source_line_priority_requires_namespace_consistency(node):
    from lv_trans.sdk.merge import SDKMergeError
    from dataclasses import asdict
    base = SDKLibrary(enums={"Mode": {"A": 0}})
    before = asdict(base)
    with pytest.raises(SDKMergeError, match="unmodelled_ir_source_reference"):
        base.merge(SDKLibrary(enums={"Mode": {"A": 9}}, converted_functions={"leaf": {"body": [node]}},
                             converted_python={"leaf": "def leaf():\n    return Mode.A\n"}))
    assert asdict(base) == before

def test_sdk_merge_existing_global_namespace_import_is_seen_by_incoming_helper():
    from lv_trans.sdk.merge import SDKMergeError
    base = SDKLibrary(enums={"Mode": {"A": 0}},
        helper_functions={"old": "def reset():\n    global E\n    from sdk import enums as E\nreset()\n"})
    with pytest.raises(SDKMergeError, match="ambiguous_sdk_namespace_reference"):
        base.merge(SDKLibrary(enums={"Mode": {"A": 9}},
                             helper_functions={"new": "def new():\n    return E.Mode.A\n"}))

def test_sdk_merge_function_local_namespace_does_not_pollute_root_parameter_binding():
    base = SDKLibrary(enums={"Mode": {"A": 0}},
        helper_functions={"old": "def local():\n    from sdk import enums as E\n    return E.Mode.A\n"})
    source = "def new(E):\n    return E.Mode\n"
    base.merge(SDKLibrary(enums={"Mode": {"A": 9}}, helper_functions={"new": source}))
    assert base.helper_functions["new"] == source

def test_sdk_merge_formal_cli_refusal_preserves_existing_shared_files(tmp_path, monkeypatch):
    from scripts import merge_sdk
    from lv_trans.sdk.merge import SDKMergeError
    shared, project = tmp_path / "shared", tmp_path / "project"
    base = SDKLibrary(enums={"Mode": {"A": 0}})
    base.save(shared)
    base.write_bundle_files(shared)
    SDKLibrary(enums={"Mode": {"A": 9}},
               helper_functions={"h": "def helper():\n    return eval('Mode.A')\n"}).save(project)
    before = {p.relative_to(shared).as_posix(): p.read_bytes() for p in shared.rglob("*") if p.is_file()}
    monkeypatch.setattr(sys, "argv", ["merge_sdk.py", str(shared), str(project)])
    with pytest.raises(SDKMergeError, match="dynamic_sdk_binding"):
        merge_sdk.main()
    assert before == {p.relative_to(shared).as_posix(): p.read_bytes() for p in shared.rglob("*") if p.is_file()}
    assert not (shared / ".lock").exists()

def test_sdk_merge_opaque_copy_hooks_are_never_invoked():
    from lv_trans.sdk.merge import SDKMergeError
    calls = []
    class Opaque:
        def __deepcopy__(self, memo):
            calls.append(True)
            raise AssertionError("copy hook must not run")
    incoming = SDKLibrary(subvi_signatures={"leaf": SubVISignature("Leaf.vi",
                          params=[ParamSignature("x", default_value=Opaque())])})
    base = SDKLibrary()
    with pytest.raises(SDKMergeError, match="unsupported_sdk_material"):
        base.merge(incoming)
    assert not calls and not base.subvi_signatures

@pytest.mark.parametrize("source", [
    "from builtins import eval as run\ndef use():\n    return run('Mode.A')\n",
    "import builtins as B\ndef use():\n    return B.eval('Mode.A')\n",
    "run=eval\ndef use():\n    return run('Mode.A')\n",
    "run=eval\neval=0\ndef use():\n    return run('Mode.A')\n",
])
def test_sdk_merge_known_dynamic_binding_aliases_refuse_before_commit(source):
    from dataclasses import asdict
    from lv_trans.sdk.merge import SDKMergeError
    base = SDKLibrary(enums={"Mode": {"A": 0}})
    before = asdict(base)
    with pytest.raises(SDKMergeError, match="dynamic_sdk_binding"):
        base.merge(SDKLibrary(enums={"Mode": {"A": 9}}, helper_functions={"h": source}))
    assert asdict(base) == before

def test_sdk_merge_local_callback_named_eval_is_not_a_builtin_namespace_access():
    source = "def use(eval):\n    return eval(3)\n"
    assert rewrite_renamed_references(source, {"Mode": "Mode_2"}) == source

@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_sdk_registry_snapshot_preserves_utf8_and_universal_newlines(tmp_path, newline):
    from lv_trans.registry.sdk_bridge import sdk_from_registry
    vi, source = tmp_path / "Leaf.vi", tmp_path / "leaf.py"
    expected = '# 中文\nmessage="literal\\\\r"\ndef leaf():\n    return 2\n'
    source.write_bytes(expected.replace("\n", newline).encode("utf-8"))
    registry = _sdk_registry(tmp_path, vi, source)
    sdk = sdk_from_registry(registry)
    key = str(vi.resolve()).lower()
    assert sdk.converted_python[key] == expected
    assert sdk.subvi_signatures[key].path == str(vi)
    assert sdk.converted_functions[key]["target_abis"] == {"python": "scalar-or-ordered-tuple-v1"}

@pytest.mark.parametrize("role", ["source", "ir"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_sdk_registry_snapshot_rejects_bytes_changed_at_actual_read(tmp_path, monkeypatch, role, when):
    from lv_trans.registry import sdk_bridge
    vi, source = tmp_path / "Leaf.vi", tmp_path / "leaf.py"
    source.write_text("def leaf():\n    return 2\n", encoding="utf-8")
    registry = _sdk_registry(tmp_path, vi, source)
    record = registry.get_by_path(vi)
    watched = source if role == "source" else Path(record.ir_file)
    sdk = SDKLibrary()
    sdk.add_converted_vi(str(vi), {"params": [], "returns": []}, "old code")
    key = str(vi.resolve()).lower()
    before = (sdk.converted_functions[key], sdk.converted_python[key], sdk.subvi_signatures[key])
    original, calls = sdk_bridge._snapshot_file, []
    def capture(path, **kwargs):
        if path != watched or calls:
            return original(path, **kwargs)
        calls.append(True)
        if when == "before":
            watched.write_bytes(b"changed bytes")
        result = original(path, **kwargs)
        if when == "after":
            watched.write_bytes(b"changed bytes")
        return result
    monkeypatch.setattr(sdk_bridge, "_snapshot_file", capture)
    sync_sdk_from_registry(sdk, registry)
    assert calls == [True]
    assert sdk.converted_functions[key] is before[0]
    assert sdk.converted_python[key] == before[1]
    assert sdk.subvi_signatures[key] is before[2]

@pytest.mark.parametrize("change", ["qualified", "policy", "manifest", "record", "target"])
def test_sdk_registry_snapshot_rechecks_record_and_never_regrants_revoked_membership(tmp_path, monkeypatch, change):
    from dataclasses import replace
    from lv_trans.registry import sdk_bridge
    vi, source = tmp_path / "Leaf.vi", tmp_path / "leaf.py"
    source.write_text("def leaf():\n    return 2\n", encoding="utf-8")
    registry = _sdk_registry(tmp_path, vi, source)
    record = registry.get_by_path(vi)
    original, changed = sdk_bridge._snapshot_file, []
    def capture(path, **kwargs):
        result = original(path, **kwargs)
        if path == source and not changed:
            changed.append(True)
            if change == "qualified":
                registry.qualified_keys.clear()
            elif change == "policy":
                record.generation_policy = "changed-policy"
            elif change == "manifest":
                record.manifest["source"]["sha256"] = "0" * 64
            elif change == "record":
                registry._by_path[record.path_key] = replace(record)
            else:
                registry.target = TargetLanguage.C
        return result
    monkeypatch.setattr(sdk_bridge, "_snapshot_file", capture)
    sdk = SDKLibrary()
    sync_sdk_from_registry(sdk, registry)
    key = str(vi.resolve()).lower()
    assert changed and key in sdk.converted_functions
    assert key not in sdk.converted_python and key not in sdk.subvi_signatures
    if change == "qualified":
        assert not registry.qualified_keys

@pytest.mark.parametrize("failure", ["utf8", "json", "ir_path", "signature"])
def test_sdk_registry_snapshot_invalid_material_preserves_existing_implementation(tmp_path, failure):
    from lv_trans.batch.freshness import ManifestFile
    vi, source = tmp_path / "Leaf.vi", tmp_path / "leaf.py"
    source.write_bytes(b"\xff" if failure == "utf8" else b"def leaf():\n    return 2\n")
    registry = _sdk_registry(tmp_path, vi, source)
    rec = registry.get_by_path(vi)
    if failure in ("json", "ir_path"):
        raw = b"{bad" if failure == "json" else json.dumps({"vi_path": str(tmp_path / "Other.vi")}).encode()
        Path(rec.ir_file).write_bytes(raw)
        rec.manifest["ir"] = ManifestFile.capture(Path(rec.ir_file)).to_dict()
    sdk = SDKLibrary()
    sdk.add_converted_vi(str(vi), {"params": [], "returns": []}, "old code")
    key = str(vi.resolve()).lower()
    if failure == "signature":
        sdk.converted_functions[key]["params"] = [17]
    before = (sdk.converted_functions[key], sdk.converted_python[key], sdk.subvi_signatures[key])
    sync_sdk_from_registry(sdk, registry)
    assert sdk.converted_functions[key] is before[0]
    assert sdk.converted_python[key] == before[1]
    assert sdk.subvi_signatures[key] is before[2]

def test_sdk_registry_snapshot_registration_exception_restores_all_three_entries(tmp_path, monkeypatch):
    vi, source = tmp_path / "Leaf.vi", tmp_path / "leaf.py"
    source.write_text("def leaf():\n    return 2\n", encoding="utf-8")
    registry = _sdk_registry(tmp_path, vi, source)
    sdk = SDKLibrary()
    sdk.add_converted_vi(str(vi), {"params": [], "returns": []}, "old code")
    key = str(vi.resolve()).lower()
    before = (sdk.converted_functions[key], sdk.converted_python[key], sdk.subvi_signatures[key])
    error = KeyboardInterrupt("controlled registration failure")
    def fail(self, *args):
        raise error
    monkeypatch.setattr(SDKLibrary, "_store_converted_signature", fail)
    with pytest.raises(KeyboardInterrupt) as caught:
        sync_sdk_from_registry(sdk, registry)
    assert caught.value is error
    assert sdk.converted_functions[key] is before[0]
    assert sdk.converted_python[key] == before[1]
    assert sdk.subvi_signatures[key] is before[2]

def test_sdk_registry_snapshot_never_calls_opaque_copy_or_serialization_hooks(tmp_path):
    vi, source = tmp_path / "Leaf.vi", tmp_path / "leaf.py"
    source.write_text("def leaf():\n    return 2\n", encoding="utf-8")
    registry = _sdk_registry(tmp_path, vi, source)
    called = []
    class Opaque:
        def __deepcopy__(self, memo):
            called.append("copy")
            raise AssertionError("copy hook")
        def __iter__(self):
            called.append("iterate")
            raise AssertionError("iteration hook")
    registry.get_by_path(vi).artifact["opaque"] = Opaque()
    sdk = SDKLibrary()
    sync_sdk_from_registry(sdk, registry)
    assert not called and not sdk.converted_python and not sdk.subvi_signatures

@pytest.mark.parametrize("window", [1, 2])
def test_sdk_registry_snapshot_revocation_inside_actual_freshness_io_is_not_regranted(tmp_path, monkeypatch, window):
    from lv_trans.batch.freshness import SourceIdentity
    from lv_trans.registry import sdk_bridge
    vi, source = tmp_path / "Leaf.vi", tmp_path / "leaf.py"
    source.write_text("def leaf():\n    return 2\n", encoding="utf-8")
    registry = _sdk_registry(tmp_path, vi, source)
    state = {"fresh": 0, "revoked": False}
    original_fresh, original_capture = sdk_bridge._fresh, SourceIdentity.capture
    def fresh(*args):
        state["fresh"] += 1
        return original_fresh(*args)
    def capture(cls, path):
        if Path(path) == vi and state["fresh"] == window and not state["revoked"]:
            state["revoked"] = True
            registry.qualified_keys.clear()
        return original_capture(path)
    monkeypatch.setattr(sdk_bridge, "_fresh", fresh)
    monkeypatch.setattr(SourceIdentity, "capture", classmethod(capture))
    sdk = SDKLibrary()
    sync_sdk_from_registry(sdk, registry)
    assert state["revoked"] and not registry.qualified_keys
    assert not sdk.converted_python and not sdk.subvi_signatures

def test_sdk_registry_snapshot_default_freshness_can_requalify_but_bridge_check_cannot(tmp_path):
    from lv_trans.registry import sdk_bridge
    vi, source = tmp_path / "Leaf.vi", tmp_path / "leaf.py"
    source.write_text("def leaf():\n    return 2\n", encoding="utf-8")
    registry = _sdk_registry(tmp_path, vi, source)
    rec = registry.get_by_path(vi)
    registry.qualified_keys.clear()
    assert sdk_bridge._fresh(registry, rec).eligible
    assert not registry.qualified_keys
    result = registry.check_freshness(vi, ir_hash=rec.ir_hash, interface_hash=rec.interface_hash,
        semantic_hash=rec.semantic_hash, dep_keys=list(rec.dep_hashes), dep_hashes=rec.dep_hashes,
        source_identity=rec.source_identity, semantic_state=rec.semantic_state,
        generation_policy=rec.generation_policy, mode=rec.mode,
        component_fingerprint=rec.component_fingerprint,
        exported_dependency_fingerprint=rec.exported_dependency_fingerprint,
        target_entry_hash=rec.target_entry_hash)
    assert result.eligible and rec.path_key in registry.qualified_keys
    source.write_text("changed", encoding="utf-8")
    assert not sdk_bridge._fresh(registry, rec).eligible
    assert not registry.qualified_keys

@pytest.mark.parametrize("role", ["source", "ir_identity"])
def test_sdk_registry_snapshot_resolution_failure_is_candidate_fallback(tmp_path, monkeypatch, role):
    from lv_trans.batch.freshness import ManifestFile
    from lv_trans.registry import sdk_bridge
    vi, source = tmp_path / "Leaf.vi", tmp_path / "leaf.py"
    source.write_text("def leaf():\n    return 2\n", encoding="utf-8")
    registry = _sdk_registry(tmp_path, vi, source)
    rec = registry.get_by_path(vi)
    other = tmp_path / "Other.vi"
    if role == "ir_identity":
        Path(rec.ir_file).write_text(json.dumps({"vi_path": str(other)}), encoding="utf-8")
        rec.manifest["ir"] = ManifestFile.capture(Path(rec.ir_file)).to_dict()
    original_resolve, original_read = Path.resolve, sdk_bridge._snapshot_file
    active, raised = [], []
    def read(path):
        active.append(True)
        try:
            return original_read(path)
        finally:
            active.pop()
    def resolve(path, *args, **kwargs):
        if (role == "source" and path == source and active
                or role == "ir_identity" and path == other):
            raised.append(True)
            raise RuntimeError("controlled resolution failure")
        return original_resolve(path, *args, **kwargs)
    monkeypatch.setattr(sdk_bridge, "_snapshot_file", read)
    monkeypatch.setattr(Path, "resolve", resolve)
    sdk = SDKLibrary()
    sync_sdk_from_registry(sdk, registry)
    assert raised and not sdk.converted_python and not sdk.subvi_signatures

pytestmark = pytest.mark.integration
