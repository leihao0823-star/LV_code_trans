"""M3 共享SDK流程测试：改名引用重写 + BatchPipeline seed/回灌辅助函数。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.pipeline.convert_merge import merge_sdk_into_shared, seed_sdk_from_shared
from lv_trans.sdk import SDKLibrary, rewrite_renamed_references


IR = {"params": [{"name": "x", "type": "F64"}], "returns": [{"name": "y"}]}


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
    other.add_converted_vi("D:/p2/Util.vi", IR, "def util():\n    return Mode.A\n")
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
    other.add_converted_vi("D:/p2/Util.vi", IR, "def util():\n    return Mode.A\n")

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
    p1.add_converted_vi(str(tmp_path / "p1" / "A.vi"), IR, "# a\n")
    r1 = merge_sdk_into_shared(p1, shared_dir)
    assert r1.added_functions == 1
    assert shared_dir.is_dir()

    # 项目2启动时 seed：拿到项目1的成果（M3 验收：新增签名数下降）
    p2 = SDKLibrary()
    seed = seed_sdk_from_shared(p2, shared_dir)
    assert seed is not None and seed.added_functions == 1
    assert p2.get_subvi_signature(str(tmp_path / "p1" / "A.vi")) is not None

    # 项目2新转换1个VI后回灌：共享库只新增1个函数，已有的不重复
    p2.add_converted_vi(str(tmp_path / "p2" / "B.vi"), IR, "# b\n")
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
    project.add_converted_vi(str(tmp_path / "p" / "C.vi"), IR, "v = Mode.A\n")
    report = merge_sdk_into_shared(project, shared_dir)

    final = SDKLibrary.load(shared_dir)
    assert final.enums["Mode"] == {"A": 0}  # 共享库定义不动
    new_name = report.renamed["Mode"]
    assert final.enums[new_name] == {"A": 9}
    key = [k for k in final.converted_python][0]
    assert f"v = {new_name}.A" in final.converted_python[key]
