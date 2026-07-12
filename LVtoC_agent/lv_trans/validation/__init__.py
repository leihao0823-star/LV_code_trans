"""Golden / 集成校验：分层对比与可选代码运行器。"""

from .golden import GoldenCase, GoldenResult, GoldenValidator, LevelResult, ValidationLevel
from .runner import noop_code_runner, run_golden_for_vi

__all__ = [
    "GoldenCase",
    "GoldenResult",
    "GoldenValidator",
    "LevelResult",
    "ValidationLevel",
]
