"""sync_sdk_from_registry 不得覆盖拓扑阶段已存入SDK的真实代码/完整IR。"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.pipeline.convert_merge import sync_sdk_from_registry
from lv_trans.sdk import SDKLibrary


@dataclass
class _Rec:
    vi_path: str
    vi_name: str
    function_name: str
    source_file: str


class _StubRegistry:
    def __init__(self, records):
        self._records = records

    def all_entries(self):
        return self._records


def test_sync_keeps_existing_topology_entry(tmp_path):
    vi = tmp_path / "A.vi"
    sdk = SDKLibrary()
    full_ir = {"vi_name": "A", "function_name": "a", "ops": [{"op": "ADD"}]}
    sdk.add_converted_vi(str(vi), full_ir, "def a():\n    return 1\n")

    registry = _StubRegistry([_Rec(str(vi), "A", "a", str(tmp_path / "a.py"))])
    sync_sdk_from_registry(sdk, registry)

    key = str(vi.resolve()).lower()
    # 拓扑阶段的完整IR和真实代码原样保留，不被 registry 摘要清空
    assert sdk.converted_functions[key] == full_ir
    assert sdk.converted_python[key] == "def a():\n    return 1\n"


def test_sync_new_entry_reads_code_from_source_file(tmp_path):
    vi = tmp_path / "B.vi"
    src = tmp_path / "b.py"
    src.write_text("def b():\n    return 2\n", encoding="utf-8")

    sdk = SDKLibrary()
    registry = _StubRegistry([_Rec(str(vi), "B", "b", str(src))])
    sync_sdk_from_registry(sdk, registry)

    key = str(vi.resolve()).lower()
    assert sdk.converted_python[key] == "def b():\n    return 2\n"
    assert sdk.converted_functions[key]["function_name"] == "b"


def test_sync_new_entry_missing_source_file_ok(tmp_path):
    vi = tmp_path / "C.vi"
    sdk = SDKLibrary()
    registry = _StubRegistry([_Rec(str(vi), "C", "c", str(tmp_path / "gone.py"))])
    sync_sdk_from_registry(sdk, registry)

    key = str(vi.resolve()).lower()
    assert sdk.converted_python[key] == ""
    assert key in sdk.converted_functions
