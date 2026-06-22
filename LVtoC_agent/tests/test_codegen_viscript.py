"""Codegen tests for viscript translation and vi_mode detection."""

from pathlib import Path

from lv_trans.codegen.python_gen import PythonGenerator
from lv_trans.codegen.viscript import translate_viscript_line
from lv_trans.graph.interface_parser import parse_interface
from lv_trans.ir.builder import build_ir
from lv_trans.types.vi_mode import ViMode, detect_vi_mode

PSEUDO = """
from viscriptpy import *
VI=vi.VI("test.vi")
panel=VI.panel
ctl_Para=panel.addArray(data=[],label="Para",dim=1,dtype="double")
ctl_Inverse_Matrix_=panel.addArray(data=[],label="Inverse Matrix ",dim=2,dtype="double")
ter_030B=viarray.index_array(ctl_Para.t,0)
ter_0129=1/(ter_041C)
ter_0234=viarray.build_array(ter_030B,ter_0129)
ter_0234.connectTo(ctl__Para_out.t)
VI.save()
"""

SUBVI = """
#Function Prototype#
```python
_Para_out=vibridge.subvi(r"D:/x.vi",Para,Inverse_Matrix_)[0]
```

#Call Example#
```python
ctl_Para=panel.addArray(data=[],label="Para",dim=1,dtype="double")
ctl_Inverse_Matrix_=panel.addArray(data=[],label="Inverse Matrix ",dim=2,dtype="double")
ctl__Para_out=panel.addArray(data=[],label=" Para out",is_indicator=True,dim=1,dtype="double")
```
"""


def test_classname_does_not_trigger_object_mode():
    mode = detect_vi_mode(Path("test.vi"), 'ctl=panel.addArray(className="Array")', "")
    assert mode == ViMode.FUNCTION


def test_parse_vibridge_prototype_terminals():
    iface = parse_interface(SUBVI)
    names = [t.name for t in iface.terminals]
    assert "Para" in names
    assert "Inverse_Matrix_" in names
    assert "Para_out" in names
    para = next(t for t in iface.terminals if t.name == "Para")
    assert para.lv_type.kind.value == "Array"
    inv = next(t for t in iface.terminals if t.name == "Inverse_Matrix_")
    assert inv.lv_type.element_type and inv.lv_type.element_type.kind.value == "Array"


def test_generated_function_has_body():
    module = build_ir(Path("test.vi"), PSEUDO, SUBVI)
    assert module.mode == "function"
    src, _ = PythonGenerator().generate(module, [])
    assert "def " in src
    assert "para: List[float]" in src
    assert "inverse_matrix_: List[List[float]]" in src
    assert "-> List[float]" in src
    assert "return para_out" in src
    assert "para_out" in src


def test_translate_skips_scaffold():
    assert translate_viscript_line("VI=vi.VI('x')", {}) is None
    assert translate_viscript_line("ter_x=viarray.index_array(para,0)", {}) == "ter_x = para[0]"
