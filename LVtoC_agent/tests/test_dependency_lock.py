"""Offline preparation is not dependency resolution or installation evidence."""
import hashlib
import json
import os
from pathlib import Path

import pytest

import lv_trans
from scripts.prepare_dependency_lock import prepare


pytestmark = pytest.mark.contract


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nname="example"\ndependencies=["base>=1; python_version < \'4\'"]\n'
        '[project.optional-dependencies]\ndesktop-web=["web>=2"]\n'
        'test=["test>=3"]\nbuild=["build>=4"]\n', encoding="utf-8")
    return root


def test_prepare_binds_source_and_all_mutable_paths_without_environment_changes(project):
    before = dict(os.environ)
    out = project / "output" / "isolated"
    plan = prepare(out, root=project)
    assert os.environ == before
    assert plan["status"] == "prepared_only"
    assert not plan["resolved"] and not plan["installed_verified"]
    assert plan["requirements"] == ["base>=1; python_version < '4'", "web>=2", "test>=3", "build>=4"]
    assert plan["pyproject_sha256"] == hashlib.sha256((project / "pyproject.toml").read_bytes()).hexdigest()
    assert plan["input_sha256"] == hashlib.sha256((out / "requirements.in").read_bytes()).hexdigest()
    assert json.loads((out / "plan.json").read_text(encoding="utf-8")) == plan
    for value in plan["process_environment"].values():
        assert Path(value).relative_to(out)
    assert plan["process_environment"]["TEMP"] == plan["process_environment"]["TMP"]
    assert "--only-binary=:all:" in plan["download_argv"]
    assert plan["download_argv"][-1] == str(out / "requirements.in")
    assert list((out / "wheelhouse").iterdir()) == []


def test_prepare_existing_directory_preserves_evidence(project):
    out = project / "output" / "owned"
    prepare(out, root=project)
    before = (out / "plan.json").read_bytes()
    with pytest.raises(FileExistsError):
        prepare(out, root=project)
    assert (out / "plan.json").read_bytes() == before


@pytest.mark.parametrize("relative", ["outside", "output", "output/../outside"])
def test_prepare_rejects_nonisolated_destination_before_writing(project, relative):
    with pytest.raises(ValueError):
        prepare(project / relative, root=project)
    assert not (project / "output").exists()


@pytest.mark.parametrize("value", ['"--index-url https://invalid.example"', '"pkg @ https://invalid.example/pkg.whl"'])
def test_prepare_rejects_options_or_direct_urls_before_writing(project, value):
    (project / "pyproject.toml").write_text(
        '[project]\nname="example"\ndependencies=[' + value + ']\n', encoding="utf-8")
    with pytest.raises(ValueError):
        prepare(project / "output" / "rejected", root=project, groups=())
    assert not (project / "output").exists()


def test_prepare_selected_group_and_invalid_group(project):
    plan = prepare(project / "output" / "runtime", root=project, groups=("desktop-web",))
    assert plan["requirements"] == ["base>=1; python_version < '4'", "web>=2"]
    with pytest.raises(ValueError):
        prepare(project / "output" / "bad", root=project, groups=("dev",))
    assert not (project / "output" / "bad").exists()
