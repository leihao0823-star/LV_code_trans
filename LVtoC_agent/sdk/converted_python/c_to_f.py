"""
Converted from LabVIEW VI: C to F
Mode: function | Strategy: standard
Extraction: vi_advisor
Domain: n/a
Source: C:/Program Files (x86)/National Instruments/LabVIEW 2020/examples/Controls and Indicators/XControls/Dual Mode Thermometer/C to F.vi
"""

from __future__ import annotations

def C_to_F(celsius: float) -> float:
    """
    LabVIEW connector pane (from get_subvi_info):
    input: Celsius (celsius: float)
    output: Fahrenheit (fahrenheit: float)
    """
    celsius_x_9p0 = celsius*9.0
    celsius_x_9p0_over_5p0 = celsius_x_9p0/5.0
    fahrenheit = celsius_x_9p0_over_5p0+32.0
    return fahrenheit
