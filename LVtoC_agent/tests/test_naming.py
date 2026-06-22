"""VI name → function name mapping."""

from pathlib import Path

from lv_trans.bridge.agent import TargetLanguage
from lv_trans.types.naming import vi_to_function_name, vi_to_module_name


def test_function_name_preserves_vi_stem_casing():
    vi = Path("StarSim FPGA AC Machine Para To DFIG Para.vi")
    assert vi_to_function_name(vi, TargetLanguage.PYTHON) == (
        "StarSim_FPGA_AC_Machine_Para_To_DFIG_Para"
    )
    assert vi_to_module_name(vi) == "StarSim_FPGA_AC_Machine_Para_To_DFIG_Para"


def test_function_name_simple_vi():
    assert vi_to_function_name(Path("Add.vi"), TargetLanguage.PYTHON) == "Add"
