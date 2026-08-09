"""
Converted from LabVIEW VI: Get XY Cluster
Mode: function | Strategy: standard
Extraction: vi_advisor
Domain: n/a
Source: C:/Program Files (x86)/National Instruments/LabVIEW 2020/examples/Object-Oriented Programming/Graphics/Point/Get XY Cluster.vi
"""

from __future__ import annotations

def Get_XY_Cluster(point_lvclass: dict) -> dict:
    """
    LabVIEW connector pane (from get_subvi_info):
    input: Point.lvclass (point_lvclass: dict)
    output: XY Cluster (xy_cluster: dict)
    """
    tmp_008c = point_lvclass["X"]
    tmp_00cb = point_lvclass["Y"]
    xy_cluster = (tmp_008c, tmp_00cb)
    return xy_cluster
