"""LabVIEW → Python/C 转换核心包。

公开 API：批处理、COM 桥、调用图、IR、增量 registry、类型与 VI 模式。
CLI 入口见 ``python -m lv_trans``。
"""

from .batch import BatchConverter, BatchResult
from .bridge import (
    ConversionResult,
    ConversionTask,
    LvTransAgent,
    TargetLanguage,
    ViAdvisorClient,
    ViAdvisorError,
)
from .graph import CallGraph, ParsedSubvi, ViInterface, parse_call_graph, parse_interface, parse_subvi_info
from .ir import IrModule, build_ir, compute_ir_hash, optimize
from .registry import ConversionRegistry, ConvertedVI
from .types.vi_mode import ViMode

__all__ = [
    "BatchConverter",
    "BatchResult",
    "CallGraph",
    "ConversionRegistry",
    "ConvertedVI",
    "ConversionResult",
    "ConversionTask",
    "IrModule",
    "LvTransAgent",
    "ParsedSubvi",
    "TargetLanguage",
    "ViAdvisorClient",
    "ViAdvisorError",
    "ViInterface",
    "ViMode",
    "build_ir",
    "compute_ir_hash",
    "optimize",
    "parse_call_graph",
    "parse_interface",
    "parse_subvi_info",
]
