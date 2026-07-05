"""Tests: BatchConverter + TopologyConverter dedupe merge."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from lv_trans.batch.orchestrator import BatchConverter
from lv_trans.batch.state import TaskStatus
from lv_trans.bridge.agent import TargetLanguage
from lv_trans.graph.project_scanner import GuideDependencyGraph, VINode
from lv_trans.pipeline.convert_merge import (
    ConvertedIndex,
    dedupe_pseudo_maps,
    path_key,
    register_topology_results,
)
from lv_trans.pipeline.single_vi import SingleVIResult
from lv_trans.pipeline.topology_convert import TopologyConvertResult, TopologyConverter
from lv_trans.registry import ConversionRegistry
from lv_trans.sdk import SDKLibrary


def test_dedupe_pseudo_maps():
    pseudo, subvi = dedupe_pseudo_maps(
        {r"C:\a\Foo.vi": "pseudo1", r"c:\a\foo.vi": "pseudo2"},
        {r"C:\a\Foo.vi": "info1"},
    )
    assert pseudo[path_key(r"C:\a\Foo.vi")]


def test_converted_index_skip_keys():
    topo = TopologyConvertResult(
        converted=[
            SingleVIResult(vi_path=r"C:\p\A.vi", vi_name="A", source_file=r"C:\out\vi_modules\a.py"),
        ],
        reused=[r"C:\p\B.vi"],
    )
    idx = ConvertedIndex.from_topology(topo)
    keys = idx.skip_keys_for_batch()
    assert path_key(r"C:\p\A.vi") in keys
    assert path_key(r"C:\p\B.vi") in keys


def test_topology_skips_sdk_converted(tmp_path: Path):
    sdk = SDKLibrary()
    vi_a = tmp_path / "Leaf.vi"
    vi_b = tmp_path / "Top.vi"
    vi_a.write_text("x", encoding="utf-8")
    vi_b.write_text("x", encoding="utf-8")

    sdk.add_converted_vi(str(vi_a), {"function_name": "leaf"}, "def leaf(): pass")

    dep = GuideDependencyGraph(
        project_vi_paths=[str(vi_a), str(vi_b)],
        levels={0: [str(vi_a)], 1: [str(vi_b)]},
    )
    dep.nodes[str(vi_a)] = VINode(vi_path=str(vi_a))
    dep.nodes[str(vi_b)] = VINode(vi_path=str(vi_b), callees=[str(vi_a)])

    pseudo = {str(vi_b): f'x=vibridge.subvi(r"{vi_a}", a)'}
    result = TopologyConverter(output_dir=tmp_path, sdk=sdk).convert(
        dep, pseudo, use_fixture=False, skip_converted=True,
    )
    assert result.reused


def test_register_topology_in_registry(tmp_path: Path):
    out = tmp_path / "vi_modules"
    out.mkdir(parents=True)
    src = out / "addtwo.py"
    src.write_text("def addtwo(): return 1\n", encoding="utf-8")
    ir_dir = tmp_path / "ir"
    ir_dir.mkdir()
    ir_file = ir_dir / "addtwo.json"
    ir_file.write_text('{"vi_name": "AddTwo"}', encoding="utf-8")

    vi_path = tmp_path / "AddTwo.vi"
    vi_path.write_text("LV", encoding="utf-8")
    topo = TopologyConvertResult(
        converted=[
            SingleVIResult(
                vi_path=str(vi_path),
                vi_name="AddTwo",
                source_file=str(src),
                validation={"ir_file": str(ir_file)},
            ),
        ],
    )
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    n = register_topology_results(topo, registry, tmp_path)
    assert n == 1
    assert registry.get_by_path(tmp_path / "AddTwo.vi") is not None


def test_batch_converter_skips_topology_keys(tmp_path: Path):
    vi = tmp_path / "Only.vi"
    vi.write_text("LV", encoding="utf-8")
    registry = ConversionRegistry(tmp_path, TargetLanguage.PYTHON)
    src = tmp_path / "vi_modules" / "only.py"
    src.parent.mkdir(parents=True)
    src.write_text("pass\n", encoding="utf-8")
    registry.register(vi, src, ir_hash="abc", interface_hash="")

    converter = BatchConverter()
    skip = {path_key(vi)}

    with patch.object(converter, "_extract_one", return_value={"pseudo": "x=1", "subvi_info": ""}):
        with patch.object(converter, "_convert_one") as mock_convert:
            result = converter.convert_folder(
                tmp_path, TargetLanguage.PYTHON, tmp_path, skip_path_keys=skip,
            )
            mock_convert.assert_not_called()
    reused = [i for i in result.items if i.status == TaskStatus.REUSED.value]
    assert reused
    assert "TopologyConverter" in reused[0].message
