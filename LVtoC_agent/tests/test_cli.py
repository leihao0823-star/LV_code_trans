"""Offline CLI routing tests: conversion policy is not an explicit AI opt-in."""

import json
import sys
from types import SimpleNamespace

import pytest

from lv_trans import __main__ as cli
from lv_trans import pipeline
from lv_trans.ai.client import AiConfig
from lv_trans.conversion_config import ConversionConfig


@pytest.fixture(autouse=True)
def forbid_external_services(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Unexpected remote, COM, or AI settings access")

    monkeypatch.setattr("urllib.request.urlopen", forbidden)
    monkeypatch.setattr(AiConfig, "load", forbidden)
    monkeypatch.setattr(cli, "LvTransAgent", forbidden)


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("config_ai,no_ai,expected", [
    (True, False, None),
    (False, False, False),
    (True, True, False),
])
@pytest.mark.parametrize("route", ["single", "folder", "implicit_folder", "deps_first"])
def test_cli_forwards_ai_policy_all_conversion_routes(
    tmp_path, monkeypatch, target, config_ai, no_ai, expected, route
):
    input_path = tmp_path / ("Main.vi" if route == "single" else "project")
    if route == "single":
        input_path.write_bytes(b"fake VI")
    else:
        input_path.mkdir()
    output = tmp_path / "output"
    config_path = tmp_path / "conversion.json"
    config_path.write_text(json.dumps({
        "use_ai": config_ai,
        "output_dir": str(output),
        "target": target,
    }), encoding="utf-8")
    constructed = []
    calls = []

    class FakeSingle:
        def __init__(self, **kwargs):
            constructed.append(kwargs)

        def run(self, path, **kwargs):
            calls.append((path, kwargs))
            return SimpleNamespace(steps=[], source_file=None, validation={}, errors=[])

    class FakeBatch:
        def __init__(self, **kwargs):
            constructed.append(kwargs)

        def convert_folder(self, path, requested_target, output_dir, **kwargs):
            calls.append((path, requested_target, output_dir, kwargs))
            return SimpleNamespace(
                total=0, success=0, degraded=0, partial_success=0,
                reused=0, failed=0, skipped=0, items=[],
            )

    monkeypatch.setattr(pipeline, "SingleVIPipeline", FakeSingle)
    monkeypatch.setattr(cli, "BatchConverter", FakeBatch)
    argv = ["lv_trans", str(input_path), "--config", str(config_path)]
    if no_ai:
        argv.append("--no-ai")
    if route == "single":
        argv.append("--convert")
    elif route != "implicit_folder":
        argv.append("--folder")
    if route == "deps_first":
        from lv_trans.graph import deps_first

        tool_vi = tmp_path / "tools" / "Helper.vi"
        monkeypatch.setattr(deps_first, "default_search_roots", lambda path: [])
        monkeypatch.setattr(deps_first, "plan_deps_first", lambda *a, **k: ([tool_vi], []))
        argv.append("--deps-first")
    monkeypatch.setattr(sys, "argv", argv)

    cli.main()

    assert len(constructed) == 1
    assert constructed[0]["use_ai"] is expected
    if route == "single":
        assert constructed[0]["output_dir"] == output.resolve()
        assert calls == [(input_path, {
            "use_fixture": False, "run_exec": False, "emit_c": target == "c",
        })]
    else:
        assert constructed[0]["config"].use_ai is (config_ai and not no_ai)
        assert len(calls) == (2 if route == "deps_first" else 1)
        assert calls[-1][0] == input_path
        assert all(call[1].value == target for call in calls)
        assert all(call[2] == output.resolve() for call in calls)
        if route == "deps_first":
            assert calls[0][0] == tool_vi.parent
            assert calls[0][3] == {"recursive": False}


def test_cli_default_conversion_config_follows_ai_config(tmp_path, monkeypatch):
    captured = []
    config = ConversionConfig(output_dir=tmp_path / "output")
    monkeypatch.setattr(ConversionConfig, "load", lambda path: config)

    class FakeSingle:
        def __init__(self, **kwargs):
            captured.append(kwargs["use_ai"])

        def run(self, *args, **kwargs):
            return SimpleNamespace(steps=[], source_file=None, validation={}, errors=[])

    monkeypatch.setattr(pipeline, "SingleVIPipeline", FakeSingle)
    monkeypatch.setattr(sys, "argv", ["lv_trans", str(tmp_path / "Main.vi"), "--convert"])
    cli.main()
    assert captured == [None]


def test_extract_only_never_constructs_ai_or_conversion_pipeline(tmp_path, monkeypatch):
    calls = []

    def forbidden(*args, **kwargs):
        raise AssertionError("Extraction must not enter conversion")

    class FakeAgent:
        def extract_and_save(self, task):
            calls.append(task)
            return tmp_path / "extract.json", SimpleNamespace(pseudo_code="fake", errors=[])

    monkeypatch.setattr(cli, "LvTransAgent", FakeAgent)
    monkeypatch.setattr(cli, "BatchConverter", forbidden)
    monkeypatch.setattr(pipeline, "SingleVIPipeline", forbidden)
    monkeypatch.setattr(ConversionConfig, "load", lambda path: ConversionConfig())
    monkeypatch.setattr(sys, "argv", ["lv_trans", str(tmp_path / "Main.vi"), "--no-ai"])
    cli.main()
    assert len(calls) == 1
    assert calls[0].vi_path == tmp_path / "Main.vi"
