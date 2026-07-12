"""LabVIEW 内置库子VI（vi.lib/.llb）缺失不应判 VI 失败（NI examples 语料发现）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.bridge.extract_guard import (
    check_after_extract,
    find_missing_subvi_paths,
    is_labview_library_vi,
)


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
