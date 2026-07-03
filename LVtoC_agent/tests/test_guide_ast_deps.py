"""Tests: VI_AST→IR, CALL.resolved, Dependency First planning."""

from __future__ import annotations

import json
from pathlib import Path

from lv_trans.ast.models import OpKind, OpNode, VI_AST
from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.graph.deps_first import load_pseudo_cache, plan_deps_first, rank_external_callees
from lv_trans.ir.ast_builder import build_ir_from_enriched, resolve_subvi_fn
from lv_trans.ir.nodes import IrNodeKind
from lv_trans.sdk import SDKLibrary
from lv_trans.semantic.enrich import EnrichedVI_AST


def test_build_ir_subvi_call_resolved():
    sdk = SDKLibrary()
    callee = r"D:\lib\StarSim Model Tag Names.vi"
    sdk.add_converted_vi(
        callee,
        {"function_name": "StarSim_Model_Tag_Names", "vi_name": "StarSim Model Tag Names"},
        "def StarSim_Model_Tag_Names():\n    pass\n",
    )
    ast = VI_AST(
        vi_path=r"C:\caller.vi",
        vi_name="Caller",
        operations=[
            OpNode(
                op_kind=OpKind.SUBVI_CALL,
                source_line='tags=vibridge.subvi(r"D:\\lib\\StarSim Model Tag Names.vi", model_name)',
                result_vars=["tags"],
                attrs={"callee_path": callee},
            )
        ],
    )
    enriched = EnrichedVI_AST(ast=ast)
    module = build_ir_from_enriched(enriched, Path(r"C:\caller.vi"), "", sdk)
    assert len(module.body) == 1
    node = module.body[0]
    assert node.kind == IrNodeKind.CALL
    assert node.attrs["resolved"] is True
    assert node.attrs["callee_fn"] == "StarSim_Model_Tag_Names"

    src, _ = PythonGenerator().generate(module, [])
    assert "StarSim_Model_Tag_Names" in src
    assert "vibridge" not in src


def test_build_ir_subvi_unresolved():
    ast = VI_AST(
        vi_path=r"C:\caller.vi",
        vi_name="Caller",
        operations=[
            OpNode(
                op_kind=OpKind.SUBVI_CALL,
                source_line='x=vibridge.subvi(r"D:\\missing.vi", a)',
                result_vars=["x"],
                attrs={"callee_path": r"D:\missing.vi"},
            )
        ],
    )
    module = build_ir_from_enriched(EnrichedVI_AST(ast=ast), Path(r"C:\caller.vi"), "", SDKLibrary())
    node = module.body[0]
    assert node.attrs["resolved"] is False
    src, _ = PythonGenerator().generate(module, [])
    assert "UnresolvedCall" in src or "NotImplementedError" in src


def test_resolve_subvi_fn_stem_match():
    sdk = SDKLibrary()
    path = r"D:\Source\StarSim_File_GetDBL.vi"
    sdk.add_converted_vi(path, {"function_name": "StarSim_File_GetDBL"}, "pass")
    fn, ok = resolve_subvi_fn(r"D:/other/StarSim_File_GetDBL.vi", sdk)
    assert ok
    assert fn == "StarSim_File_GetDBL"


def test_deps_first_rank_from_run1_cache():
    cache = Path(__file__).resolve().parents[1] / "output" / "run1" / ".lv_trans" / "pseudo"
    if not cache.is_dir():
        return
    texts = load_pseudo_cache(cache)
    assert texts
    trans_root = Path(r"D:\Source_Code\LV_code_trans\Source_code\StarSimFPGA\Trans")
    if not trans_root.is_dir():
        trans_root = Path(__file__).resolve().parents[2] / "Source_code" / "StarSimFPGA" / "Trans"
    if not trans_root.is_dir():
        return
    project_keys = {str(p.resolve()).lower() for p in trans_root.glob("*.vi")}
    ranks = rank_external_callees(project_keys, texts, top_n=5)
    assert ranks
    assert ranks[0].count >= ranks[-1].count
    stems = {r.stem for r in ranks}
    assert any("GetDBL" in s or "GetBlock" in s for s in stems)


def test_plan_deps_first_resolves_paths():
    trans_root = Path(__file__).resolve().parents[2] / "Source_code" / "StarSimFPGA" / "Trans"
    cache = Path(__file__).resolve().parents[1] / "output" / "run1" / ".lv_trans" / "pseudo"
    if not trans_root.is_dir() or not cache.is_dir():
        return
    source_root = trans_root.parents[1]
    paths, ranks = plan_deps_first(
        trans_root,
        pseudo_cache_dir=cache,
        search_roots=[source_root],
        top_n=10,
    )
    assert ranks
    if paths:
        assert paths[0].suffix.lower() == ".vi"
