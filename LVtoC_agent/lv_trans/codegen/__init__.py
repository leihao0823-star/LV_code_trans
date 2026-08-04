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
    *,
    use_llm: bool = False,
    ai_client=None,
) -> tuple[str, str | None, dict | None, LoweringReport | None]:
    """优化 IR 后生成源码；附带 quality / lowering 报告（若生成器提供）。

    ``use_llm=True`` 且 ``target==PYTHON`` 且 ``ai_client.enabled`` 时，优先让 LLM
    直读 IR 生成可读 Python；任一门禁校验失败（见 codegen_adapter）则回退规则
    codegen。默认 ``use_llm=False``，行为与现状完全一致（零回归）。
    """
    optimized = optimize(module)
    llm_trace: dict = {}
    if (
        use_llm
        and target == TargetLanguage.PYTHON
        and ai_client is not None
        and getattr(ai_client, "enabled", False)
    ):
        # 惰性导入：仅在 LLM 路径实际触发时加载 adapter 及其依赖。
        from ..ai.codegen_adapter import llm_generate_python

        result = llm_generate_python(optimized, subvis, ai_client, trace=llm_trace)
        if result is not None:
            source, meta, lowering = result
            report = {
                "lowering_status": lowering.status,
                "llm": {"outcome": "used", "meta": meta},
            }
            return source, None, report, lowering
        # LLM 尝试失败 → 回退规则；llm_trace["reason"] 记录原因供批量路径统计命中率。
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
    if llm_trace.get("reason"):
        report = {**(report or {}), "llm": {"outcome": "fallback", "reason": llm_trace["reason"]}}
    return source, header, report, lowering
