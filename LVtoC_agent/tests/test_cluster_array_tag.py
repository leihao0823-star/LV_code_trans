"""cluster_array tagging must not treat variable name 'cluster' as NamedBundle."""

from __future__ import annotations

from pathlib import Path

from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.ir.extensions.cluster_array import enrich_cluster_array_nodes
from lv_trans.ir.nodes import IrModule, IrNodeKind, TypedIrNode
from lv_trans.pipeline.ir_stage import build_module_from_pseudo
from lv_trans.sdk.library import SDKLibrary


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
