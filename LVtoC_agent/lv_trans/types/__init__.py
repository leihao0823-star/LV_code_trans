"""命名、规范类型、目标语言类型映射与 VI 模式检测。"""

from .canonical import CanonicalType, to_canonical, to_target
from .naming import normalize_key, vi_to_function_name, vi_to_module_name
from .type_system import (
    infer_type_from_literal,
    sanitize_py_identifier,
    terminal_to_c,
    terminal_to_python,
)
from .vi_mode import ViMode, detect_vi_mode

__all__ = [
    "ViMode",
    "CanonicalType",
    "detect_vi_mode",
    "infer_type_from_literal",
    "normalize_key",
    "sanitize_py_identifier",
    "terminal_to_c",
    "terminal_to_python",
    "to_canonical",
    "to_target",
    "vi_to_function_name",
    "vi_to_module_name",
]
