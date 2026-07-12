"""M3 双项目共享SDK端到端冒烟：真实fixture伪代码跑完整 seed → 转换 → 回灌链路。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.pipeline import SingleVIPipeline
from lv_trans.pipeline.convert_merge import merge_sdk_into_shared, seed_sdk_from_shared
from lv_trans.sdk import SDKLibrary

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "e2e_real"


@pytest.fixture
def add_two_extract() -> dict:
    extract = FIXTURE_ROOT / "pseudo" / "AddTwo.extract.json"
    assert extract.is_file()
    return json.loads(extract.read_text(encoding="utf-8"))


def test_two_project_shared_sdk_flow(tmp_path: Path, add_two_extract: dict) -> None:
    shared = tmp_path / "shared_sdk"
    add_two_vi = FIXTURE_ROOT / "AddTwo.vi"
    inout_vi = FIXTURE_ROOT / "inout.vi"
    assert add_two_vi.is_file() and inout_vi.is_file()

    # ---- 项目1：转换 AddTwo，回灌共享库 ----
    sdk1 = SDKLibrary()
    r1 = SingleVIPipeline(output_dir=tmp_path / "p1", sdk=sdk1, use_ai=False).run(
        add_two_vi,
        use_fixture=False,
        pseudo=add_two_extract["pseudo"],
        subvi_info=add_two_extract["subvi_info"],
        run_exec=False,
    )
    assert r1.ast_ops >= 1
    assert Path(r1.source_file).is_file()

    back1 = merge_sdk_into_shared(sdk1, shared)
    assert back1.added_functions >= 1

    # ---- 项目2：seed 命中项目1成果（签名+真实代码，零工具调用）----
    sdk2 = SDKLibrary()
    seed = seed_sdk_from_shared(sdk2, shared)
    assert seed is not None and seed.added_functions >= 1
    assert sdk2.get_subvi_signature(str(add_two_vi)) is not None
    key = str(add_two_vi.resolve()).lower()
    assert "def " in sdk2.converted_python.get(key, ""), "seed 应带回真实代码而非空串"

    # ---- 项目2：转换 inout，回灌 ----
    inout_pseudo = (FIXTURE_ROOT / "pseudo" / "inout.pseudo.py").read_text(encoding="utf-8")
    r2 = SingleVIPipeline(output_dir=tmp_path / "p2", sdk=sdk2, use_ai=False).run(
        inout_vi,
        use_fixture=False,
        pseudo=inout_pseudo,
        run_exec=False,
    )
    assert r2.ast_ops >= 1
    assert Path(r2.source_file).is_file()

    back2 = merge_sdk_into_shared(sdk2, shared)
    # AddTwo 已在共享库中不重复计数，仅 inout 为新增
    assert back2.added_functions == 1
    assert back2.conflicts == []

    # ---- 共享库最终状态：两个项目成果齐全，bundle 可用 ----
    final = SDKLibrary.load(shared)
    stems = {Path(k).stem.lower() for k in final.converted_functions}
    assert {"addtwo", "inout"} <= stems
    assert all(code for code in final.converted_python.values())
    assert (shared / "enums.py").is_file()
    assert not (shared / ".lock").exists()
