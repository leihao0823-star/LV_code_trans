"""IR → normalize → optimize → generate."""

from __future__ import annotations

from ..bridge.agent import TargetLanguage
from ..ir.nodes import IrModule
from ..ir.optimize import optimize
from ..lowering.report import LoweringReport
from ..registry import ConvertedVI
from .c_gen import CGenerator
from .python_gen import PythonGenerator


def get_generator(target: TargetLanguage):
    if target == TargetLanguage.PYTHON:
        return PythonGenerator()
    if target == TargetLanguage.C:
        return CGenerator()
    raise ValueError(f"Unsupported target: {target}")


def generate_from_ir(
    module: IrModule,
    subvis: list[ConvertedVI],
    target: TargetLanguage,
) -> tuple[str, str | None, dict | None, LoweringReport | None]:
    optimized = optimize(module)
    gen = get_generator(target)
    source, header = gen.generate(optimized, subvis)
    report = getattr(gen, "last_quality_report", None)
    lowering = getattr(gen, "last_lowering_report", None)
    return source, header, report, lowering
