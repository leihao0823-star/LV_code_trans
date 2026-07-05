"""Guide framework tests — ProjectScanner, SDK export, context, naming."""

from __future__ import annotations

from pathlib import Path

from lv_trans.bridge.context import ConversionContext
from lv_trans.graph.project_scanner import ProjectScanner
from lv_trans.pipeline.validate import exec_python_file, validate_conversion_result
from lv_trans.sdk import SDKLibrary
from lv_trans.semantic.enrich import SemanticAnalyzer
from lv_trans.semantic.rule_frontend import SemanticBinding
from lv_trans.types.naming import normalize_filename


def test_normalize_filename():
    assert normalize_filename("PMSMMachineProcess.vi") == "pmsmmachineprocess.py"
    assert normalize_filename("StarSim (Test).vi") == "starsim_test.py"


def test_project_scanner_topology(tmp_path: Path):
    root = tmp_path / "proj"
    (root / "a").mkdir(parents=True)
    (root / "b").mkdir(parents=True)
    vi_a = root / "a" / "Leaf.vi"
    vi_b = root / "b" / "Top.vi"
    vi_a.write_text("LV", encoding="utf-8")
    vi_b.write_text("LV", encoding="utf-8")

    pseudo = {
        str(vi_b): f'x=vibridge.subvi(r"{vi_a}", inp)',
        str(vi_a): "y = 1",
    }
    graph = ProjectScanner().scan(root, pseudocode_cache=pseudo)
    assert len(graph.project_vi_paths) == 2
    assert graph.conversion_order.index(str(vi_a)) < graph.conversion_order.index(str(vi_b))
    assert graph.nodes[str(vi_b)].callees
    assert 0 in graph.levels


def test_sdk_export_bundle(tmp_path: Path):
    sdk = SDKLibrary()
    sdk.enums["Mode"] = {"ON": 1, "OFF": 0}
    sdk.clusters["Point"] = {"x": "F64", "y": "F64"}
    sdk.helper_functions[r"D:\lib\Get.vi"] = "def get():\n    return 0\n"
    out = sdk.write_python_bundle(tmp_path)
    assert (out / "enums.py").is_file()
    assert (out / "dataclasses.py").is_file()
    assert (out / "helpers.py").is_file()
    enums = (out / "enums.py").read_text(encoding="utf-8")
    assert "class Mode" in enums
    assert "ON = 1" in enums


def test_exec_python_file(tmp_path: Path):
    script = tmp_path / "hello.py"
    script.write_text('print("ok")\n', encoding="utf-8")
    result = exec_python_file(script, working_directory=tmp_path)
    assert result["run_ok"]
    assert result["exit_code"] == 0


def test_validate_conversion_result_ter_check():
    bad = validate_conversion_result(source="ter_324A = 1", vi_name="test")
    assert not bad["result_ok"]
    good = validate_conversion_result(source="machine_index = 1.0", vi_name="test")
    assert good["result_ok"]


def test_apply_semantic_bindings():
    analyzer = SemanticAnalyzer()
    merged = analyzer.apply_semantic_bindings(
        {"ter_1a": "expr"},
        [SemanticBinding(id="ter_1a", semantic_name="machine_index", confidence=0.9)],
    )
    assert merged["ter_1a"] == "machine_index"


def test_conversion_context_progress():
    ctx = ConversionContext(work_dir="/tmp/out")
    ctx.begin_batch("/proj", work_dir="/tmp/out")
    ctx.vi_list = ["a.vi", "b.vi", "c.vi", "d.vi"]
    ctx.mark_converted("a.vi")
    ctx.mark_converted("b.vi")
    ctx.mark_failed("c.vi", "syntax error")
    summary = ctx.progress_summary()
    assert summary["success"] == 2
    assert summary["failed"] == 1
    assert "75%" in summary["progress"]
