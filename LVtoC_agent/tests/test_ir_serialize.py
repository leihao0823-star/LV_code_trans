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
