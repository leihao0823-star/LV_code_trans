"""
Converted from LabVIEW VI: Build Array
Mode: function | Strategy: standard
Extraction: vi_advisor
Domain: n/a
Source: C:/Program Files (x86)/National Instruments/LabVIEW 2020/examples/Arrays/Build Array.vi
"""

from __future__ import annotations

from typing import Any, List

def Build_Array(array_of_numeric_data_1: List[Any], array_of_numeric_data_2: List[Any], array_of_numeric_data_3: List[Any]) -> tuple[List[Any], List[Any]]:
    """
    LabVIEW connector pane (from get_subvi_info):
    input: Array of Numeric Data 1 (array_of_numeric_data_1: List[Any])
    input: Array of Numeric Data 2 (array_of_numeric_data_2: List[Any])
    input: Array of Numeric Data 3 (array_of_numeric_data_3: List[Any])
    output: Concatenated Array (concatenated_array: List[Any])
    output: Appended Array (appended_array: List[Any])
    """
    appended_array = [array_of_numeric_data_1,array_of_numeric_data_2,array_of_numeric_data_3]
    concatenated_array = [array_of_numeric_data_1, array_of_numeric_data_2, array_of_numeric_data_3]
    return concatenated_array, appended_array
