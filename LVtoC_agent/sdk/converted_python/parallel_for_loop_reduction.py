"""
Converted from LabVIEW VI: Parallel For Loop Reduction
Mode: function | Strategy: standard
Extraction: vi_advisor
Domain: n/a
Source: C:/Program Files (x86)/National Instruments/LabVIEW 2020/examples/Structures/Parallel For Loop/Parallel For Loop Reduction.vi
"""

from __future__ import annotations

from typing import Any, List

def Parallel_For_Loop_Reduction(tolerance: float, array: List[Any]) -> Any:
    """
    LabVIEW connector pane (from get_subvi_info):
    input: Tolerance (tolerance: float)
    input: Array (array: List[Any])
    output: Sums Match (sums_match: Any)
    """
    tmp_00a2 = sum(array)
    tmp_005d = 0.0
    reg_86 = tmp_005d
    for i_forloop_79, item_95 in enumerate(array):
        tmp_0070 = i_forloop_79
        tmp_0075 = reg_86+(item_95)
        reg_86 = tmp_0075
    tmp_0055 = reg_86
    tmp_0156 = tmp_0055-tmp_00a2
    abs_tmp_0156 = abs(tmp_0156)
    sums_match = abs_tmp_0156<=tolerance
    return sums_match
