"""Canonical nested IR persistence and hashing regressions."""

from __future__ import annotations

from pathlib import Path

from lv_trans.ir.builder import build_ir
from lv_trans.ir.serialize import compute_ir_hash, module_to_dict


def _module(step: int):
    return build_ir(
        Path("D:/x/StateLoop.vi"),
        "def StateLoop(stop):\n"
        "    WhileLoop_2=main_diagram.addWhileLoop(Label=\"While Loop\")\n"
        "    reg_3=WhileLoop_2.addShiftRegister(init=0)\n"
        "    write_terminal=reg_3.tri\n"
        "    with WhileLoop_2.diagram as diagram_3:\n"
        f"        current=reg_3.tli+{step}\n"
        "        current.connectTo(write_terminal)\n"
        "        stop.connectTo(WhileLoop_2.End)\n"
        "    final=reg_3.tro\n",
        "",
    )


def test_module_to_dict_recursively_serializes_canonical_shift_registers():
    payload = module_to_dict(_module(1))

    loop = next(node for node in payload["body"] if node["attrs"].get("role") == "structure")
    assert loop["kind"] == "while"
    assert loop["attrs"]["canonical_control_flow"] is True
    assert loop["attrs"]["shift_registers"] == [
        {
            "register": "reg_3",
            "initial": "0",
            "read_terminal": "reg_3.tli",
            "output_terminal": "reg_3.tro",
            "write_aliases": ["write_terminal"],
            "source_line": "reg_3=WhileLoop_2.addShiftRegister(init=0)",
        }
    ]

    branch = loop["children"][0]
    writeback = next(child for child in branch["children"] if child["kind"] == "shift_register")
    assert writeback["attrs"] == {
        "text": "current.connectTo(write_terminal)",
        "indent": 2,
        "register": "reg_3",
        "value": "current",
        "write_terminal": "write_terminal",
        "structure_id": "WhileLoop_2",
        "phase": "writeback",
    }


def test_ir_hash_changes_when_only_nested_structure_body_changes():
    first = _module(1)
    same = _module(1)
    changed = _module(2)

    assert compute_ir_hash(first) == compute_ir_hash(same)
    assert compute_ir_hash(first) != compute_ir_hash(changed)


def test_recursive_types_and_nodes_roundtrip_without_loss():
    from lv_trans.ir.nodes import IrModule, IrNodeKind, TypedIrNode
    from lv_trans.ir.serialize import module_from_dict
    from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection

    row = LvType(LvTypeKind.ARRAY, element_type=LvType(LvTypeKind.DBL), rank=1, shape=[None])
    matrix = LvType(LvTypeKind.ARRAY, element_type=row, rank=2, shape=[None, None])
    cluster = LvType(LvTypeKind.CLUSTER, fields=[("Y", matrix), ("t0", LvType(LvTypeKind.TIMESTAMP))])
    module = IrModule(
        vi_path="D:/x/Matrix.vi", vi_name="Matrix", mode="function",
        terminals=[Terminal("data", TerminalDirection.INPUT, cluster)],
        body=[TypedIrNode(IrNodeKind.FOR, children=[
            TypedIrNode(IrNodeKind.ASSIGN, attrs={"target": "x", "value": "data"},
                        result_type=matrix, operand_types={"data": cluster}),
        ])],
    )
    payload = module_to_dict(module)
    restored = module_from_dict(payload)
    assert module_to_dict(restored) == payload
    assert restored.terminals[0].lv_type.fields[0][1].rank == 2
    assert restored.body[0].children[0].result_type.element_type.element_type.kind == LvTypeKind.DBL
    assert compute_ir_hash(restored) == compute_ir_hash(module)
    restored.terminals[0].lv_type.fields[0][1].element_type.element_type.kind = LvTypeKind.I32
    assert compute_ir_hash(restored) != compute_ir_hash(module)


def test_legacy_aggregate_does_not_invent_element_or_shape():
    from lv_trans.ir.serialize import module_from_dict
    from lv_trans.ir.types import LvTypeKind

    module = module_from_dict({
        "vi_path": "x.vi", "vi_name": "x", "mode": "function", "body": [],
        "terminals": [{"name": "Array", "direction": "input", "type": "Array"}],
    })
    array = module.terminals[0].lv_type
    assert array.kind == LvTypeKind.ARRAY
    assert array.element_type is None
    assert array.rank is None
    assert array.shape == []


def test_interface_hash_changes_with_recursive_type_not_only_kind():
    from lv_trans.graph.interface_parser import ViInterface
    from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection

    iface = ViInterface(terminals=[Terminal(
        "Array", TerminalDirection.INPUT,
        LvType(LvTypeKind.ARRAY, element_type=LvType(LvTypeKind.DBL)),
    )])
    before = iface.interface_hash
    iface.terminals[0].lv_type.element_type.kind = LvTypeKind.I32
    assert iface.interface_hash != before
