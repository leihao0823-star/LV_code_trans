"""
Converted from LabVIEW VI: Waveform - Create
Mode: function | Strategy: standard
Extraction: vi_advisor
Domain: n/a
Source: C:/Program Files (x86)/National Instruments/LabVIEW 2020/examples/Waveform/Waveform - Create.vi
"""

from __future__ import annotations

from typing import Any
import random
import time

def Waveform_Create() -> tuple[Any, Any]:
    """
    LabVIEW connector pane (from get_subvi_info):
    output: Waveform (waveform: Any)
    """
    seconds_since_1Jan1904 = time.time() + 2082844800.0
    tmp_0055 = seconds_since_1Jan1904
    tmp_00db = 20
    tmp_00e7 = []
    for i_forloop_208 in range(int(tmp_00db)):
        tmp_00e3 = random.random()
        tmp_00e3_x_100p0 = tmp_00e3*100.0
        tmp_00e7.append(tmp_00e3_x_100p0)
    tmp_0153 = {**{"Y":tmp_00e7,"t0":tmp_0055,"dt":0.200000}, "attributes": {}}
    waveform, name, value, error_in = tmp_0153,"NI_ChannelName",0,None
    replaced = name in waveform.get("attributes", {})
    waveform_out = {**waveform, "attributes": {**waveform.get("attributes", {}), name: value}}
    error_out = error_in
    tmp_016f, _, tmp_0169 = waveform_out,replaced,error_out
    waveform, name, value, error_in = tmp_016f,"NI_UnitDescription","deg C",tmp_0169
    replaced = name in waveform.get("attributes", {})
    waveform_out = {**waveform, "attributes": {**waveform.get("attributes", {}), name: value}}
    error_out = error_in
    waveform_graph, _, tmp_0180 = waveform_out,replaced,error_out
    error_code__no_error_0_ = None
    error_source______ = None
    type_of_dialog__OK_msg_1_ = None
    error_in__no_error_ = tmp_0180
    error_out = error_in__no_error_
    code_out = int(error_in__no_error_.get('code', error_code__no_error_0_ or 0)) if isinstance(error_in__no_error_, dict) else int(error_code__no_error_0_ or 0)
    source_out = str(error_in__no_error_.get('source', error_source______ or '')) if isinstance(error_in__no_error_, dict) else str(error_source______ or '')
    error_ = bool(error_in__no_error_.get('status', False)) if isinstance(error_in__no_error_, dict) else bool(error_in__no_error_ or code_out)
    message = source_out if error_ else ''
    tmp_082a = error_
    tmp_082d = code_out
    tmp_0839 = source_out
    tmp_083c = error_out
    tmp_083f = message
    return waveform, waveform_graph
