"""DFIG VI: inverse_matrix_ input must propagate through ter_0565 wires."""

import re
from pathlib import Path

from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.codegen.viscript import translate_viscript_statements
from lv_trans.graph.interface_parser import parse_interface
from lv_trans.ir.builder import build_ir
from lv_trans.quality.pipeline import run_pipeline
from lv_trans.compat.normalizer import normalize_advisor_output
from lv_trans.compat.raw_parser import AdvisorSource, RawAdvisorOutput
from lv_trans.semantic.document import build_semantic_document
from lv_trans.semantic.merge import apply_semantic_to_ir

DFIG_PSEUDO = """
from viscriptpy import *
VI=vi.VI("StarSim FPGA AC Machine Para To DFIG Para.vi")
panel=VI.panel
ctl_Para=panel.addArray(data=[],label="Para",dim=1,dtype="double")
ctl_Inverse_Matrix_=panel.addArray(data=[],label="Inverse Matrix ",dim=2,dtype="double")
ctl__Para_out=panel.addArray(data=[],label=" Para out",is_indicator=True,dim=1,dtype="double")
ter_030B=viarray.index_array(ctl_Para.t,0)
ter_041C=viarray.index_array(ctl_Para.t,6)
ter_07A1=viarray.index_array(ctl_Para.t,7)
ter_08A2=viarray.index_array(ctl_Para.t,8)
ter_041D=viarray.index_array(ctl_Para.t,1)
ter_041E=viarray.index_array(ctl_Para.t,2)
ter_041F=viarray.index_array(ctl_Para.t,3)
ter_0420=viarray.index_array(ctl_Para.t,4)
ter_0421=viarray.index_array(ctl_Para.t,5)
ter_0410=ter_030B*6.28319
ter_0422=ter_08A2*6.28319
ter_0423=ter_08A2*1.500000
ter_0129=1/(ter_041C)
ter_02D8=0.0
ter_0565,ter_056E=viarray.index_array(ctl_Inverse_Matrix_.t,(0,None,ter_056E,1,None),(1,None))
ter_059A=viarray.index_array(ter_0565,0)
ter_05A0=viarray.index_array(ter_0565,1)
ter_0580=viarray.index_array(ter_056E,1)
ter_0234=viarray.build_array(ter_030B,ter_0410,ter_041D,ter_041E,ter_041F,ter_0420,ter_0421,ter_02D8,ter_02D8,ter_08A2,ter_0423,ter_059A,ter_05A0,ter_0580,ter_0422,ter_0129,ter_07A1)
ter_0234.connectTo(ctl__Para_out.t)
VI.save()
"""

DFIG_SUBVI = """
#Function Prototype#
```python
_Para_out=vibridge.subvi(r"D:/x.vi",Para,Inverse_Matrix_)[0]
```
#Call Example#
```python
ctl_Para=panel.addArray(data=[],label="Para",dim=1,dtype="double")
ctl_Inverse_Matrix_=panel.addArray(data=[],label="Inverse Matrix ",dim=2,dtype="double")
```
"""


def test_translate_index_array_rows_from_inverse_matrix():
    line = (
        "ter_0565,ter_056E=viarray.index_array(inverse_matrix_,"
        "(0,None,ter_056E,1,None),(1,None))"
    )
    out = translate_viscript_statements(line, {})
    assert out == ["ter_0565 = inverse_matrix_[0]", "ter_056E = inverse_matrix_[1]"]


def test_input_wire_propagation_in_pipeline():
    raw = [
        "    ter_0565 = inverse_matrix_[0]",
        "    ter_056E = inverse_matrix_[1]",
        "    ter_0565_0, ter_0565_1 = ter_0565[0], ter_0565[1]",
        "    para_out = [ter_0565_0, ter_0565_1, ter_056E[1]]",
        "    return para_out",
    ]
    iface = parse_interface(DFIG_SUBVI)
    result = run_pipeline(raw, vi_name="dfig", interface=iface)
    text = "\n".join(result.lines)
    assert not re.search(r"\bter_0565\b", text)
    assert "inverse_matrix_[0][0]" in text
    assert "inverse_matrix_[0][1]" in text
    assert "inverse_matrix_[1][1]" in text


def test_generated_dfig_uses_inverse_matrix_not_ter_0565():
    raw = RawAdvisorOutput(
        vi_path="dfig.vi",
        vi_name="dfig",
        pseudo=DFIG_PSEUDO,
        subvi_info=DFIG_SUBVI,
        source=AdvisorSource.AI_AGENT,
    )
    internal = normalize_advisor_output(raw)
    module = build_ir(Path("dfig.vi"), internal.pseudo, internal.subvi_info)
    doc = build_semantic_document(internal, ai_fn=None, use_ai_if_configured=False)
    module = apply_semantic_to_ir(module, doc)
    src, _ = PythonGenerator().generate(module, [])
    assert not re.search(r"\bter_0565\b", src)
    assert "inverse_matrix_" in src
    assert "inverse_matrix_[0][0]" in src
    assert "inverse_matrix_[0][1]" in src
    assert "inverse_matrix_[1][1]" in src
    assert not re.search(r"\bter_0580\b", src)
    assert not re.search(r"\bter_0129\b", src)
    assert not re.search(r"\bter_02D8\b", src)
    assert "TWO_PI" in src
    assert "para[0]" in src and "para[0]*TWO_PI" in src.replace(" ", "")
    assert "para[8]" in src
    assert "1.5" in src
    assert "para[7]" in src
    assert "1/(para[6])" in src.replace(" ", "") or "1 / para[6]" in src
    assert src.count("para[1]") >= 1 or "para[1]," in src
