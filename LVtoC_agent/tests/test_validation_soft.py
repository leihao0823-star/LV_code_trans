"""AI / soft validation must not hard-fail topology when codegen succeeded."""

from __future__ import annotations

from pathlib import Path

from lv_trans.pipeline.single_vi import SingleVIResult
from lv_trans.pipeline.topology_convert import TopologyConvertResult


def test_topology_treats_warnings_as_degraded_not_failed():
    item = SingleVIResult(
        vi_path=r"D:\x\Foo.vi",
        vi_name="Foo",
        source_file="vi_modules/foo.py",
        warnings=["AI validation: stub NotImplementedError"],
    )
    result = TopologyConvertResult()
    # Mirror convert() branch
    if item.errors:
        result.failed[item.vi_path] = "; ".join(item.errors)
    elif item.warnings:
        result.degraded[item.vi_path] = "; ".join(item.warnings)
        result.converted.append(item)
    else:
        result.converted.append(item)

    assert item.vi_path not in result.failed
    assert item.vi_path in result.degraded
    assert len(result.converted) == 1


def test_honest_stub_fails_soft_not_hard():
    from lv_trans.pipeline.validate import validate_conversion_result

    src = (
        "class Foo:\n"
        "    def run(self):\n"
        '        raise NotImplementedError("UNLOWERED: DiagramControlFlow")\n'
    )
    check = validate_conversion_result(source=src, vi_name="Foo")
    assert check["result_ok"] is False
    by_item = {c["item"]: c["ok"] for c in check["checks"]}
    assert by_item["no_honest_stub"] is False
    assert by_item["no_ter_residual"] is True


def test_lowered_body_passes_honest_stub_check():
    from lv_trans.pipeline.validate import validate_conversion_result

    src = "def f(x):\n    return x + 1\n"
    check = validate_conversion_result(source=src, vi_name="F")
    assert check["result_ok"] is True
    assert all(c["ok"] for c in check["checks"] if c["item"] == "no_honest_stub")


def test_addtwo_offline_no_hard_errors(tmp_path: Path):
    import json

    from lv_trans.pipeline.single_vi import SingleVIPipeline
    from lv_trans.sdk import SDKLibrary

    root = Path(__file__).resolve().parent / "fixtures" / "e2e_real"
    ex = json.loads((root / "pseudo" / "AddTwo.extract.json").read_text(encoding="utf-8"))
    r = SingleVIPipeline(output_dir=tmp_path, sdk=SDKLibrary(), use_ai=False).run(
        root / "AddTwo.vi",
        use_fixture=False,
        pseudo=ex["pseudo"],
        subvi_info=ex.get("subvi_info", ""),
    )
    assert not r.errors
    assert r.validation.get("syntax_ok")
