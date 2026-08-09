"""
Converted from LabVIEW VI: Waveform - Get Time Array
Mode: function | Strategy: standard
Extraction: vi_advisor
Domain: n/a
Source: C:/Program Files (x86)/National Instruments/LabVIEW 2020/examples/Waveform/Waveform - Get Time Array.vi
"""

from __future__ import annotations

from typing import Any, List

def Waveform_Get_Time_Array(dt: float) -> List[Any]:
    """
    LabVIEW connector pane (from get_subvi_info):
    input: dt (dt: float)
    output: X Array Timestamps (s) (x_array_timestamps_s: List[Any])
    """
    t0 = 0.0
    n_cycles = 2.0
    # UNLOWERED: UnresolvedCall
    waveform_in = None
    # UNLOWERED: UnresolvedCall
    X_array, error_out = None, None
    x_array_timestamps_s = X_array.astype('double')
    code_out = int(None.get('code', None or 0)) if isinstance(None, dict) else int(None or 0)
    source_out = str(None.get('source', None or '')) if isinstance(None, dict) else str(None or '')
    error_ = bool(None.get('status', False)) if isinstance(None, dict) else bool(None or code_out)
    message = source_out if error_ else ''
    tmp_07a6 = error_
    tmp_07a9 = code_out
    tmp_07b5 = source_out
    tmp_07b8 = None
    tmp_07bb = message
    return x_array_timestamps_s
