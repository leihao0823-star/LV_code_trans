"""中间表示（IR）：节点、类型、构建、优化、序列化与哈希。"""

from .ast_builder import build_ir_from_enriched, resolve_subvi_fn, subvis_from_sdk
from .builder import build_ir
from .nodes import IrModule, IrNode, IrNodeKind, TypedIrNode
from .optimize import normalize, optimize
from .serialize import compute_ir_hash, module_to_dict
from .types import LvType, LvTypeKind, Terminal, TerminalDirection

__all__ = [
    "IrModule",
    "IrNode",
    "IrNodeKind",
    "TypedIrNode",
    "LvType",
    "LvTypeKind",
    "Terminal",
    "TerminalDirection",
    "build_ir",
    "build_ir_from_enriched",
    "resolve_subvi_fn",
    "subvis_from_sdk",
    "compute_ir_hash",
    "module_to_dict",
    "normalize",
    "optimize",
]
