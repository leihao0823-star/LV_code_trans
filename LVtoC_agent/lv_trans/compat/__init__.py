"""vi_advisor 原始输出兼容层：解析 → 归一化为内部格式。"""

from .normalizer import InternalFormat, normalize_advisor_output
from .raw_parser import RawAdvisorOutput, parse_raw_output

__all__ = [
    "InternalFormat",
    "RawAdvisorOutput",
    "normalize_advisor_output",
    "parse_raw_output",
]
