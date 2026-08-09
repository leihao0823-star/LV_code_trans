"""
Converted from LabVIEW VI: Replace Array Elements
Mode: function | Strategy: standard
Extraction: vi_advisor
Domain: n/a
Source: C:/Program Files (x86)/National Instruments/LabVIEW 2020/examples/Arrays/Replace Array Elements.vi
"""

from __future__ import annotations

from typing import Any, List

def Replace_Array_Elements(original_1d_array: List[Any], original_2d_array: List[Any], new_element: float, element_index: int, row_index: int, column_index: int) -> tuple[List[Any], List[Any], List[Any], List[Any]]:
    """
    LabVIEW connector pane (from get_subvi_info):
    input: Original 1D Array (original_1d_array: List[Any])
    input: Original 2D Array (original_2d_array: List[Any])
    input: New Element (new_element: float)
    input: Element Index (element_index: int)
    input: Row Index (row_index: int)
    input: Column Index (column_index: int)
    output: Case 1 - Replace One Element in 1D Array (case_1_replace_one_element_in_1d_array: List[Any])
    output: Case 2 - Replace One Element in 2D Array (case_2_replace_one_element_in_2d_array: List[Any])
    output: Case 3 - Replace One Row in 2D Array (case_3_replace_one_row_in_2d_array: List[Any])
    output: Case 4 - Replace One Column in 2D Array (case_4_replace_one_column_in_2d_array: List[Any])
    """
    case_4_replace_one_column_in_2d_array = [row[:] for row in original_2d_array]
    for r_idx in range(min(len(case_4_replace_one_column_in_2d_array), len(original_1d_array))):
        case_4_replace_one_column_in_2d_array[r_idx][int(column_index)] = original_1d_array[r_idx]
    case_3_replace_one_row_in_2d_array = [row[:] for row in original_2d_array]
    case_3_replace_one_row_in_2d_array[int(row_index)] = list(original_1d_array)
    case_2_replace_one_element_in_2d_array = [row[:] for row in original_2d_array]
    case_2_replace_one_element_in_2d_array[int(row_index)][int(column_index)] = new_element
    case_1_replace_one_element_in_1d_array = [x for x in original_1d_array]
    case_1_replace_one_element_in_1d_array[int(element_index)] = new_element
    return case_1_replace_one_element_in_1d_array, case_2_replace_one_element_in_2d_array, case_3_replace_one_row_in_2d_array, case_4_replace_one_column_in_2d_array
