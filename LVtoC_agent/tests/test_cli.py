"""Explicit legacy CLI routing contracts and shared conversion configuration.

Default lvkit routing is covered by test_saved_graph_provider; Advisor remains
an explicit comparison route and must preserve its prior result contracts.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lv_trans import __main__ as cli
from lv_trans import pipeline
from lv_trans import conversion_config
from lv_trans.ai.client import AiConfig
from lv_trans.conversion_config import ConversionBooleanError, ConversionConfig


@pytest.mark.parametrize("field", ["use_ai", "recursive", "run_golden"])
def test_conversion_config_rejects_string_boolean(field):
    with pytest.raises((ValueError, TypeError)):
        ConversionConfig.from_dict({field: "false"})


@pytest.fixture(autouse=True)
def forbid_external_services(monkeypatch):
    original_main = cli.main
    def legacy_main(argv=None, **options):
        values = list(sys.argv[1:] if argv is None else argv)
        return original_main(values + ["--frontend", "advisor"], **options)
    monkeypatch.setattr(cli, "main", legacy_main)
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


BOOLEAN_DEFAULTS = {
    "recursive": True, "force": False, "resume": False,
    "use_ai": True, "run_golden": False, "deps_first": False,
}
INVALID_BOOLEANS = ["false", "true", "", "other", 0, 1, -1, 0.0, 1.0,
                    float("nan"), float("inf"), None, [], [False], {}, {"value": True}]


@pytest.mark.parametrize("field", BOOLEAN_DEFAULTS)
@pytest.mark.parametrize("value", INVALID_BOOLEANS)
@pytest.mark.parametrize("source", ["dict", "constructor", "json"])
def test_conversion_boolean_matrix_rejects_explicit_non_bool(tmp_path, field, value, source):
    with pytest.raises(ConversionBooleanError, match=f"^{field} must be a boolean$"):
        if source == "dict":
            ConversionConfig.from_dict({field: value})
        elif source == "constructor":
            ConversionConfig(**{field: value})
        else:
            path = tmp_path / "conversion.json"
            path.write_text(json.dumps({field: value}), encoding="utf-8")
            ConversionConfig.load(path)


@pytest.mark.parametrize("field", BOOLEAN_DEFAULTS)
@pytest.mark.parametrize("value", [(), (True,), set(), {True}])
def test_conversion_booleans_reject_python_collections(field, value):
    with pytest.raises(ConversionBooleanError):
        ConversionConfig.from_dict({field: value})
    with pytest.raises(ConversionBooleanError):
        ConversionConfig(**{field: value})
    with pytest.raises(ConversionBooleanError):
        ConversionConfig().merge_cli(**{field: value})


def test_conversion_booleans_do_not_call_untrusted_truthiness():
    class TruthinessTrap:
        def __bool__(self):
            pytest.fail("Boolean coercion must not be used")

        def __eq__(self, other):
            pytest.fail("Boolean validation must not compare values for equality")

    for field in BOOLEAN_DEFAULTS:
        with pytest.raises(ConversionBooleanError):
            ConversionConfig.from_dict({field: TruthinessTrap()})
        with pytest.raises(ConversionBooleanError):
            ConversionConfig(**{field: TruthinessTrap()})
        config = ConversionConfig()
        before = config.to_dict()
        with pytest.raises(ConversionBooleanError):
            config.merge_cli(target="c", output="changed", **{field: TruthinessTrap()})
        assert config.to_dict() == before


@pytest.mark.parametrize("field", BOOLEAN_DEFAULTS)
@pytest.mark.parametrize("value", [True, False])
def test_conversion_boolean_legal_values_json_roundtrip_and_cli_merge(tmp_path, field, value):
    config = ConversionConfig.from_dict({field: value})
    assert getattr(ConversionConfig(**{field: value}), field) is value
    path = tmp_path / "config.json"
    original = json.dumps(config.to_dict())
    path.write_text(original, encoding="utf-8")
    loaded = ConversionConfig.load(path)
    assert loaded.to_dict() == config.to_dict()
    assert getattr(loaded, field) is value
    assert loaded.merge_cli(**{field: not value}) is loaded
    assert getattr(loaded, field) is not value
    loaded.merge_cli(**{field: None})
    assert getattr(loaded, field) is not value
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("field", BOOLEAN_DEFAULTS)
@pytest.mark.parametrize("value", [v for v in INVALID_BOOLEANS if v is not None])
def test_conversion_cli_merge_rejects_before_any_partial_mutation(field, value):
    config = ConversionConfig()
    before = config.to_dict()
    with pytest.raises(ConversionBooleanError):
        config.merge_cli(target="c", output="changed", **{field: value})
    assert config.to_dict() == before


def test_conversion_defaults_and_decimal_string_adapter_remain_compatible():
    for config in (ConversionConfig(), ConversionConfig.from_dict({})):
        for field, value in BOOLEAN_DEFAULTS.items():
            assert getattr(config, field) is value
    # A04b explicitly retires ignored unknown keys; before.zip preserves the old assertion.
    config = ConversionConfig.from_dict({"max_retries": "4", "top_callees": "2"})
    assert config.max_retries == 4
    assert config.top_callees == 2


def test_conversion_load_preserves_file_precedence_then_environment(tmp_path, monkeypatch):
    package = tmp_path / "package"
    working = tmp_path / "working"
    (package / "lv_trans").mkdir(parents=True)
    (package / "config").mkdir()
    (working / "config").mkdir(parents=True)
    monkeypatch.setattr(conversion_config, "__file__", str(package / "lv_trans/conversion_config.py"))
    monkeypatch.chdir(working)
    monkeypatch.setenv("LV_TRANS_TARGET", "c")
    monkeypatch.setenv("LV_TRANS_OUTPUT", "environment")
    monkeypatch.setenv("LV_TRANS_MODE", "ci")
    paths = [tmp_path / "explicit.json", working / "config/conversion.json", package / "config/conversion.json"]
    for index, path in enumerate(paths):
        path.write_text(json.dumps({"output_dir": str(index), "use_ai": False}), encoding="utf-8")
    for index, path in enumerate(paths):
        config = ConversionConfig.load(paths[0] if index == 0 else None)
        assert config.output_dir == Path(str(index))
        assert config.target.value == "python"
        assert config.use_ai is False
        path.unlink()
    with pytest.raises(ValueError):
        ConversionConfig.load(paths[0])  # A04b explicit missing path no longer falls back.
    config = ConversionConfig.load()
    assert config.target.value == "c"
    assert config.output_dir == Path("environment")
    assert config.mode.value == "ci"
    for field, value in BOOLEAN_DEFAULTS.items():
        assert getattr(config, field) is value


@pytest.mark.parametrize("field,override", [
    ("recursive", "--no-recursive"), ("force", "--force"), ("resume", "--resume"),
    ("use_ai", "--no-ai"), ("run_golden", "--golden"), ("deps_first", "--deps-first"),
])
@pytest.mark.parametrize("route", [[], ["--convert"], ["--folder"]])
def test_cli_rejects_invalid_json_before_construction_scan_or_override(
    tmp_path, monkeypatch, capsys, field, override, route
):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({field: "false"}), encoding="utf-8")

    def forbidden(*args, **kwargs):
        pytest.fail("Invalid config must fail before construction or input scanning")

    monkeypatch.setattr(cli, "BatchConverter", forbidden)
    monkeypatch.setattr(pipeline, "SingleVIPipeline", forbidden)
    monkeypatch.setattr(Path, "is_dir", forbidden)
    monkeypatch.setattr(sys, "argv", ["lv_trans", "unscanned.vi", "--config", str(path), override] + route)
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert f"{field} must be a boolean" in captured.err
    assert captured.out == ""


def test_cli_projects_selected_json_syntax_error_to_config_exit(tmp_path, monkeypatch, capsys):
    path = tmp_path / "broken.json"
    path.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["lv_trans", "unused.vi", "--config", str(path)])
    # A04b makes selected-source JSON syntax a classified config error.
    with pytest.raises(SystemExit) as raised:
        cli.main()
    assert raised.value.code == 2
    assert "source is not valid JSON" in capsys.readouterr().err


@pytest.mark.parametrize("field,flag,override", [
    ("recursive", "--no-recursive", False), ("force", "--force", True),
    ("resume", "--resume", True), ("use_ai", "--no-ai", False),
    ("run_golden", "--golden", True), ("deps_first", "--deps-first", True),
])
@pytest.mark.parametrize("explicit_flag", [False, True])
def test_cli_legal_boolean_precedence(field, flag, override, explicit_flag, tmp_path, monkeypatch):
    folder = tmp_path / "input"
    folder.mkdir()
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({field: not override}), encoding="utf-8")
    captured = []

    class AcceptedConfig(Exception):
        pass

    def capture_batch(**kwargs):
        captured.append(kwargs["config"])
        raise AcceptedConfig

    monkeypatch.setattr(cli, "BatchConverter", capture_batch)
    argv = ["lv_trans", str(folder), "--folder", "--config", str(config_path)]
    if explicit_flag:
        argv.append(flag)
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(AcceptedConfig):
        cli.main()
    assert len(captured) == 1
    assert getattr(captured[0], field) is (override if explicit_flag else not override)


@pytest.mark.parametrize("errors,warnings", [([], []), ([], ["degraded"]),
                                             (["syntax failed"], []),
                                             (["strict review blocked"], ["degraded"])])
def test_cli_single_exit_tracks_errors_not_warnings(tmp_path, monkeypatch, capsys, errors, warnings):
    calls = []
    source = str(tmp_path / "candidate.py")

    class FakeSingle:
        def __init__(self, **kwargs):
            assert kwargs["use_ai"] is False

        def run(self, path, **kwargs):
            calls.append((path, kwargs))
            return SimpleNamespace(steps=["codegen"], source_file=source,
                                   validation={}, errors=errors, warnings=warnings)

    monkeypatch.setattr(pipeline, "SingleVIPipeline", FakeSingle)
    monkeypatch.setattr(ConversionConfig, "load", lambda path: ConversionConfig())
    path = tmp_path / "Main.vi"
    monkeypatch.setattr(sys, "argv", ["lv_trans", str(path), "--convert", "--no-ai"])
    if errors:
        with pytest.raises(SystemExit) as raised:
            cli.main()
        assert raised.value.code == 1
    else:
        assert cli.main() is None
    assert calls == [(path, {"use_fixture": False, "run_exec": False, "emit_c": False})]
    output = capsys.readouterr()
    assert output.err == ""
    assert "[OK] Steps: codegen" in output.out
    assert "[OK] Python: " + source in output.out
    for error in errors:
        assert "  - " + error in output.out


@pytest.mark.parametrize("pseudo,errors", [("", []), ("", ["extract failed"]),
                                           ("pseudo", []), ("pseudo", ["recoverable interface failure"])])
def test_cli_extract_exit_preserves_recoverable_degradation(tmp_path, monkeypatch, capsys, pseudo, errors):
    calls = []
    record = tmp_path / "extract.json"

    class FakeAgent:
        def extract_and_save(self, task):
            calls.append(task)
            return record, SimpleNamespace(pseudo_code=pseudo, errors=errors)

    monkeypatch.setattr(cli, "LvTransAgent", FakeAgent)
    monkeypatch.setattr(ConversionConfig, "load", lambda path: ConversionConfig())
    monkeypatch.setattr(sys, "argv", ["lv_trans", str(tmp_path / "Main.vi"), "--no-ai"])
    if pseudo:
        assert cli.main() is None
    else:
        with pytest.raises(SystemExit) as raised:
            cli.main()
        assert raised.value.code == 1
    assert len(calls) == 1
    output = capsys.readouterr()
    assert output.err == ""
    assert "[OK] Extract record: " + str(record) in output.out
    for error in errors:
        assert "  - " + error in output.out


@pytest.mark.parametrize("statuses", [
    ["failed"], ["success"], ["partial_success"], ["degraded"],
    ["reused"], ["skipped"], ["empty"],
    ["failed", "success"], ["success", "failed"],
    ["failed", "success", "success"], ["success", "failed", "success"],
    ["failed", "failed", "success"], ["partial_success", "success"],
])
def test_cli_batch_exit_accumulates_only_known_failures(tmp_path, monkeypatch, capsys, statuses):
    from lv_trans.batch.orchestrator import BatchResult
    from lv_trans.graph import deps_first

    folder = tmp_path / "project"
    folder.mkdir()
    output_dir = tmp_path / "output"
    tools = [tmp_path / ("tool%d" % index) / "Helper.vi" for index in range(len(statuses) - 1)]
    expected_paths = [path.parent for path in tools] + [folder]
    calls = []

    class FakeBatch:
        def __init__(self, **kwargs):
            assert kwargs["use_ai"] is False

        def convert_folder(self, path, target, output, **kwargs):
            status = statuses[len(calls)]
            calls.append((path, target.value, output, kwargs))
            result = BatchResult(root=str(path), target=target.value, total=int(status != "empty"))
            if status != "empty":
                setattr(result, status, 1)
            return result

    monkeypatch.setattr(cli, "BatchConverter", FakeBatch)
    monkeypatch.setattr(ConversionConfig, "load", lambda path: ConversionConfig(output_dir=output_dir))
    monkeypatch.setattr(deps_first, "default_search_roots", lambda path: [])
    monkeypatch.setattr(deps_first, "plan_deps_first", lambda *a, **k: (tools, []))
    argv = ["lv_trans", str(folder), "--folder", "--target", "c", "--no-ai"]
    if tools:
        argv.append("--deps-first")
    monkeypatch.setattr(sys, "argv", argv)
    if "failed" in statuses:
        with pytest.raises(SystemExit) as raised:
            cli.main()
        assert raised.value.code == 1
    else:
        assert cli.main() is None
    assert [call[0] for call in calls] == expected_paths
    assert all(call[1] == "c" and call[2] == output_dir.resolve() for call in calls)
    assert [call[3] for call in calls] == [{"recursive": False}] * len(tools) + [{"recursive": True}]
    output = capsys.readouterr()
    assert output.err == ""
    assert "[OK] Batch report:" in output.out
    assert "failed=%d" % int(statuses[-1] == "failed") in output.out


@pytest.mark.parametrize("route", ["single", "folder", "extract"])
def test_cli_does_not_reclassify_unexpected_business_exception(tmp_path, monkeypatch, route):
    failure = RuntimeError("business exception")

    def fail(*args, **kwargs):
        raise failure

    folder = tmp_path / "project"
    folder.mkdir()
    monkeypatch.setattr(cli, "BatchConverter", fail)
    monkeypatch.setattr(cli, "LvTransAgent", fail)
    monkeypatch.setattr(pipeline, "SingleVIPipeline", fail)
    monkeypatch.setattr(ConversionConfig, "load", lambda path: ConversionConfig())
    argv = ["lv_trans", str(folder if route == "folder" else tmp_path / "Main.vi"), "--no-ai"]
    if route == "single":
        argv.append("--convert")
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(RuntimeError) as raised:
        cli.main()
    assert raised.value is failure


@pytest.mark.parametrize("errors", [[], ["conversion failed"]])
def test_cli_module_entry_propagates_business_exit(tmp_path, monkeypatch, errors):
    import runpy

    monkeypatch.delitem(sys.modules, "lv_trans.__main__", raising=False)
    calls = []

    class FakeSingle:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def run(self, *args, **kwargs):
            return SimpleNamespace(steps=[], source_file="", validation={}, errors=errors)

    monkeypatch.setattr(pipeline, "SingleVIPipeline", FakeSingle)
    monkeypatch.setattr(ConversionConfig, "load", lambda path: ConversionConfig())
    monkeypatch.setattr(sys, "argv", ["lv_trans", str(tmp_path / "Main.vi"), "--convert", "--no-ai", "--frontend", "advisor"])
    if errors:
        with pytest.raises(SystemExit) as raised:
            runpy.run_module("lv_trans", run_name="__main__")
        assert raised.value.code == 1
    else:
        runpy.run_module("lv_trans", run_name="__main__")
    assert len(calls) == 1
    assert calls[0]["use_ai"] is False


@pytest.mark.parametrize("arguments", [[], ["Main.vi", "--target", "invalid"],
                                      ["Main.vi", "--unknown-option"]])
def test_cli_argument_errors_keep_code_two_before_config(monkeypatch, capsys, arguments):
    def forbidden(*args, **kwargs):
        pytest.fail("Invalid arguments must not load config or start work")

    monkeypatch.setattr(ConversionConfig, "load", forbidden)
    monkeypatch.setattr(cli, "BatchConverter", forbidden)
    monkeypatch.setattr(pipeline, "SingleVIPipeline", forbidden)
    monkeypatch.setattr(sys, "argv", ["lv_trans"] + arguments)
    with pytest.raises(SystemExit) as raised:
        cli.main()
    assert raised.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "error:" in output.err


@pytest.mark.parametrize("field,minimum", [("max_retries", 1), ("top_callees", 0)])
@pytest.mark.parametrize("value", [True, False, 1.0, 1.5, float("nan"), float("inf"), None, [], {}])
@pytest.mark.parametrize("source", ["constructor", "dict", "merge"])
def test_conversion_budget_types_are_not_coerced(field, minimum, value, source):
    if source == "merge" and value is None:
        config = ConversionConfig()
        before = config.to_dict()
        assert config.merge_cli(**{field: None}) is config
        assert config.to_dict() == before
        return
    with pytest.raises(ValueError):
        if source == "constructor":
            ConversionConfig(**{field: value})
        elif source == "dict":
            ConversionConfig.from_dict({field: value})
        else:
            config = ConversionConfig()
            before = config.to_dict()
            try:
                config.merge_cli(target="c", output="changed", **{field: value})
            finally:
                assert config.to_dict() == before


@pytest.mark.parametrize("field,minimum", [("max_retries", 1), ("top_callees", 0)])
def test_conversion_budget_minimum_and_no_invented_upper_limit(field, minimum):
    for value in [minimum, 10 ** 50]:
        assert getattr(ConversionConfig(**{field: value}), field) == value
        assert getattr(ConversionConfig.from_dict({field: str(value)}), field) == value
    for source in ["constructor", "dict", "merge"]:
        with pytest.raises(ValueError):
            if source == "constructor":
                ConversionConfig(**{field: minimum - 1})
            elif source == "dict":
                ConversionConfig.from_dict({field: minimum - 1})
            else:
                ConversionConfig().merge_cli(**{field: minimum - 1})


@pytest.mark.parametrize("value", ["1.0", "1e2", "1_000", "１２", "١٢", "", " ", "+", "--2"])
@pytest.mark.parametrize("field", ["max_retries", "top_callees"])
def test_conversion_decimal_string_adapter_rejects_other_formats(field, value):
    with pytest.raises(ValueError):
        ConversionConfig.from_dict({field: value})


def test_conversion_decimal_string_adapter_is_transport_only():
    config = ConversionConfig.from_dict({"max_retries": " +004 ", "top_callees": " -0 "})
    assert (config.max_retries, config.top_callees) == (4, 0)
    for field in ["max_retries", "top_callees"]:
        with pytest.raises(ValueError):
            ConversionConfig(**{field: "4"})
        with pytest.raises(ValueError):
            ConversionConfig().merge_cli(**{field: "4"})


@pytest.mark.parametrize("data", [None, [], 0, "{}", {"unexpected": "private-content"},
                                 {"target": None}, {"mode": None}, {"output_dir": None}])
def test_conversion_object_unknown_and_null_are_explicit_errors(data):
    with pytest.raises(ValueError) as raised:
        ConversionConfig.from_dict(data)
    assert "private-content" not in str(raised.value)
    assert raised.value.code in ("object_required", "unknown_field", "invalid_field")


@pytest.mark.parametrize("field,valid,enum", [
    ("target", " C ", cli.TargetLanguage.C),
    ("mode", " CI ", conversion_config.ConversionMode.CI),
])
def test_conversion_enum_adapters_and_typed_constructor(field, valid, enum):
    assert getattr(ConversionConfig.from_dict({field: valid}), field) is enum
    assert getattr(ConversionConfig().merge_cli(**{field: valid}), field) is enum
    assert getattr(ConversionConfig(**{field: enum}), field) is enum
    with pytest.raises(ValueError):
        ConversionConfig(**{field: valid})
    for value in ["", " ", "unknown", 1, False, [], {}]:
        with pytest.raises(ValueError):
            ConversionConfig.from_dict({field: value})
        config = ConversionConfig()
        before = config.to_dict()
        with pytest.raises(ValueError):
            config.merge_cli(output="changed", **{field: value})
        assert config.to_dict() == before


@pytest.mark.parametrize("value", ["", "  ", "a\x00b", 1, False, []])
def test_conversion_path_adapter_rejects_invalid_without_mutation(value):
    with pytest.raises(ValueError):
        ConversionConfig.from_dict({"output_dir": value})
    config = ConversionConfig()
    before = config.to_dict()
    with pytest.raises(ValueError):
        config.merge_cli(target="c", output=value)
    assert config.to_dict() == before


def test_conversion_path_is_typed_and_not_resolved_or_created(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    relative = Path(" uncreated /child ")
    for config in [ConversionConfig(output_dir=relative),
                   ConversionConfig.from_dict({"output_dir": str(relative)}),
                   ConversionConfig().merge_cli(output=str(relative))]:
        assert config.output_dir == relative
        assert not config.output_dir.exists()
    assert ConversionConfig(output_dir=Path(".")).output_dir == Path(".")
    with pytest.raises(ValueError):
        ConversionConfig(output_dir="output")
    with pytest.raises(ValueError):
        ConversionConfig(output_dir=Path("a\x00b"))


@pytest.fixture
def isolated_conversion_sources(tmp_path, monkeypatch):
    working = tmp_path / "working"
    package = tmp_path / "package"
    working.mkdir()
    (package / "lv_trans").mkdir(parents=True)
    (package / "config").mkdir()
    monkeypatch.chdir(working)
    monkeypatch.setattr(conversion_config, "__file__", str(package / "lv_trans/conversion_config.py"))
    for name in ["LV_TRANS_TARGET", "LV_TRANS_OUTPUT", "LV_TRANS_MODE"]:
        monkeypatch.delenv(name, raising=False)
    return working, package


@pytest.mark.parametrize("payload", ["{broken", "[]", "null", '{"extra":"hidden"}',
                                     '{"max_retries":0}', '{"target":"invalid"}'])
def test_conversion_selected_file_error_never_falls_back(isolated_conversion_sources, payload):
    working, package = isolated_conversion_sources
    (working / "config").mkdir()
    selected = working / "config/conversion.json"
    selected.write_text(payload, encoding="utf-8")
    (package / "config/conversion.json").write_text('{"target":"c"}', encoding="utf-8")
    with pytest.raises(ValueError):
        ConversionConfig.load()


@pytest.mark.parametrize("failure", ["missing", "directory", "unreadable", "encoding"])
def test_conversion_explicit_source_failures_are_config_errors(
    tmp_path, monkeypatch, isolated_conversion_sources, failure
):
    path = tmp_path / "explicit.json"
    if failure == "directory":
        path.mkdir()
    elif failure == "encoding":
        path.write_bytes(b"\xff")
    elif failure == "unreadable":
        path.write_text("{}", encoding="utf-8")
        original = Path.read_text
        def denied(self, *args, **kwargs):
            if self == path:
                raise PermissionError("hidden-file-content")
            return original(self, *args, **kwargs)
        monkeypatch.setattr(Path, "read_text", denied)
    with pytest.raises(ValueError) as raised:
        ConversionConfig.load(path)
    assert raised.value.code in ("source_unreadable", "source_json")
    assert "hidden-file-content" not in str(raised.value)


@pytest.mark.parametrize("name,value", [
    ("LV_TRANS_TARGET", "invalid"), ("LV_TRANS_MODE", "invalid"),
    ("LV_TRANS_OUTPUT", "  "), ("LV_TRANS_TARGET", "  "), ("LV_TRANS_MODE", "  "),
])
def test_conversion_invalid_environment_is_not_ignored(monkeypatch, isolated_conversion_sources, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        ConversionConfig.load()


def test_conversion_environment_defaults_and_normalization(monkeypatch, isolated_conversion_sources):
    for name in ["LV_TRANS_TARGET", "LV_TRANS_OUTPUT", "LV_TRANS_MODE"]:
        monkeypatch.setenv(name, "")
    assert ConversionConfig.load().to_dict() == ConversionConfig().to_dict()
    monkeypatch.setenv("LV_TRANS_TARGET", " C ")
    monkeypatch.setenv("LV_TRANS_MODE", " RELEASE ")
    monkeypatch.setenv("LV_TRANS_OUTPUT", " relative ")
    config = ConversionConfig.load()
    assert config.target is cli.TargetLanguage.C
    assert config.mode is conversion_config.ConversionMode.RELEASE
    assert config.output_dir == Path(" relative ")


@pytest.mark.parametrize("payload", ['{"unknown":"hidden"}', '{"target":"unknown"}',
                                     '{"max_retries":0}', '{"mode":null}', "{bad", "[]"])
def test_cli_all_config_errors_exit_two_before_work(tmp_path, monkeypatch, capsys, payload):
    path = tmp_path / "bad.json"
    path.write_text(payload, encoding="utf-8")
    def forbidden(*args, **kwargs):
        pytest.fail("Invalid config entered scanning or conversion")
    monkeypatch.setattr(cli, "BatchConverter", forbidden)
    monkeypatch.setattr(pipeline, "SingleVIPipeline", forbidden)
    monkeypatch.setattr(Path, "is_dir", forbidden)
    monkeypatch.setattr(sys, "argv", ["lv_trans", "unscanned.vi", "--config", str(path)])
    with pytest.raises(SystemExit) as raised:
        cli.main()
    assert raised.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "error:" in output.err
    assert "hidden" not in output.err


@pytest.mark.parametrize("option,value", [("--max-retries", "0"), ("--top-callees", "-1"),
    ("--max-retries", "1_0"), ("--top-callees", "１２"), ("--output", " "), ("--config", "")])
def test_cli_invalid_overrides_exit_before_work(monkeypatch, capsys, option, value):
    def forbidden(*args, **kwargs):
        pytest.fail("Invalid override entered scanning or conversion")
    monkeypatch.setattr(cli, "BatchConverter", forbidden)
    monkeypatch.setattr(pipeline, "SingleVIPipeline", forbidden)
    monkeypatch.setattr(Path, "is_dir", forbidden)
    monkeypatch.setattr(sys, "argv", ["lv_trans", "unscanned.vi", option, value])
    with pytest.raises(SystemExit) as raised:
        cli.main()
    assert raised.value.code == 2
    assert "error:" in capsys.readouterr().err


@pytest.mark.parametrize("field,value", [("max_retries", 0), ("top_callees", -1),
    ("target", "python"), ("mode", "dev"), ("output_dir", "output"), ("use_ai", "false")])
def test_conversion_merge_validates_existing_mutated_state_atomically(field, value):
    config = ConversionConfig()
    setattr(config, field, value)  # Public dataclass remains mutable; merge rechecks all fields.
    before = vars(config).copy()
    with pytest.raises(ValueError):
        config.merge_cli(force=True)
    assert vars(config) == before


def test_conversion_all_fields_typed_roundtrip_and_no_override():
    config = ConversionConfig(target=cli.TargetLanguage.C, output_dir=Path("relative"),
        recursive=False, force=True, resume=True, max_retries=1, use_ai=False,
        run_golden=True, mode=conversion_config.ConversionMode.RELEASE, deps_first=True, top_callees=0)
    original = config.to_dict()
    assert len(original) == 11
    assert ConversionConfig.from_dict(original).to_dict() == original
    assert config.merge_cli() is config
    assert config.to_dict() == original
    error = ConversionBooleanError("use_ai must be a boolean")
    assert isinstance(error, conversion_config.ConversionConfigError)
    assert isinstance(error, ValueError)
    assert error.code == "invalid_field"


def test_conversion_cli_normalizes_enum_and_ascii_budget_before_routing(tmp_path, monkeypatch):
    calls = []
    class FakeBatch:
        def __init__(self, **kwargs):
            calls.append(kwargs["config"])
        def convert_folder(self, *args, **kwargs):
            return SimpleNamespace(total=0, success=0, degraded=0, partial_success=0,
                reused=0, failed=0, skipped=0, items=[])
    monkeypatch.setattr(cli, "BatchConverter", FakeBatch)
    monkeypatch.setattr(ConversionConfig, "load", lambda path: ConversionConfig())
    monkeypatch.setattr(sys, "argv", ["lv_trans", str(tmp_path), "--folder", "--no-ai",
        "--target", " C ", "--mode", " CI ", "--max-retries", " +001 ", "--top-callees", "-0"])
    cli.main()
    config = calls[0]
    assert config.target is cli.TargetLanguage.C
    assert config.mode is conversion_config.ConversionMode.CI
    assert (config.max_retries, config.top_callees, config.use_ai) == (1, 0, False)


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('pseudo,errors,status', [
    ('', [], 'failed'), ('', ['failure'], 'failed'), ('text', [], 'success'),
    ('text', ['warning'], 'degraded'), (' ', [], 'success'),
])
def test_extract_explicit_adapter_actual_cli_preserves_output_and_exit(tmp_path, monkeypatch, capsys, target, pseudo, errors, status):
    from lv_trans.bridge.agent import ConversionResult
    from lv_trans.composition import conversion

    extracted = ConversionResult('one.vi', target, pseudo, errors=list(errors))
    before = extracted.to_dict()
    record = tmp_path / 'extract.json'
    applications, calls = [], []
    original = conversion.compose_conversion
    def compose(**kwargs):
        app = original(**kwargs)
        applications.append(app)
        return app
    class FakeAgent:
        def extract_and_save(self, task):
            calls.append(task)
            return record, extracted
    monkeypatch.setattr(cli, 'LvTransAgent', FakeAgent)
    monkeypatch.setattr(conversion, 'compose_conversion', compose)
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    monkeypatch.setattr(ConversionConfig, 'load', lambda path: ConversionConfig(target=cli.TargetLanguage(target), use_ai=False))
    monkeypatch.setattr(sys, 'argv', ['lv_trans', str(tmp_path / 'one.vi'), '--no-ai'])
    if pseudo:
        assert cli.main() is None
    else:
        with pytest.raises(SystemExit) as raised:
            cli.main()
        assert raised.value.code == 1
    assert len(calls) == len(applications) == 1 and calls[0].target.value == target
    app = applications[0]
    assert [item.target.value for item in app.last_outcome.targets] == [target]
    assert app.last_outcome.targets[0].status == status
    assert [stage.stage for stage in app.last_outcome.stages] == ['extract']
    assert app.last_outcome.stages[0].status == status
    assert all(check.state == 'not_run' for check in app.last_outcome.targets[0].checks)
    assert [(ref.path, ref.role, ref.target.value, ref.stage) for ref in app.last_outcome.candidates] == [
        (str(record), 'diagnostic', target, 'extract')]
    assert not app.last_outcome.diagnostics and extracted.to_dict() == before
    lines = ['[OK] Extract record: ' + str(record)]
    if pseudo:
        lines.append('[OK] Pseudo-code length: ' + str(len(pseudo)) + ' chars')
    if errors:
        lines += ['[WARN] Errors:'] + ['  - ' + error for error in errors]
    output = capsys.readouterr()
    assert output.out == '\n'.join(lines) + '\n' and output.err == ''


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('record', [None, '', 'relative.extract.json'])
def test_extract_explicit_adapter_direct_preserves_record_and_ignores_descendants(tmp_path, target, record):
    from dataclasses import replace
    from lv_trans.ai.service import AiRuntime
    from lv_trans.bridge.agent import ConversionResult
    from lv_trans.composition import conversion
    from lv_trans.contracts.conversion import SourceSelection, StageResult

    app = conversion.compose_conversion(ai_runtime=AiRuntime(False, False, False, None))
    value = (record, ConversionResult('one.vi', target, ' ', errors=['warning']))
    options = ConversionConfig(target=cli.TargetLanguage(target), use_ai=False).to_options()
    source = SourceSelection('single', ('one.vi',))
    assert app.execute_legacy(source, (options.target,), options, lambda targets: value,
                              operation='extract', projector=cli._project_extract_result) is value
    request = app.last_request
    generic = conversion.project_outcome(request, value, ())
    child = replace(generic, targets=tuple(replace(item, status='failed') for item in generic.targets))
    stage = StageResult('extract', 'degraded', 1, (), ())
    observed = cli._project_extract_result(request, value, (stage,), (child,))
    assert observed == conversion.project_outcome(request, value, (stage,), (child,))
    assert observed.targets[0].status == 'degraded' and observed.stages == (stage,)
    assert all(check.state == 'not_run' for check in observed.targets[0].checks)
    assert [ref.path for ref in observed.candidates] == ([record] if record else [])
    assert all(ref.role == 'diagnostic' for ref in observed.candidates)
    assert not observed.diagnostics


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('damage', ['empty_tuple', 'list', 'wrong_nominal', 'cross_target', 'null_target', 'unknown_target'])
def test_extract_explicit_adapter_direct_observation_failure_once(tmp_path, monkeypatch, target, damage):
    from lv_trans.ai.service import AiRuntime
    from lv_trans.bridge.agent import ConversionResult
    from lv_trans.composition import conversion
    from lv_trans.contracts.conversion import SourceSelection

    extracted = ConversionResult('one.vi', target, 'text')
    value = (tmp_path / 'extract.json', extracted)
    if damage == 'empty_tuple':
        value = ()
    elif damage == 'list':
        value = list(value)
    elif damage == 'wrong_nominal':
        value = (value[0], SimpleNamespace(pseudo_code='text', errors=[]))
    else:
        extracted.target = {'cross_target': 'c' if target == 'python' else 'python',
                            'null_target': None, 'unknown_target': 'unknown'}[damage]
    app = conversion.compose_conversion(ai_runtime=AiRuntime(False, False, False, None))
    options = ConversionConfig(target=cli.TargetLanguage(target), use_ai=False).to_options()
    calls = []
    monkeypatch.setattr(conversion, 'project_outcome', lambda *a, **k: pytest.fail('generic projector used'))
    assert app.execute_legacy(SourceSelection('single', ('one.vi',)), (options.target,), options,
        lambda targets: calls.append(True) or value, operation='extract', projector=cli._project_extract_result) is value
    assert calls == [True] and app.last_outcome.targets[0].status == 'not_implemented'
    assert [d.code for d in app.last_outcome.diagnostics] == ['unsupported_internal_projection']
    assert not app.last_outcome.candidates


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('damage,exception', [('tuple', IndexError), ('pseudo', AttributeError), ('errors', AttributeError)])
def test_extract_explicit_adapter_cli_classification_error_precedes_projection(tmp_path, monkeypatch, target, damage, exception):
    from lv_trans.composition import conversion

    values = {'tuple': (), 'pseudo': (None, SimpleNamespace(errors=[])),
              'errors': (None, SimpleNamespace(pseudo_code='text'))}
    apps, finished, projections = [], [], []
    original = conversion.compose_conversion
    def compose(**kwargs):
        app = original(**kwargs)
        original_finish = app.context.ledger.finish
        def finish(reservation):
            original_finish(reservation)
            finished.append(True)
        monkeypatch.setattr(app.context.ledger, 'finish', finish)
        apps.append(app)
        return app
    class FakeAgent:
        def extract_and_save(self, task):
            return values[damage]
    monkeypatch.setattr(cli, 'LvTransAgent', FakeAgent)
    monkeypatch.setattr(conversion, 'compose_conversion', compose)
    monkeypatch.setattr(cli, '_project_extract_result', lambda *a, **k: projections.append(True))
    monkeypatch.setattr(ConversionConfig, 'load', lambda path: ConversionConfig(target=cli.TargetLanguage(target), use_ai=False))
    monkeypatch.setattr(sys, 'argv', ['lv_trans', str(tmp_path / 'one.vi'), '--no-ai'])
    with pytest.raises(exception):
        cli.main()
    assert projections == [] and finished == [True]
    assert len(apps) == 1 and apps[0].stage_results == [] and apps[0].last_outcome is None


@pytest.mark.parametrize('target', ['python', 'c'])
def test_extract_explicit_adapter_classifiable_nonnominal_keeps_public_cli(tmp_path, monkeypatch, capsys, target):
    from lv_trans.composition import conversion

    calls, apps = [], []
    original = conversion.compose_conversion
    def compose(**kwargs):
        app = original(**kwargs)
        apps.append(app)
        return app
    class FakeAgent:
        def extract_and_save(self, task):
            calls.append(True)
            return 'relative.json', SimpleNamespace(pseudo_code='text', errors=['warning'])
    monkeypatch.setattr(cli, 'LvTransAgent', FakeAgent)
    monkeypatch.setattr(conversion, 'compose_conversion', compose)
    monkeypatch.setattr(ConversionConfig, 'load', lambda path: ConversionConfig(target=cli.TargetLanguage(target), use_ai=False))
    monkeypatch.setattr(sys, 'argv', ['lv_trans', str(tmp_path / 'one.vi'), '--no-ai'])
    assert cli.main() is None and calls == [True]
    assert apps[0].last_outcome.targets[0].status == 'not_implemented'
    assert apps[0].last_outcome.stages[0].status == 'degraded'
    assert [d.code for d in apps[0].last_outcome.diagnostics] == ['unsupported_internal_projection']
    assert capsys.readouterr().out == (
        '[OK] Extract record: relative.json\n[OK] Pseudo-code length: 4 chars\n[WARN] Errors:\n  - warning\n')


@pytest.mark.parametrize('target', ['python', 'c'])
@pytest.mark.parametrize('damage', ['operation', 'option_target', 'extra_target'])
def test_extract_explicit_adapter_request_contract(tmp_path, target, damage):
    from dataclasses import replace
    from lv_trans.ai.service import AiRuntime
    from lv_trans.bridge.agent import ConversionResult
    from lv_trans.composition import conversion
    from lv_trans.contracts.conversion import SourceSelection
    from lv_trans.contracts.errors import InternalContractError
    from lv_trans.contracts.targets import TargetLanguage

    app = conversion.compose_conversion(ai_runtime=AiRuntime(False, False, False, None))
    options = ConversionConfig(target=cli.TargetLanguage(target), use_ai=False).to_options()
    value = (None, ConversionResult('one.vi', target, 'text'))
    app.execute_legacy(SourceSelection('single', ('one.vi',)), (options.target,), options,
        lambda targets: value, operation='extract', projector=cli._project_extract_result)
    request = app.last_request
    other = TargetLanguage.C if target == 'python' else TargetLanguage.PYTHON
    if damage == 'operation':
        request = replace(request, operation='generate')
    elif damage == 'option_target':
        request = replace(request, options=replace(options, target=other))
    else:
        request = replace(request, targets=(options.target, other))
    with pytest.raises(InternalContractError, match='Extract result target mismatch'):
        cli._project_extract_result(request, value, ())


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("cache_kind", ["current", "fallback", "missing"])
def test_folder_use_case_plan_callbacks_and_original_result(tmp_path, monkeypatch, target, cache_kind):
    from lv_trans.application.folder_conversion import FolderBatchUseCase
    from lv_trans.graph import deps_first
    from lv_trans.output_layout import pseudo_dir, report_path

    business, output, fallback = tmp_path / "business", tmp_path / "out", tmp_path / "fallback"
    cache = pseudo_dir(output)
    if cache_kind == "current":
        cache.mkdir(parents=True)
        (cache / "one.extract.json").write_text("{}", encoding="utf-8")
    if cache_kind == "fallback":
        fallback.mkdir()
    paths = [tmp_path / "z" / "Z.vi", tmp_path / "a" / "A.vi", tmp_path / "a" / "B.vi"]
    ranks = [deps_first.CalleeRank("missing.vi", 3, "missing", None)]
    events, calls, fallbacks = [], [], []
    result = SimpleNamespace(failed=0)
    options = ConversionConfig(target=cli.TargetLanguage(target), use_ai=False,
                               deps_first=True, recursive=False, top_callees=7).to_options()
    def plan(path, **kwargs):
        events.append("plan")
        assert path == business
        assert kwargs == {"pseudo_cache_dir": fallback if cache_kind == "fallback" else cache,
                          "search_roots": [business / "tools"], "top_n": 7}
        return paths, ranks
    def on_plan(path, observed_ranks):
        events.append("on_plan")
        assert path == report_path(output, "deps_first_plan.json")
        assert observed_ranks is ranks
        expected = {"business_root": str(business),
                    "ranks": [{"path": "missing.vi", "count": 3, "stem": "missing", "resolved": "None"}],
                    "convert_first": [str(p) for p in paths]}
        assert path.read_text(encoding="utf-8") == json.dumps(expected, ensure_ascii=False, indent=2)
    class Batch:
        def convert_folder(self, path, requested_target, requested_output, **kwargs):
            events.append(("convert", path))
            calls.append((path, requested_target, requested_output, kwargs))
            return result
    def alternative():
        fallbacks.append(True)
        return fallback
    monkeypatch.setattr(deps_first, "default_search_roots", lambda path: [path / "tools"])
    monkeypatch.setattr(deps_first, "plan_deps_first", plan)
    observed = FolderBatchUseCase(Batch()).run(
        business, options.target, output, options, fallback_cache_factory=alternative,
        on_plan=on_plan, on_tool=lambda path: events.append(("tool", path)),
    )
    assert observed.value is result and observed.failed is False
    assert fallbacks == ([] if cache_kind == "current" else [True])
    assert calls == [(tmp_path / "a", options.target, output, {"recursive": False}),
                     (tmp_path / "z", options.target, output, {"recursive": False}),
                     (business, options.target, output, {"recursive": False})]
    assert events == ["plan", "on_plan", ("tool", tmp_path / "a"), ("convert", tmp_path / "a"),
                      ("tool", tmp_path / "z"), ("convert", tmp_path / "z"), ("convert", business)]


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("first_failed", [0, 1])
def test_folder_use_case_keeps_short_circuit_failure_reads(tmp_path, monkeypatch, target, first_failed):
    from lv_trans.application.folder_conversion import FolderBatchUseCase
    from lv_trans.graph import deps_first

    roots = [tmp_path / name for name in ("a", "b", "business")]
    calls, reads = [], []
    class Result:
        def __init__(self, index):
            self.index = index
        @property
        def failed(self):
            reads.append(self.index)
            if self.index and first_failed:
                pytest.fail("Failure accumulation must retain its short circuit")
            return first_failed if self.index == 0 else 0
    results = [Result(i) for i in range(3)]
    class Batch:
        def convert_folder(self, path, requested_target, output, **kwargs):
            calls.append(path)
            return results[len(calls) - 1]
    monkeypatch.setattr(deps_first, "default_search_roots", lambda path: [])
    monkeypatch.setattr(deps_first, "plan_deps_first",
                        lambda *a, **k: ([roots[1] / "B.vi", roots[0] / "A.vi"], []))
    options = ConversionConfig(target=cli.TargetLanguage(target), use_ai=False, deps_first=True).to_options()
    observed = FolderBatchUseCase(Batch()).run(
        roots[2], options.target, tmp_path / "out", options,
        fallback_cache_factory=lambda: tmp_path / "absent",
        on_plan=lambda *args: None, on_tool=lambda path: None,
    )
    assert calls == roots and observed.value is results[2]
    assert observed.failed is bool(first_failed)
    assert reads == ([0] if first_failed else [0, 1, 2])


@pytest.mark.parametrize("failure_at", ["fallback", "plan", "on_plan", "on_tool", "tool", "business"])
def test_folder_use_case_exception_identity_no_retry_or_later_work(tmp_path, monkeypatch, failure_at):
    from lv_trans.application.folder_conversion import FolderBatchUseCase
    from lv_trans.graph import deps_first
    from lv_trans.output_layout import report_path

    error = OSError("owned failure")
    events = []
    business, tool, output = tmp_path / "business", tmp_path / "tool", tmp_path / "out"
    def event(name):
        events.append(name)
        if name == failure_at:
            raise error
    def fallback():
        event("fallback")
        return tmp_path / "absent"
    def plan(*args, **kwargs):
        event("plan")
        return [tool / "one.vi"], []
    class Batch:
        def convert_folder(self, path, *args, **kwargs):
            event("tool" if path == tool else "business")
            return SimpleNamespace(failed=0)
    monkeypatch.setattr(deps_first, "default_search_roots", lambda path: [])
    monkeypatch.setattr(deps_first, "plan_deps_first", plan)
    options = ConversionConfig(use_ai=False, deps_first=True).to_options()
    with pytest.raises(OSError) as raised:
        FolderBatchUseCase(Batch()).run(
            business, options.target, output, options, fallback_cache_factory=fallback,
            on_plan=lambda *args: event("on_plan"), on_tool=lambda path: event("on_tool"),
        )
    assert raised.value is error
    ordered = ["fallback", "plan", "on_plan", "on_tool", "tool", "business"]
    assert events == ordered[:ordered.index(failure_at) + 1]
    assert report_path(output, "deps_first_plan.json").exists() is (failure_at not in ("fallback", "plan"))


@pytest.mark.parametrize("target", ["python", "c"])
def test_cli_folder_uses_application_once_and_preserves_plan_prints(tmp_path, monkeypatch, capsys, target):
    from lv_trans.application import folder_conversion
    from lv_trans.graph import deps_first
    from lv_trans.output_layout import report_path

    output, tools = tmp_path / "out", tmp_path / "tools"
    ranks = [deps_first.CalleeRank("missing.vi", i, "missing", None) for i in range(10)]
    values, created, ran = [], [], []
    original = folder_conversion.FolderBatchUseCase.run
    class Batch:
        def __init__(self, **kwargs):
            created.append(self)
        def convert_folder(self, path, requested_target, requested_output, **kwargs):
            values.append((path, requested_target, requested_output, kwargs))
            return SimpleNamespace(total=0, success=0, degraded=0, partial_success=0,
                                   reused=0, failed=0, skipped=0, items=[])
    def run(self, *args, **kwargs):
        ran.append(self._converter)
        return original(self, *args, **kwargs)
    # Bind the legacy fallback locator to this owned fixture, never a user cache.
    monkeypatch.setattr(cli, "__file__", str(tmp_path / "app" / "lv_trans" / "__main__.py"))
    monkeypatch.setattr(cli, "BatchConverter", Batch)
    monkeypatch.setattr(folder_conversion.FolderBatchUseCase, "run", run)
    monkeypatch.setattr(deps_first, "default_search_roots", lambda path: [])
    monkeypatch.setattr(deps_first, "plan_deps_first", lambda *a, **k: ([tools / "one.vi"], ranks))
    monkeypatch.setattr(ConversionConfig, "load", lambda path: ConversionConfig(
        target=cli.TargetLanguage(target), output_dir=output, use_ai=False, deps_first=True))
    monkeypatch.setattr(sys, "argv", ["lv_trans", str(tmp_path), "--folder", "--resume"])
    assert cli.main() is None
    assert len(created) == 1 and ran == created
    assert [x[0] for x in values] == [tools, tmp_path]
    assert [x[3] for x in values] == [{"recursive": False}, {"recursive": True}]
    lines = [f"[deps-first] Plan: {report_path(output, 'deps_first_plan.json')}"]
    lines += [f"  {i:3d}x missing \u2192 NOT FOUND" for i in range(8)]
    lines += [f"[deps-first] Tool batch: {tools}"]
    lines += [f"[OK] {label}: {report_path(output, name)}" for label, name in [
        ("Batch report", "batch_report.json"), ("Conversion records", "conversion_records.json"),
        ("Run config", "conversion_config.json"), ("Metrics", "metrics.json"), ("State", "batch_state.json")]]
    lines += [f"[OK] target={target} mode=dev total=0 success=0 degraded=0 partial=0 reused=0 failed=0 skipped=0"]
    output_text = capsys.readouterr()
    assert output_text.out == "\n".join(lines) + "\n" and output_text.err == ""


@pytest.mark.parametrize("target", ["python", "c"])
def test_folder_use_case_without_deps_never_observes_plan_ports(tmp_path, target):
    from lv_trans.application.folder_conversion import FolderBatchUseCase

    def forbidden(*args):
        pytest.fail("No dependency plan ports may run without deps_first")
    result = SimpleNamespace(failed=2)
    calls = []
    class Batch:
        def convert_folder(self, *args, **kwargs):
            calls.append((args, kwargs))
            return result
    options = ConversionConfig(target=cli.TargetLanguage(target), recursive=True, use_ai=False).to_options()
    observed = FolderBatchUseCase(Batch()).run(
        tmp_path, options.target, tmp_path / "out", options,
        fallback_cache_factory=forbidden, on_plan=forbidden, on_tool=forbidden,
    )
    assert observed.value is result and observed.failed is True
    assert calls == [((tmp_path, options.target, tmp_path / "out"), {"recursive": True})]
