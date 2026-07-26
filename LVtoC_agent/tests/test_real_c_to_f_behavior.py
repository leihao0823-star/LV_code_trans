"""Behavior regression from the real NI example C to F.vi."""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path

from lv_trans.pipeline.single_vi import SingleVIPipeline
from lv_trans.sdk import SDKLibrary


REAL_C_TO_F_PSEUDO = """\
from viscriptpy import *
VI=vi.VI("C to F.vi")
panel=VI.panel
main_diagram=VI.diagram
ctl_Celsius=panel.addNumericControl(data=0.0,is_indicator=False,label="Celsius",dtype="double")
ctl_Fahrenheit=panel.addNumericControl(data=0.0,is_indicator=True,label="Fahrenheit",dtype="double")
ter_005B=ctl_Celsius.t*9.000000
ter_009B=ter_005B/5.000000
ter_0071=ter_009B+32.000000
ter_0071.connectTo(ctl_Fahrenheit.t)
"""

REAL_C_TO_F_INTERFACE = """\
Inputs:
  Celsius (Double)
Outputs:
  Fahrenheit (Double)
"""


def test_real_c_to_f_shape_matches_known_temperature_points(tmp_path: Path):
    vi = tmp_path / "C to F.vi"
    vi.write_bytes(b"")
    result = SingleVIPipeline(
        output_dir=tmp_path / "out",
        sdk=SDKLibrary(),
        use_ai=False,
    ).run(
        vi,
        use_fixture=False,
        pseudo=REAL_C_TO_F_PSEUDO,
        subvi_info=REAL_C_TO_F_INTERFACE,
        emit_c=True,
    )

    assert not result.errors
    assert not result.warnings
    assert result.validation["syntax_ok"] is True
    assert result.validation["result_ok"] is True
    assert result.validation["lowering_status"] == "SUCCESS"

    spec = importlib.util.spec_from_file_location("real_c_to_f", result.source_file)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    for celsius, expected in (
        (-40.0, -40.0),
        (0.0, 32.0),
        (37.0, 98.6),
        (100.0, 212.0),
    ):
        assert math.isclose(module.C_to_F(celsius), expected, rel_tol=0.0, abs_tol=1e-12)

    c_source = next((tmp_path / "out" / "c").glob("*.c")).read_text(encoding="utf-8")
    assert "*fahrenheit = ter_0071;" in c_source
