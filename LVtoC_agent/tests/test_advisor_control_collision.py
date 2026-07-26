"""Lossy advisor control IDs and unresolved-call cascades are honest stubs."""

from __future__ import annotations

from pathlib import Path

import pytest

from lv_trans.pipeline.single_vi import SingleVIPipeline
from lv_trans.sdk import SDKLibrary


def test_duplicate_advisor_control_identifier_forces_honest_stub(tmp_path: Path):
    vi = tmp_path / "Sine.vi"
    vi.write_bytes(b"")
    pseudo = """\
from viscriptpy import *
VI=vi.VI("Sine.vi")
panel=VI.panel
main_diagram=VI.diagram
ctl_x=panel.addNumericControl(is_indicator=False,label="x",dtype="double")
ctl_sin_x_=panel.pages[0].addNumericControl(is_indicator=True,label="sin(x)",dtype="double")
ctl_sin_x_=panel.pages[1].addArray(is_indicator=True,label="sin(x)",dim=1,dtype="double")
ter_a=vimath.sin(ctl_x.t)
ter_a.connectTo(ctl_sin_x_.t)
"""
    result = SingleVIPipeline(
        output_dir=tmp_path / "out",
        sdk=SDKLibrary(),
        use_ai=False,
    ).run(
        vi,
        use_fixture=False,
        pseudo=pseudo,
        subvi_info="Inputs:\n  x (Double)\nOutputs:\n  sin(x) (Double)\n",
    )
    assert not result.errors
    assert result.validation["lowering_status"] == "DEGRADED"
    source = Path(result.source_file).read_text(encoding="utf-8")
    assert "UNLOWERED: AdvisorControlIdCollision" in source
    namespace: dict[str, object] = {}
    exec(source, namespace)
    with pytest.raises(NotImplementedError, match="AdvisorControlIdCollision"):
        namespace["Sine"](0.0)


def test_unresolved_subvi_outputs_poison_dependent_output(tmp_path: Path):
    vi = tmp_path / "Uses Missing.vi"
    vi.write_bytes(b"")
    pseudo = """\
from viscriptpy import *
VI=vi.VI("Uses Missing.vi")
panel=VI.panel
main_diagram=VI.diagram
ctl_input=panel.addNumericControl(is_indicator=False,label="input",dtype="double")
ctl_output=panel.addNumericControl(is_indicator=True,label="output",dtype="double")
X,Y=vibridge.subvi(r"Missing.vi",ctl_input.t)
ter_result=X+Y
ter_result.connectTo(ctl_output.t)
"""
    result = SingleVIPipeline(
        output_dir=tmp_path / "out",
        sdk=SDKLibrary(),
        use_ai=False,
    ).run(
        vi,
        use_fixture=True,
        pseudo=pseudo,
        subvi_info="Inputs:\n  input (Double)\nOutputs:\n  output (Double)\n",
    )
    assert not result.errors
    assert result.validation["lowering_status"] == "DEGRADED"
    source = Path(result.source_file).read_text(encoding="utf-8")
    assert "X + Y" not in source
    assert "UNLOWERED:" in source
    namespace: dict[str, object] = {}
    exec(source, namespace)
    with pytest.raises(NotImplementedError):
        namespace["Uses_Missing"](1.0)
