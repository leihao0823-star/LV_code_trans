"""Codegen tests for DFIG SGL and fromSnfnVtoRL VIs."""

import json
import re
from pathlib import Path

from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.compat.normalizer import normalize_advisor_output
from lv_trans.compat.raw_parser import AdvisorSource, RawAdvisorOutput
from lv_trans.ir.builder import build_ir

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "output" / "run1" / ".lv_trans" / "pseudo"


def _generate(vi_stem: str) -> str:
    p = FIXTURE_DIR / f"{vi_stem}.extract.json"
    if not p.is_file():
        raise FileNotFoundError(p)
    d = json.loads(p.read_text(encoding="utf-8"))
    raw = RawAdvisorOutput(
        vi_path=d["vi_path"],
        vi_name=vi_stem,
        pseudo=d["pseudo"],
        subvi_info=d["subvi_info"],
        source=AdvisorSource.AI_AGENT,
    )
    internal = normalize_advisor_output(raw)
    module = build_ir(Path(d["vi_path"]), internal.pseudo, internal.subvi_info)
    src, _ = PythonGenerator().generate(module, [])
    return src


def test_from_snfn_vto_rl_clean_output():
    src = _generate("StarSim FPGA fromSnfnVtoRL")
    assert "vimath" not in src
    assert "ter_0074" not in src
    assert "math.sqrt" in src
    assert "return r, l" in src
    assert "r =" in src
    assert "l =" in src
    assert "ter_0074" not in src


def test_dfig_sgl_parameter_convert_clean_output():
    src = _generate("StarSim FPGA DFIG Parameter Convert for SGL Model")
    assert "addNumericControl" not in src
    assert "vibridge" not in src
    assert "vicluster" not in src
    assert "vipath" not in src
    assert "ter_0020" not in src
    assert "ter_08E9" not in src
    assert "stack_array" not in src
    assert "inverse_matrix" in src
    assert "matrix_in" in src
    assert "return dfig_converted_para" in src
    assert "dfig_para[" in src
    assert "f_to_i_ss" in src
