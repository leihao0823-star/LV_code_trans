"""IR → optimize → generate（按目标语言选择 Python/C 生成器）。"""

from __future__ import annotations

from ..bridge.agent import TargetLanguage
from ..ir.nodes import IrModule
from ..ir.optimize import optimize
from ..lowering.report import LoweringReport
from ..registry import ConvertedVI
from .c_gen import CGenerator
from .python_gen import PythonGenerator


def get_generator(target: TargetLanguage):
    """按 TargetLanguage 返回对应生成器实例。"""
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
    """优化 IR 后生成源码；附带 quality / lowering 报告（若生成器提供）。"""
    optimized = optimize(module)
    gen = get_generator(target)
    # 生成器返回顺序不一致：PythonGenerator → (source, None)，CGenerator → (header, source)。
    # 直接 (source, header) 解包会把 C 的 .h/.c 互换（batch 路径实测 .c 里是头文件）。
    first, second = gen.generate(optimized, subvis)
    if target == TargetLanguage.PYTHON:
        source, header = first, second
    else:
        header, source = first, second
    report = getattr(gen, "last_quality_report", None)
    lowering = getattr(gen, "last_lowering_report", None)
    return source, header, report, lowering
