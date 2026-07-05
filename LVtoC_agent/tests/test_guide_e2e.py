"""E2E pipeline smoke test with bundled viscriptpy fixture."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lv_trans.pipeline import SingleVIPipeline
from lv_trans.sdk import SDKLibrary

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "e2e_real"
EXTRACT = FIXTURE_ROOT / "pseudo" / "AddTwo.extract.json"


@pytest.fixture
def add_two_extract() -> dict:
    assert EXTRACT.is_file()
    return json.loads(EXTRACT.read_text(encoding="utf-8"))


def test_e2e_add_two_pipeline(tmp_path: Path, add_two_extract: dict) -> None:
    vi_path = FIXTURE_ROOT / "AddTwo.vi"
    assert vi_path.is_file()

    result = SingleVIPipeline(output_dir=tmp_path, sdk=SDKLibrary()).run(
        vi_path,
        use_fixture=False,
        pseudo=add_two_extract["pseudo"],
        subvi_info=add_two_extract["subvi_info"],
        run_exec=True,
    )

    assert result.ast_ops >= 1
    assert result.steps[-1] == "1.11 result_validate"
    assert Path(result.source_file).is_file()
    assert result.validation.get("syntax_ok")
    ir_file = result.validation.get("ir_file")
    assert ir_file and Path(ir_file).is_file()


def test_ensure_library_signatures_from_info() -> None:
    from lv_trans.pipeline.subvi_cache import ensure_library_signatures

    sdk = SDKLibrary()
    info = add_two_extract_text = (
        "Inputs:\n  a (Double)\nOutputs:\n  Sum (Double)\n"
    )

    def fetch(_path: str) -> str:
        return info

    pending = ensure_library_signatures([r"D:\lib\GetDBL.vi"], sdk, fetch_fn=fetch)
    assert not pending
    assert sdk.get_subvi_signature(r"D:\lib\GetDBL.vi") is not None
