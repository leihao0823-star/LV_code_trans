"""Manual Phase 0 checks when pytest is unavailable."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.compat.normalizer import normalize_advisor_output
from lv_trans.compat.raw_parser import AdvisorSource, RawAdvisorOutput
from lv_trans.ir.builder import build_ir
from lv_trans.ir.nodes import IrModule, IrNode, IrNodeKind
from lv_trans.lowering.mode import ConversionMode
from lv_trans.lowering.report import classify_unlowered


def main() -> int:
    errors: list[str] = []

    def check(cond: bool, msg: str) -> None:
        if not cond:
            errors.append(msg)

    check(not ConversionMode.DEV.fail_on_unlowered(), "dev should allow degraded")
    check(ConversionMode.CI.fail_on_unlowered(), "ci should fail on unlowered")

    entry = classify_unlowered("vibridge.subvi('MyLib/MyVI.vi', arg1)")
    check(entry.kind == "SubVICall", f"expected SubVICall got {entry.kind}")

    module = IrModule(
        vi_path="C:/test.vi",
        vi_name="U",
        mode="function",
        body=[IrNode(kind=IrNodeKind.RAW, source_line="vicluster.NamedUnbundle(ter_0020, 'f')")],
    )
    src, _ = PythonGenerator().generate(module, [])
    check("NotImplementedError" in src and "vicluster" not in src, "unlowered-only raise stub")

    module_m = IrModule(
        vi_path="C:/test.vi",
        vi_name="U",
        mode="function",
        body=[
            IrNode(kind=IrNodeKind.RAW, source_line="y = vimath.sqrt(x)"),
            IrNode(kind=IrNodeKind.RAW, source_line="vibridge.unsupported_call(x)"),
        ],
    )
    src_m, _ = PythonGenerator().generate(module_m, [])
    check("math.sqrt" in src_m and "# UNLOWERED:" in src_m and "vibridge" not in src_m, "partial stub")

    fixture = ROOT / "output" / "run1" / ".lv_trans" / "pseudo" / (
        "StarSim FPGA DFIG Parameter Convert for SGL Model.extract.json"
    )
    if fixture.is_file():
        data = json.loads(fixture.read_text(encoding="utf-8"))
        raw = RawAdvisorOutput(
            vi_path=data["vi_path"],
            vi_name=fixture.stem.replace(".extract", ""),
            pseudo=data["pseudo"],
            subvi_info=data["subvi_info"],
            source=AdvisorSource.AI_AGENT,
        )
        internal = normalize_advisor_output(raw)
        dfig_mod = build_ir(Path(data["vi_path"]), internal.pseudo, internal.subvi_info)
        dfig_src, _ = PythonGenerator().generate(dfig_mod, [])
        check("vibridge" not in dfig_src and "# UNLOWERED:" not in dfig_src, "dfig regression")
    else:
        print(f"SKIP: fixture not found: {fixture}")

    if errors:
        print("FAILED:")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("All Phase 0 manual checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
