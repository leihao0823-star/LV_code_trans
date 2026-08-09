"""
Converted from LabVIEW VI: Case Structure - Selector Data Types
Mode: function | Strategy: standard
Extraction: vi_advisor
Domain: n/a
Source: C:/Program Files (x86)/National Instruments/LabVIEW 2020/examples/Structures/Case Structure/Case Structure - Selector Data Types.vi
"""

from __future__ import annotations

def Case_Structure_Selector_Data_Types(boolean: bool, integer: int, string: str):
    """
    LabVIEW connector pane (from get_subvi_info):
    input: Boolean (boolean: bool)
    input: Integer (integer: int)
    input: String (string: str)
    """
    if string == 'apple':
        tmp_026d = (string)
    elif string == 'lemon':
        tmp_026e = (string)
    elif string == 'orange':
        tmp_0406 = (string)
    elif string == '':
        tmp_026f = (string)
    tmp_06b1 = enum
    if (tmp_06b1 == 0):
        tmp_06b4 = (tmp_06b1)
    elif (1 <= tmp_06b1 <= 3):
        tmp_06b5 = (tmp_06b1)
    else:
        tmp_0199 = (tmp_06b1)
    if (integer <= -2):
        tmp_040e = (integer)
    elif (integer == -1) or (integer == 1) or (integer == 3):
        tmp_040f = (integer)
    elif (integer == 0) or (integer == 2) or (4 <= integer <= 9):
        tmp_0461 = (integer)
    else:
        tmp_0472 = (integer)
    tmp_02a0 = error
    if tmp_02a0 == 'No Error':
        tmp_02a4 = (tmp_02a0)
    elif tmp_02a0 == 'Error':
        tmp_02a3 = (tmp_02a0)
    elif (tmp_02a0 == 2):
        tmp_010e = (tmp_02a0)
    elif (tmp_02a0 == 3):
        tmp_0124 = (tmp_02a0)
    if boolean:
        tmp_00b9 = (boolean)
    else:
        tmp_00b8 = (boolean)
