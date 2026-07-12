"""M4 回归：真实 StarSim ZigZag IR 生成的 C 必须零 Python 残留、零注释兜底。

fixture 来自实际转换产物（output/starsim_validate/m1_ai_zigzag），
固化于此防止 C 后端能力倒退。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.codegen.c_gen import CGenerator
from lv_trans.ir.nodes import IrModule, IrNodeKind, TypedIrNode

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ir" / "starsim_fpga_zigzagv1v2v3cal.json"

# 这些前缀出现在生成的C里即为翻译失败
_PY_MARKERS = ("vimath.", "vilogic.", "viarray.", "vicluster.", "panel.", " ** ")


@pytest.fixture(scope="module")
def zigzag_c() -> tuple[str, str]:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    body = [
        TypedIrNode(
            IrNodeKind(n["kind"]),
            attrs=n.get("attrs", {}),
            source_line=n.get("source_line"),
        )
        for n in data["body"]
    ]
    module = IrModule(
        vi_path="D:/starsim/ZigZagV1V2V3Cal.vi",
        vi_name=data.get("vi_name", "ZigZag"),
        mode=data.get("mode", "function"),
        body=body,
    )
    return CGenerator().generate(module, [])


def test_no_python_residue(zigzag_c):
    _, source = zigzag_c
    residue = [
        line for line in source.splitlines()
        if any(m in line for m in _PY_MARKERS)
    ]
    assert residue == []


def test_no_comment_fallback(zigzag_c):
    _, source = zigzag_c
    comments = [l.strip() for l in source.splitlines() if l.strip().startswith("/*")]
    # 本fixture模块未带端子信息，输出接线降级为可见注释——这是唯一允许的注释类别
    assert all(c.startswith("/* output wire:") for c in comments), comments


def test_key_statements_emitted(zigzag_c):
    _, source = zigzag_c
    assert "double ter_01AA = fabs(ctl_Phase_shift);" in source
    assert "double ter_012B = sqrt(3.000000);" in source
    assert (
        "double ter_015C = ((ctl_s2delta_) ? (ter_012B) : (1.000000));" in source
    )


def test_output_wiring_with_terminals():
    """带输出端子的模块：connectTo 发射为指针参数写。"""
    from lv_trans.codegen.c_gen import CGenerator
    from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection

    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    body = [
        TypedIrNode(IrNodeKind(n["kind"]), attrs=n.get("attrs", {}), source_line=n.get("source_line"))
        for n in data["body"]
    ]
    terminals = [
        Terminal(name="Phase_shift", direction=TerminalDirection.INPUT,
                 lv_type=LvType(kind=LvTypeKind.DBL)),
        Terminal(name="winding3", direction=TerminalDirection.OUTPUT,
                 lv_type=LvType(kind=LvTypeKind.DBL)),
    ]
    module = IrModule(
        vi_path="D:/starsim/ZigZag.vi", vi_name="ZigZag", mode="function",
        terminals=terminals, body=body,
    )
    _, source = CGenerator().generate(module, [])
    assert "double* winding3" in source  # 签名
    assert "*winding3 = ter_0175;" in source  # 输出写
    assert "/* output wire: ctl_winding3" not in source  # 不再降级


def test_braces_balanced_and_wellformed(zigzag_c):
    header, source = zigzag_c
    assert source.count("{") == source.count("}")
    # 每条语句行以 ; { } 结束；函数签名行（{ 在下一行）以 ) 结束
    for line in source.splitlines():
        s = line.strip()
        if not s or s.startswith(("#", "/*")):
            continue
        assert re.search(r"[;{})]$", s), f"malformed C line: {s}"
