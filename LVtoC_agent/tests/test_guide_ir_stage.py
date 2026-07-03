"""Tests: ir_stage, CLUSTER IR, batch AST path helpers."""

from __future__ import annotations

from pathlib import Path

from lv_trans.ast.models import OpKind, OpNode, VI_AST
from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.ir.ast_builder import build_ir_from_enriched
from lv_trans.ir.nodes import IrNodeKind
from lv_trans.pipeline.ir_stage import build_module_from_pseudo
from lv_trans.pipeline.validate import validate_python_source
from lv_trans.sdk import SDKLibrary
from lv_trans.semantic.enrich import EnrichedVI_AST


def test_cluster_get_ir_and_codegen():
    line = 'ld,lq,rs=vicluster.NamedUnbundle(model_cluster,["Ld","Lq","Rs"])'
    ast = VI_AST(
        vi_path=r"C:\proc.vi",
        vi_name="proc",
        operations=[
            OpNode(
                op_kind=OpKind.NAMED_UNBUNDLE,
                source_line=line,
                result_vars=["ld", "lq", "rs"],
            )
        ],
    )
    module = build_ir_from_enriched(EnrichedVI_AST(ast=ast), Path(r"C:\proc.vi"), "", SDKLibrary())
    node = module.body[0]
    assert node.kind == IrNodeKind.CLUSTER_UNBUNDLE
    assert node.attrs["op"] == "cluster_get"
    assert node.attrs["fields"] == ["Ld", "Lq", "Rs"]

    src, _ = PythonGenerator().generate(module, [])
    assert "model_cluster.Ld" in src
    assert "model_cluster.Lq" in src


def test_build_module_from_pseudo_snfn():
    fixture = (
        Path(__file__).resolve().parents[1]
        / "output"
        / "run1"
        / ".lv_trans"
        / "pseudo"
        / "StarSim FPGA fromSnfnVtoRL.extract.json"
    )
    if not fixture.is_file():
        return
    import json

    data = json.loads(fixture.read_text(encoding="utf-8"))
    module = build_module_from_pseudo(
        Path(data["vi_path"]),
        data["pseudo"],
        data.get("subvi_info", ""),
        SDKLibrary(),
    )
    assert module.ir_version == 3
    assert module.body


def test_validate_python_syntax():
    ok = validate_python_source("def f():\n    return 1\n")
    assert ok["syntax_ok"]
    bad = validate_python_source("def f(\n    return\n")
    assert not bad["syntax_ok"]
