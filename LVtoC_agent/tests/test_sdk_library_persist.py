"""SDKLibrary save/load 往返测试（M3 SDK跨项目复用前提）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.sdk.library import SDKLibrary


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
