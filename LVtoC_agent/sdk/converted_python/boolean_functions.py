"""
Converted from LabVIEW VI: Boolean Functions
Mode: function | Strategy: standard
Extraction: vi_advisor
Domain: n/a
Source: C:/Program Files (x86)/National Instruments/LabVIEW 2020/examples/Booleans/Boolean Functions.vi
"""

from __future__ import annotations

from typing import Any, List

def Boolean_Functions(boolean_x: bool, boolean_y: bool, input_array_x: List[Any], input_array_y: List[Any], input_cluster_x: dict, input_cluster_y: dict, mask: int, input: int, matrix_x: List[Any], matrix_y: List[Any]) -> tuple[dict, int, int, int, int, Any, Any, Any, Any]:
    """
    LabVIEW connector pane (from get_subvi_info):
    input: Boolean X (boolean_x: bool)
    input: Boolean Y (boolean_y: bool)
    output: X and Y? (x_and_y: dict)
    input: Input Array X (input_array_x: List[Any])
    input: Input Array Y (input_array_y: List[Any])
    input: Input Cluster X (input_cluster_x: dict)
    input: Input Cluster Y (input_cluster_y: dict)
    output: Result (result: int)
    input: Mask (mask: int)
    input: Input (input: int)
    output: Mask Binary (mask_binary: int)
    output: Input Binary (input_binary: int)
    output: Result Binary (result_binary: int)
    input: Matrix X (matrix_x: List[Any])
    input: Matrix Y (matrix_y: List[Any])
    """
    x_and_y_array = input_array_x&input_array_y
    x_and_y_cluster = input_cluster_x&input_cluster_y
    array_of_x_and_y = array_x&array_y
    matrix_x_and_y = matrix_x&matrix_y
    result_binary = input&mask
    x_and_y = boolean_x&boolean_y
    return x_and_y, result, mask, input, result_binary, x_and_y_array, x_and_y_cluster, array_of_x_and_y, matrix_x_and_y
