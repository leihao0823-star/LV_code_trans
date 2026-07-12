"""C 目标端到端：真实fixture伪代码 → IR → .h/.c 文件对（命名与引用一致性）。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.bridge.agent import TargetLanguage
from lv_trans.codegen.c_gen import CGenerator
from lv_trans.ir.builder import build_ir
from lv_trans.types.naming import vi_to_function_name

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "e2e_real" / "pseudo" / "AddTwo.extract.json"


def test_addtwo_c_file_pair(tmp_path):
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    vi_path = Path(data["vi_path"])
    module = build_ir(vi_path, data["pseudo"], data.get("subvi_info") or "")
    header_content, source_content = CGenerator().generate(module, [])

    # 按 orchestrator._write_sources 的规则落盘
    fn = vi_to_function_name(vi_path, TargetLanguage.C)
    header = tmp_path / f"{fn}.h"
    source = tmp_path / f"{fn}.c"
    header.write_text(header_content, encoding="utf-8")
    source.write_text(source_content, encoding="utf-8")

    # source 的 include 必须指向实际写出的头文件名
    m = re.search(r'#include "([^"]+\.h)"', source_content)
    assert m is not None
    assert m.group(1) == header.name

    # 头文件声明与源文件定义签名一致
    decl = re.search(rf"^(\w[\w ]*\**)\s+{fn}\(([^)]*)\);", header_content, re.M)
    defn = re.search(rf"^(\w[\w ]*\**)\s+{fn}\(([^)]*)\)$", source_content, re.M)
    assert decl is not None, header_content
    assert defn is not None, source_content
    assert decl.groups() == defn.groups()

    # 基本结构完整（M_PI/M_E 兜底宏也用 #ifndef，只查 include guard）
    guard = f"{fn.upper()}_H"
    assert header_content.count(f"#ifndef {guard}") == 1
    assert source_content.count("{") == source_content.count("}")
    # 连线板输出端子 → 指针参数
    assert "double* sum" in header_content


def test_single_vi_pipeline_emit_c(tmp_path):
    """M1 管线 emit_c=True：同一 IR 附带产出 c/<fn>.h/.c。"""
    from lv_trans.pipeline import SingleVIPipeline
    from lv_trans.sdk import SDKLibrary

    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    vi_file = FIXTURE.parents[1] / "AddTwo.vi"
    result = SingleVIPipeline(output_dir=tmp_path, sdk=SDKLibrary(), use_ai=False).run(
        vi_file,
        use_fixture=False,
        pseudo=data["pseudo"],
        subvi_info=data.get("subvi_info") or "",
        run_exec=False,
        emit_c=True,
    )
    assert "1.9 codegen_c" in result.steps
    c_files = result.validation.get("c_files", [])
    assert len(c_files) == 2
    header, source = (Path(p) for p in c_files)
    assert header.is_file() and source.is_file()
    assert header.parent.name == "c"
    text = source.read_text(encoding="utf-8")
    assert f'#include "{header.name}"' in text


def test_generate_from_ir_c_source_header_not_swapped():
    """batch 路径 generate_from_ir 对 C 不得互换 .h/.c（NI Case Structure 语料发现）。"""
    from lv_trans.codegen import generate_from_ir
    from lv_trans.bridge.agent import TargetLanguage
    from lv_trans.ir.nodes import IrModule, IrNodeKind, TypedIrNode

    body = [TypedIrNode(IrNodeKind.RETURN, attrs={"value": "x"}, source_line="return x")]
    module = IrModule(vi_path="D:/x/Foo.vi", vi_name="Foo", mode="function", body=body)
    source, header, _, _ = generate_from_ir(module, [], TargetLanguage.C)
    # source 是 .c 体（#include + 函数定义），header 是 .h 守卫
    assert source.lstrip().startswith('#include')
    assert header.lstrip().startswith("#ifndef")
    assert source.rstrip().endswith("}")
    # 声明（带分号）只在头文件，不在源文件
    assert ");" in header
