"""真实VI冒烟（StarSim_File_GetDBL）发现的C端问题回归测试。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.codegen.c_gen import CGenerator, py_expr_to_c
from lv_trans.ir.nodes import IrModule, IrNodeKind, TypedIrNode
from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection
from lv_trans.types.type_system import terminal_to_c


def _module_with_terminals():
    terminals = [
        Terminal(name="NameValueArray", direction=TerminalDirection.INPUT,
                 lv_type=LvType(kind=LvTypeKind.CLUSTER)),
        Terminal(name="Name", direction=TerminalDirection.INPUT,
                 lv_type=LvType(kind=LvTypeKind.STRING)),
        Terminal(name="DBL", direction=TerminalDirection.OUTPUT,
                 lv_type=LvType(kind=LvTypeKind.DBL)),
    ]
    body = [
        TypedIrNode(IrNodeKind.ASSIGN,
                    attrs={"target": "NameValueArray", "value": "ctl_NameValueArray.t", "indent": 1}),
        TypedIrNode(IrNodeKind.ASSIGN,
                    attrs={"target": "name", "value": "ctl_Name.t", "indent": 1}),
        TypedIrNode(IrNodeKind.ASSIGN,
                    attrs={"target": "ter_02BE", "value": 'ter_003A.astype("double")', "indent": 1}),
    ]
    return IrModule(vi_path="D:/x/GetDBL.vi", vi_name="GetDBL", mode="function",
                    terminals=terminals, body=body)


def test_astype_maps_to_c_cast():
    assert py_expr_to_c('ter_003A.astype("double")') == "((double)(ter_003A))"
    assert py_expr_to_c('x.astype("int32")') == "((int32_t)(x))"
    # 未知类型名保留可见
    assert "astype" in py_expr_to_c('x.astype("weird")')


def test_cluster_c_type_is_void_ptr_not_bare_struct():
    t_in = Terminal(name="cfg", direction=TerminalDirection.INPUT,
                    lv_type=LvType(kind=LvTypeKind.CLUSTER))
    t_out = Terminal(name="cfg_out", direction=TerminalDirection.OUTPUT,
                     lv_type=LvType(kind=LvTypeKind.CLUSTER))
    assert "struct*" not in terminal_to_c(t_in)
    assert "void*" in terminal_to_c(t_in)
    assert "struct*" not in terminal_to_c(t_out)


def test_ctl_input_mapped_to_param_name():
    _, source = CGenerator().generate(_module_with_terminals(), [])
    # ctl_NameValueArray → 参数 namevaluearray；目标是新本地变量需声明
    assert "double NameValueArray = namevaluearray;" in source
    assert "ctl_NameValueArray" not in source
    assert "((double)(ter_003A))" in source


def test_self_assignment_skipped():
    # name = ctl_Name.t → 映射后 name = name（自赋值）应被跳过
    _, source = CGenerator().generate(_module_with_terminals(), [])
    assert "name = name;" not in source


def test_declared_uses_signature_sanitization():
    gen = CGenerator()
    header, _ = gen.generate(_module_with_terminals(), [])
    # 签名参数为小写净化名
    assert "namevaluearray" in header
    assert "const void*" in header
