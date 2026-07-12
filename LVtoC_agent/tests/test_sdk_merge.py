"""SDKLibrary.merge 跨项目合并与冲突处理测试（里程碑 M3）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.sdk import SDKLibrary
from lv_trans.sdk.library import ParamSignature, SubVISignature


IR = {"params": [{"name": "x", "type": "F64"}], "returns": [{"name": "y"}]}


def _sdk_with(enums=None, clusters=None) -> SDKLibrary:
    sdk = SDKLibrary()
    sdk.enums.update(enums or {})
    sdk.clusters.update(clusters or {})
    return sdk


def test_merge_disjoint_adds_everything():
    base = _sdk_with(enums={"Mode": {"A": 0}})
    other = _sdk_with(enums={"State": {"ON": 1}}, clusters={"Point": {"x": "F64"}})
    other.add_converted_vi("D:/p2/Util.vi", IR, "# util\n")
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
    base.add_converted_vi("D:/p1/Util.vi", IR, "# code\n")
    other = SDKLibrary()
    other.add_converted_vi("D:/p1/Util.vi", IR, "# code\n")

    report = base.merge(other)

    assert report.added_functions == 0
    assert report.conflicts == []


def test_merge_after_save_load_roundtrip(tmp_path):
    """模拟M3流程：项目2的SDK存档合并进共享存档，签名可查。"""
    shared = SDKLibrary()
    shared.add_converted_vi(str(tmp_path / "p1" / "A.vi"), IR, "# a\n")

    project2 = SDKLibrary()
    project2.add_converted_vi(str(tmp_path / "p2" / "B.vi"), IR, "# b\n")
    p2_dir = tmp_path / "sdk_p2"
    project2.save(p2_dir)

    report = shared.merge(SDKLibrary.load(p2_dir))

    assert report.added_functions == 1
    assert shared.get_subvi_signature(str(tmp_path / "p2" / "B.vi")) is not None
    key_b = str((tmp_path / "p2" / "B.vi").resolve()).lower()
    assert shared.converted_python[key_b] == "# b\n"
