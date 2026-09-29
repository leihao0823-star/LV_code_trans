"""D6 资产同步与只读校验：仅使用临时目录，不触碰真实 webassets。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import sync_workbench_assets as assets


def _write(root: Path, relative: str, content: bytes) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _snapshot(root: Path) -> dict:
    """记录目录/文件身份、修改时间和内容；读取本身可能更新 atime，故不比较它。"""
    result = {}
    for path in [root] + sorted(root.rglob("*")):
        stat = path.stat()
        result[path.relative_to(root).as_posix()] = (
            path.is_dir(), stat.st_mode, stat.st_ino, stat.st_mtime_ns,
            stat.st_ctime_ns, None if path.is_dir() else path.read_bytes(),
        )
    return result


def _forbid_writes(monkeypatch) -> None:
    original_open = Path.open

    def read_only_open(self, mode="r", *args, **kwargs):
        assert not any(flag in mode for flag in "wax+"), "check attempted a write"
        return original_open(self, mode, *args, **kwargs)

    def forbidden(*args, **kwargs):
        pytest.fail("check attempted a filesystem mutation")

    monkeypatch.setattr(Path, "open", read_only_open)
    for name in ("mkdir", "unlink", "rmdir", "rename", "replace", "touch", "chmod"):
        monkeypatch.setattr(Path, name, forbidden)
    monkeypatch.setattr(os, "utime", forbidden)


@pytest.mark.parametrize("check", [False, True])
@pytest.mark.parametrize("build_state", ["absent", "no_index", "index_directory"])
@pytest.mark.parametrize("target_exists", [False, True])
def test_missing_build_has_no_side_effects(tmp_path, monkeypatch, capsys, check, build_state, target_exists):
    source = tmp_path / "build"
    target = tmp_path / "package" / "webassets"
    if build_state != "absent":
        _write(source, "assets/app.js", b"build")
    if build_state == "index_directory":
        (source / "index.html").mkdir()
    if target_exists:
        _write(target, "index.html", b"keep old build")
        (target / "empty").mkdir()
    before = _snapshot(tmp_path)
    with monkeypatch.context() as guard:
        _forbid_writes(guard)
        assert assets.sync(source, target, check=check) == 2
    assert _snapshot(tmp_path) == before
    assert "index.html" in capsys.readouterr().err


def test_sync_nested_files_updates_bytes_and_preserves_unchanged(tmp_path, capsys):
    source, target = tmp_path / "build", tmp_path / "package"
    _write(source, "index.html", b"new index")
    _write(source, "assets/nested/app.js", b"\x00\xffnew\r\n")
    _write(source, "assets/style.css", b"same")
    _write(target, "index.html", b"old index")
    unchanged = _write(target, "assets/style.css", b"same")
    os.utime(str(unchanged), ns=(1000000000, 1000000000))
    before = unchanged.stat().st_mtime_ns

    assert assets.sync(source, target) == 0
    assert {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()} == {
        p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()
    }
    assert unchanged.stat().st_mtime_ns == before
    assert "3 个文件" in capsys.readouterr().out


def test_sync_creates_target_and_prunes_stale_files_and_empty_directories(tmp_path):
    source, target = tmp_path / "build", tmp_path / "package" / "webassets"
    _write(source, "index.html", b"index")
    _write(source, "assets/new.js", b"new")
    assert assets.sync(source, target) == 0

    _write(target, "assets/old.js", b"stale")
    _write(target, "obsolete/deep/old.js", b"stale")
    (target / "empty" / "nested").mkdir(parents=True)
    assert assets.sync(source, target) == 0
    assert not (target / "assets/old.js").exists()
    assert not (target / "obsolete").exists()
    assert not (target / "empty").exists()
    assert (target / "assets/new.js").read_bytes() == b"new"


@pytest.mark.parametrize(
    "state, expected, diagnostic",
    [
        ("equal", 0, ""),
        ("missing", 1, "目标缺失"),
        ("extra", 1, "目标额外"),
        ("changed", 1, "内容不同"),
        ("absent", 1, "目标缺失"),
        ("all_different", 1, "内容不同"),
    ],
)
def test_check_compares_files_and_bytes_without_any_writes(tmp_path, monkeypatch, capsys, state, expected, diagnostic):
    source, target = tmp_path / "build", tmp_path / "package" / "webassets"
    _write(source, "index.html", b"index")
    _write(source, "assets/nested/app.js", b"\x00\xffA")
    if state != "absent":
        _write(target, "index.html", b"index")
        _write(target, "assets/nested/app.js", b"\x00\xffA")
        (target / "empty" / "nested").mkdir(parents=True)
    if state in ("missing", "all_different"):
        (target / "assets/nested/app.js").unlink()
    if state in ("extra", "all_different"):
        _write(target, "assets/old.js", b"extra")
    if state == "changed":
        changed = _write(target, "assets/nested/app.js", b"\x00\xffB")
        source_stat = (source / "assets/nested/app.js").stat()
        os.utime(str(changed), ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
    if state == "all_different":
        _write(target, "index.html", b"other")
    before = _snapshot(tmp_path)

    with monkeypatch.context() as guard:
        _forbid_writes(guard)
        assert assets.sync(source, target, check=True) == expected
    assert _snapshot(tmp_path) == before
    captured = capsys.readouterr()
    if expected:
        assert diagnostic in captured.err
        assert not captured.out
        if state == "all_different":
            assert "目标缺失" in captured.err
            assert "目标额外" in captured.err
    else:
        assert "校验一致：2 个文件" in captured.out
        assert not captured.err


def test_check_diagnostics_are_sorted_classified_and_bounded(tmp_path, capsys):
    source, target = tmp_path / "build", tmp_path / "package"
    _write(source, "index.html", b"index")
    _write(target, "index.html", b"other")
    for index in reversed(range(15)):
        _write(source, "missing/{:02d}.js".format(index), b"new")
        _write(target, "extra/{:02d}.js".format(index), b"old")
        _write(source, "changed/{:02d}.js".format(index), b"new")
        _write(target, "changed/{:02d}.js".format(index), b"old")

    assert assets.sync(source, target, check=True) == 1
    diagnostic = capsys.readouterr().err
    assert "目标缺失：15 个文件" in diagnostic
    assert "目标额外：15 个文件" in diagnostic
    assert "内容不同：16 个文件" in diagnostic
    assert len(diagnostic.splitlines()) == 3 * (assets.DIAGNOSTIC_LIMIT + 2)
    for category in ("missing", "extra", "changed"):
        assert diagnostic.index(category + "/00.js") < diagnostic.index(category + "/09.js")
        assert category + "/10.js" not in diagnostic
    assert "另有 5 项未列出" in diagnostic
    assert "另有 6 项未列出" in diagnostic


def test_diagnostic_path_length_is_bounded(capsys):
    assets._report_differences("目标额外", {Path("x" * 500)})
    lines = capsys.readouterr().err.splitlines()
    assert len(lines[1]) == 2 + assets.DIAGNOSTIC_PATH_LIMIT + 3
    assert lines[1].endswith("...")


@pytest.mark.parametrize("argv, check, result", [([], False, 0), (["--check"], True, 0), (["--check"], True, 1), (["--check"], True, 2)])
def test_main_dispatches_mode_and_propagates_exit_code(monkeypatch, argv, check, result):
    calls = []

    def fake_sync(**kwargs):
        calls.append(kwargs)
        return result

    monkeypatch.setattr(assets, "sync", fake_sync)
    monkeypatch.setattr(sys, "argv", ["sync_workbench_assets.py"] + argv)
    assert assets.main() == result
    assert calls == [{"check": check}]
