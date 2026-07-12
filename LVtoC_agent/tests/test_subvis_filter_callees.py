"""Codegen should import only actual callees, not the whole SDK."""

from __future__ import annotations

from pathlib import Path

from lv_trans.ir.ast_builder import subvis_from_sdk
from lv_trans.sdk.library import SDKLibrary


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
