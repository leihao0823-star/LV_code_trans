"""Tests for extract guard — abort broken VI / missing dependency early."""

from __future__ import annotations

from pathlib import Path

import pytest

from lv_trans.bridge.extract_guard import (
    check_after_extract,
    check_before_extract,
    find_missing_subvi_paths,
)
from lv_trans.common.exceptions import ExtractErrorCode


def test_check_before_extract_missing_vi(tmp_path: Path) -> None:
    missing = tmp_path / "NoSuch.vi"
    result = check_before_extract(missing)
    assert not result.ok
    assert result.error is not None
    assert result.error.code == ExtractErrorCode.VI_NOT_FOUND


def test_check_after_extract_empty_pseudo(tmp_path: Path) -> None:
    vi = tmp_path / "Broken.vi"
    vi.write_bytes(b"fake")
    result = check_after_extract(vi, "", errors=["returned empty"])
    assert not result.ok
    assert result.error is not None
    assert result.error.code in (
        ExtractErrorCode.LV_BROKEN,
        ExtractErrorCode.LV_EMPTY_RESULT,
    )


def test_check_after_extract_missing_subvi(tmp_path: Path) -> None:
    vi = tmp_path / "Caller.vi"
    vi.write_bytes(b"fake")
    pseudo = (
        'out=vibridge.subvi(r"D:\\missing\\StarSim_File_GetDBL.vi", arr, name)\n'
        "out.connectTo(ctl_out.t)"
    )
    result = check_after_extract(vi, pseudo)
    assert not result.ok
    assert result.error is not None
    assert result.error.code == ExtractErrorCode.MISSING_DEPENDENCY
    assert result.missing_deps


def test_find_missing_subvi_skips_placeholder(tmp_path: Path) -> None:
    vi = tmp_path / "Leaf.vi"
    vi.write_bytes(b"fake")
    pseudo = 'x=vibridge.subvi(r"D:/x.vi", a)[0]'
    assert find_missing_subvi_paths(pseudo, anchor=vi) == []


def test_single_vi_aborts_on_failed_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from lv_trans.pipeline.single_vi import SingleVIPipeline

    vi = tmp_path / "Bad.vi"
    vi.write_bytes(b"fake")
    pseudo_dir = tmp_path / "pseudo"
    pseudo_dir.mkdir()
    (pseudo_dir / "Bad.extract.json").write_text(
        '{"extraction_source":"failed","pseudo":"","errors":["broken vi"]}',
        encoding="utf-8",
    )
    pipe = SingleVIPipeline(output_dir=tmp_path / "out", use_ai=False)
    result = pipe.run(vi, use_fixture=True)
    assert result.errors
    assert "1.1 extract_aborted" in result.steps
    assert "1.2 parse" not in result.steps
