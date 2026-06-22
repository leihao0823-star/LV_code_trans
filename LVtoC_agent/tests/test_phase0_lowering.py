"""Phase 0: Typed Stub, no raw viscript fallback, --mode gate."""

from __future__ import annotations

from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.ir.nodes import IrModule, IrNode, IrNodeKind
from lv_trans.lowering.mode import ConversionMode
from lv_trans.lowering.report import classify_unlowered


def _minimal_module(*body: IrNode) -> IrModule:
    return IrModule(
        vi_path="C:/test/Unlowered.vi",
        vi_name="Unlowered",
        mode="function",
        body=list(body),
    )


def test_conversion_mode_fail_on_unlowered():
    assert not ConversionMode.DEV.fail_on_unlowered()
    assert ConversionMode.CI.fail_on_unlowered()
    assert ConversionMode.RELEASE.fail_on_unlowered()


def test_classify_unlowered_subvi():
    entry = classify_unlowered("vibridge.subvi('MyLib/MyVI.vi', arg1)")
    assert entry.kind == "SubVICall"
    assert "MyLib/MyVI.vi" in entry.subvi_path


def test_unlowered_only_body_raises_not_implemented():
    module = _minimal_module(
        IrNode(kind=IrNodeKind.RAW, source_line="vicluster.NamedUnbundle(ter_0020, 'field')"),
    )
    src, _ = PythonGenerator().generate(module, [])
    assert "raise NotImplementedError" in src
    assert "UNLOWERED:" in src
    assert "vicluster" not in src


def test_partial_unlowered_keeps_comment_stub():
    module = _minimal_module(
        IrNode(kind=IrNodeKind.RAW, source_line="y = vimath.sqrt(x)"),
        IrNode(kind=IrNodeKind.RAW, source_line="vibridge.unsupported_call(x)"),
    )
    src, _ = PythonGenerator().generate(module, [])
    assert "y = math.sqrt(x)" in src
    assert "# UNLOWERED:" in src
    assert "vibridge" not in src


def test_unsupported_intrinsic_node():
    module = _minimal_module(
        IrNode(
            kind=IrNodeKind.UNSUPPORTED_INTRINSIC,
            attrs={"kind": "MatrixInverse", "source_line": "viarray.inverse()"},
        ),
    )
    gen = PythonGenerator()
    src, _ = gen.generate(module, [])
    assert "# UNLOWERED: MatrixInverse" in src
    assert gen.last_lowering_report is not None
    assert gen.last_lowering_report.status == "DEGRADED"
    assert gen.last_quality_report is not None
    assert gen.last_quality_report["lowering_status"] == "DEGRADED"


def test_dfig_fixture_still_clean():
    """Regression: known-good fixtures must not regress to stubs."""
    from tests.test_codegen_dfig_sgl import _generate

    src = _generate("StarSim FPGA DFIG Parameter Convert for SGL Model")
    assert "vibridge" not in src
    assert "# UNLOWERED:" not in src
