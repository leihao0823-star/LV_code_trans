"""Long-lived offline boundary for project documentation governance."""

import ast
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("project_docs_checker", ROOT / "scripts/check_project_docs.py")
docs = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(docs)


def test_packaged_script_inventory_keeps_cli_contract():
    inventory = docs.build_inventory(ROOT)
    row = next(item for item in inventory["scripts"]
               if item["path"] == "scripts/run_reentrancy_audit.py")
    assert row["implementation_path"] == "lv_trans/audit/entrypoint.py"
    assert row["implementation_sha256"] == docs.digest(
        (ROOT / row["implementation_path"]).read_bytes())
    assert row["cli_flags"] == [
        "--extra-skip-dir", "--max-vis", "--no-probe-external", "--output", "--probe-external", "-o",
    ]


def test_unicode_duplicate_heading_and_code_fence():
    text = "# 中文 `配置`\n## 中文 配置\n## 中文 配置-1\n~~~py\n# hidden\n~~~\n"
    assert [x[0] for x in docs.headings(text)] == ["中文-配置", "中文-配置-1", "中文-配置-1-1"]
    assert "visible" in docs.anchors('<a class="x" id="visible"></a>')
    assert "hidden" not in docs.anchors("```html\n<a id='hidden'></a>\n```\n")
    assert "setext-中文" in docs.anchors("Setext 中文\n===========\n")


def test_markdown_references_html_spaces_parentheses_and_code():
    text = ('[space](<a b.md#中文>)\n[paren](a(b).md)\n[x][R]\n[R]: target.md\n'
            '[R][]\n[R]\n<img alt="x" src="image.png">\n`[no](secret.md)`\n'
            '\\[plain](not-a-link.md)\nbody[choices][0][message][content]\n')
    values = [url for _, url in docs.links(text)]
    assert "a b.md#中文" in values and "a(b).md" in values and "image.png" in values
    assert values.count("target.md") == 3
    assert "secret.md" not in values and "not-a-link.md" not in values
    assert not any("missing-reference" in x for x in values)
    assert [url for _, url in docs.links("[a](a.md 'title')\n[b](b.md (title))")] == ["a.md", "b.md"]


@pytest.mark.parametrize("url,expected", [
    ("target.md#中文-配置", None), ("target.md#中文-配置-1", None),
    ("target.md#%E4%B8%AD%E6%96%87-%E9%85%8D%E7%BD%AE", None),
    ("target.md#absent", "missing-anchor"), ("absent.md", "missing-file"),
    ("../outside.md", "outside-application"), ("/absolute.md", "absolute-local-path"),
    ("output/raw.json", "nonportable-target"), ("https://example.invalid/x", None),
    ("config/ai_config.json", "nonportable-target"),
    ("CONFIG/ai_config.json#L1", "nonportable-target"),
    ("source.py#L0", "invalid-source-line"), ("source.py#L1-L50", "invalid-source-line"),
    ("source.py#L4-L1", "invalid-source-line"), ("source.py#L1-L3", None),
    ("source.py#symbol.Service.run", None),
    ("source.py#symbol.Service.missing", "missing-source-symbol"),
])
def test_reference_checks_actual_targets(tmp_path, url, expected):
    (tmp_path / "target.md").write_text("# 中文 配置\n## 中文 配置\n", encoding="utf-8")
    (tmp_path / "source.py").write_text("class Service:\n    def run(self):\n        pass\n", encoding="utf-8")
    assert docs.reference_error(tmp_path, "entry.md", url) == expected


def test_frozen_history_base_is_unique_and_every_override_is_bound(tmp_path):
    (tmp_path / "docs/archive").mkdir(parents=True)
    frozen = tmp_path / "docs/archive/old.md"
    frozen.write_text("[raw](../output/missing.json)\n", encoding="utf-8")
    replacement = tmp_path / "docs/summary.md"
    replacement.write_text("# Missing raw retained as unknown\n", encoding="utf-8")
    registry = {"documents": {
        "docs/archive/old.md": {"status": "retired", "version": "original",
                                "acceptance": "raw unavailable", "original_path": "docs/old.md",
                                "frozen_sha256": docs.digest(frozen.read_bytes())},
        "docs/summary.md": {"status": "implemented", "version": "1", "acceptance": "summary only"},
    }}
    key = "docs/archive/old.md|../output/missing.json"
    item = {"original_error": "nonportable-target", "disposition": "portable-evidence",
            "reason": "Raw not carried or revalidated; summary only", "replacement": "../summary.md"}
    report = docs.check_links(tmp_path, registry, {"references": {key: item}})
    assert not report["errors"] and report["explicit_resolutions"] == 1
    item["original_error"] = "missing-file"
    assert docs.check_links(tmp_path, registry, {"references": {key: item}})["errors"]
    item["original_error"] = "nonportable-target"
    frozen.write_text("changed", encoding="utf-8")
    assert any(e["kind"] == "historical-bytes-changed" for e in
               docs.check_links(tmp_path, registry, {"references": {key: item}})["errors"])


def test_duplicate_and_nonfinite_json_are_rejected(tmp_path):
    path = tmp_path / "fixture.json"
    for text in ('{"same": 1, "same": 2}', '{"number": NaN}'):
        path.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError):
            docs.read_json(path)


def test_evidence_rejects_tamper_duplicate_and_traversal(tmp_path):
    path = tmp_path / "fixture.json"
    path.write_bytes(b"public fixture")
    item = {"path": "fixture.json", "size": 14, "sha256": docs.digest(path.read_bytes())}
    assert not docs.check_evidence(tmp_path, {"files": [item]})["errors"]
    assert docs.check_evidence(tmp_path, {"files": [item, item]})["errors"]
    path.write_bytes(b"changed")
    assert docs.check_evidence(tmp_path, {"files": [item]})["errors"]
    item["path"] = "../outside.json"
    assert docs.check_evidence(tmp_path, {"files": [item]})["errors"]


def test_source_inventory_matches_independent_known_contracts():
    inventory = docs.build_inventory(ROOT)
    assert len(inventory["tools"]) == 7
    assert inventory["tool_source"] == "lv_trans/agent/tool_definitions.py"
    assert inventory["tool_source_sha256"] == docs.digest((ROOT / inventory["tool_source"]).read_bytes())
    by_name = {item["name"]: item["flags"] for item in inventory["capabilities"]}
    assert by_name["read_vi_section"] == {"uses_com": False, "writes_code": False}
    assert by_name["convert_vi"] == {"uses_com": True, "writes_code": True}
    assert inventory["entrypoints"]["lv-agent-desktop"] == "lv_trans.workbench.launcher:main"
    conversion = next(x for x in inventory["configurations"] if x["path"].endswith("conversion_config.py"))
    fields = next(x["fields"] for x in conversion["classes"] if x["name"] == "ConversionConfig")
    assert fields == ["target", "output_dir", "recursive", "force", "resume", "max_retries",
                      "use_ai", "run_golden", "mode", "deps_first", "top_callees"]
    assert not any("_tmp_" in x["path"] for x in inventory["scripts"])
    ai = next(x for x in inventory["configurations"] if x["path"] == "lv_trans/ai/client.py")
    assert ai["environment_names"] == []
    service = next(x for x in inventory["configurations"] if x["path"] == "lv_trans/configuration.py")
    assert {"ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL",
            "LV_TRANS_TARGET", "LV_TRANS_OUTPUT", "LV_TRANS_MODE",
            "LV_TRANS_AI_API_KEY", "LV_TRANS_AI_BASE_URL", "LV_TRANS_AI_MODEL",
            "LV_TRANS_AI_PROTOCOL"} == set(service["environment_names"])
    assert "ANTHROPIC_DEFAULT_SONNET_MODEL" in service["nested_environment_keys"]


@pytest.mark.parametrize("change", ["duplicate", "missing", "dynamic"])
def test_inventory_rejects_incomplete_or_dynamic_tools(tmp_path, monkeypatch, change):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "lv_trans/agent").mkdir(parents=True)
    source = (ROOT / "lv_trans/agent/tool_definitions.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    declarations = next(value for name, value in docs.assignments(tree) if name == "TOOL_DEFINITIONS")
    first, second = declarations.elts[:2]
    lines = source.splitlines(keepends=True)
    start = sum(len(line) for line in lines[:first.lineno - 1]) + first.col_offset
    stop = sum(len(line) for line in lines[:second.lineno - 1]) + second.col_offset
    if change == "duplicate":
        source = source[:start] + ast.get_source_segment(source, second) + ",\n" + source[stop:]
    elif change == "missing":
        source = source[:start] + source[stop:]
    else:
        source += "\nTOOL_DEFINITIONS = dynamic_definitions()\n"
    (tmp_path / "lv_trans/agent/tool_definitions.py").write_text(source, encoding="utf-8")
    (tmp_path / "lv_trans/desktop_tools.py").write_bytes((ROOT / "lv_trans/desktop_tools.py").read_bytes())
    (tmp_path / "lv_trans/agent/tool_results.py").write_bytes((ROOT / "lv_trans/agent/tool_results.py").read_bytes())
    (tmp_path / "pyproject.toml").write_bytes((ROOT / "pyproject.toml").read_bytes())
    monkeypatch.setattr(docs, "CONFIG_SOURCES", ())
    with pytest.raises(ValueError):
        docs.build_inventory(tmp_path)


@pytest.mark.parametrize("change", [
    "missing_field", "unknown_field", "duplicate_field", "unpacked_field",
    "dynamic_parameters", "duplicate_parameter", "non_boolean", "path_kind",
    "recent_operation", "artifact_role", "handler", "dunder_handler", "version",
    "boolean_order", "duplicate_order", "dynamic_tuple", "constructor", "positional",
    "null_property", "unknown_type", "unknown_property_field", "invalid_description",
    "boolean_integer_default", "invalid_enum", "default_outside_enum", "invalid_array_items",
])
def test_tool_definition_static_parser_rejects_invalid_metadata(change):
    source = (ROOT / "lv_trans/agent/tool_definitions.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    declaration = next(value for name, value in docs.assignments(tree) if name == "TOOL_DEFINITIONS")
    first = declaration.elts[0]
    fields = {item.arg: item for item in first.keywords}
    handlers = {next(item.value.value for item in node.keywords if item.arg == "handler_key")
                for node in declaration.elts}
    if change == "missing_field":
        first.keywords.remove(fields["writes_code"])
    elif change == "unknown_field":
        first.keywords.append(ast.keyword(arg="unknown", value=ast.Constant(True)))
    elif change == "duplicate_field":
        first.keywords.append(fields["uses_com"])
    elif change == "unpacked_field":
        first.keywords.append(ast.keyword(arg=None, value=ast.Dict(keys=[], values=[])))
    elif change == "dynamic_parameters":
        fields["parameters"].value = ast.parse("dict()", mode="eval").body
    elif change == "duplicate_parameter":
        parameters = fields["parameters"].value
        parameters.keys.append(parameters.keys[0])
        parameters.values.append(parameters.values[0])
    elif change in ("null_property", "unknown_type", "unknown_property_field", "invalid_description",
                    "boolean_integer_default", "invalid_enum", "default_outside_enum", "invalid_array_items"):
        replacements = {
            "null_property": "None",
            "unknown_type": "{'type': 'unknown'}",
            "unknown_property_field": "{'type': 'string', 'unknown': True}",
            "invalid_description": "{'type': 'string', 'description': None}",
            "boolean_integer_default": "{'type': 'integer', 'default': True}",
            "invalid_enum": "{'type': 'string', 'enum': [1]}",
            "default_outside_enum": "{'type': 'string', 'enum': ['python'], 'default': 'c'}",
            "invalid_array_items": "{'type': 'array', 'items': {'type': 'integer'}}",
        }
        parameters = fields["parameters"].value
        properties = next(value for key, value in zip(parameters.keys, parameters.values)
                          if key.value == "properties")
        properties.values[0] = ast.parse(replacements[change], mode="eval").body
    elif change == "non_boolean":
        fields["uses_com"].value = ast.Constant(1)
    elif change in ("path_kind", "recent_operation", "artifact_role", "version"):
        fields[change].value = ast.Constant("unknown")
    elif change in ("handler", "dunder_handler"):
        fields["handler_key"].value = ast.Constant("_missing_handler" if change == "handler" else "__init__")
        handlers.add("__init__")
    elif change == "boolean_order":
        fields["skill_order"].value = ast.Constant(False)
    elif change == "duplicate_order":
        fields["skill_order"].value = next(item.value for item in declaration.elts[1].keywords
                                         if item.arg == "skill_order")
    elif change == "dynamic_tuple":
        binding = next(node for node in tree.body if getattr(node, "value", None) is declaration)
        binding.value = ast.parse("tuple(())", mode="eval").body
    elif change == "constructor":
        first.func.id = "OtherDefinition"
    elif change == "positional":
        first.args.append(ast.Constant("inspect_vi"))
    with pytest.raises(ValueError):
        docs.tool_definitions(tree, handlers)


def test_tool_definition_inventory_is_static_and_preserves_schema(tmp_path, monkeypatch):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "lv_trans/agent").mkdir(parents=True)
    source = (ROOT / "lv_trans/agent/tool_definitions.py").read_text(encoding="utf-8")
    source += "\nraise AssertionError('declarations must never execute')\n"
    path = tmp_path / "lv_trans/agent/tool_definitions.py"
    path.write_text(source, encoding="utf-8")
    (tmp_path / "lv_trans/desktop_tools.py").write_bytes((ROOT / "lv_trans/desktop_tools.py").read_bytes())
    (tmp_path / "lv_trans/agent/tool_results.py").write_bytes((ROOT / "lv_trans/agent/tool_results.py").read_bytes())
    (tmp_path / "pyproject.toml").write_bytes((ROOT / "pyproject.toml").read_bytes())
    monkeypatch.setattr(docs, "CONFIG_SOURCES", ())
    inventory = docs.build_inventory(tmp_path)
    saved = docs.read_json(ROOT / docs.INVENTORY)
    assert inventory["schema"] == saved["schema"] == 1
    assert set(inventory) == set(saved)
    assert inventory["tools"] == saved["tools"]
    assert inventory["capabilities"] == saved["capabilities"]
    assert inventory["tool_source_sha256"] == docs.digest(path.read_bytes())


@pytest.mark.parametrize("source", ["KEYS = {dynamic_key: 1}\n", "KEYS = {**other}\n",
                                   "import os\nvalue = os.environ.get(dynamic_key)\n"])
def test_dynamic_config_declarations_fail_closed(tmp_path, monkeypatch, source):
    (tmp_path / "config_source.py").write_text(source, encoding="utf-8")
    monkeypatch.setattr(docs, "CONFIG_SOURCES", ("config_source.py",))
    with pytest.raises(ValueError):
        docs.declarations(tmp_path)


def test_generated_output_cannot_escape_root(tmp_path):
    for path in ("../escape.json", "nested/../../escape.json", ".private/file.json"):
        with pytest.raises(ValueError):
            docs.output_path(tmp_path, path)


def test_history_resolution_cannot_be_external_or_hide_valid_link(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/a.md").write_text("[ok](b.md)\n", encoding="utf-8")
    (tmp_path / "docs/b.md").write_text("# public\n", encoding="utf-8")
    registry = {"documents": {name: {"status": "implemented", "version": "1", "acceptance": "local"}
                              for name in ("docs/a.md", "docs/b.md")}}
    record = {"original_error": None, "reason": "must not hide valid local link",
              "disposition": "historical-unavailable", "replacement": "https://example.invalid/"}
    result = docs.check_links(tmp_path, registry, {"references": {"docs/a.md|b.md": record}})
    assert any(x["kind"] == "invalid-historical-resolution" for x in result["errors"])


def test_lexical_reparse_parent_is_rejected_before_read(tmp_path, monkeypatch):
    (tmp_path / "docs/nested").mkdir(parents=True)
    (tmp_path / "docs/nested/a.md").write_text("public", encoding="utf-8")
    original = Path.lstat
    blocked = tmp_path / "docs/nested"

    class ReparseStat:
        st_file_attributes = 1024

        def __init__(self, actual):
            self.actual = actual

        def __getattr__(self, name):
            return getattr(self.actual, name)

    def guarded(path):
        value = original(path)
        return ReparseStat(value) if path == blocked else value

    monkeypatch.setattr(Path, "lstat", guarded)
    with pytest.raises(ValueError, match="reparse"):
        docs.inside(tmp_path, "docs/nested/a.md")
    with pytest.raises(ValueError, match="reparse"):
        docs.document_paths(tmp_path)


def test_history_view_links_rebase_for_actual_reader(tmp_path):
    raw = tmp_path / "docs/archive/raw.md"
    raw.parent.mkdir(parents=True)
    raw.write_text("# 原始\n[a](../source.py 'title')\n[b](../source.py (title))\n", encoding="utf-8")
    (tmp_path / "source.py").write_text("value = 1\n", encoding="utf-8")
    before = raw.read_bytes()
    registry = {"documents": {"docs/archive/raw.md": {"frozen_sha256": docs.digest(before),
                                                       "original_path": "docs/original.md"}}}
    manifest = {"views": [{"source": "docs/archive/raw.md", "view": "docs/readable/raw.md",
                           "source_sha256": docs.digest(before), "source_size": len(before),
                           "original_path": "docs/original.md"}]}
    rendered = docs.render_history_views(tmp_path, registry, {"references": {}}, manifest)
    view = tmp_path / "docs/readable/raw.md"
    view.parent.mkdir()
    view.write_bytes(rendered["docs/readable/raw.md"])
    urls = [url for _, url in docs.links(view.read_text(encoding="utf-8"))]
    assert urls.count("../../source.py") == 2
    assert all(docs.reference_error(tmp_path, "docs/readable/raw.md", url) is None for url in urls)
    assert raw.read_bytes() == before
    manifest["views"][0]["source_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="frozen original"):
        docs.render_history_views(tmp_path, registry, {"references": {}}, manifest)


def test_literal_toml_entrypoints_and_duplicate_rejection():
    assert docs.parse_entrypoints("[project.scripts]\na = 'pkg.module:main'\n") == {"a": "pkg.module:main"}
    for text in ("[project.scripts]\na='x:m'\na='x:n'", "[project.scripts]\na=dynamic",
                 "[project.scripts]\na='x:m'\n[project.scripts]\nb='x:n'",
                 "[project.scripts.a]\nvalue='x:m'"):
        with pytest.raises(ValueError):
            docs.parse_entrypoints(text)


def test_reference_images_are_checked_once():
    assert [url for _, url in docs.links("![a][R]\n![R][]\n![R]\n[R]: image.png\n")] == ["image.png"] * 3


@pytest.mark.parametrize("path", ["folder/../file.json", "./file.json", "folder//file.json", "file.json."])
def test_manifest_path_aliases_are_rejected(tmp_path, path):
    with pytest.raises(ValueError):
        docs.inside(tmp_path, path)


def test_check_and_historical_replay_are_read_only():
    paths = [ROOT / docs.INVENTORY, ROOT / docs.REGISTRY, ROOT / docs.REFERENCES, ROOT / docs.EVIDENCE]
    before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]
    for flag in ("--check", "--replay-evidence"):
        result = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "scripts/check_project_docs.py"), flag],
                                cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert result.returncode == 0, result.stdout.decode("utf-8", errors="replace") + result.stderr.decode()
        assert json.loads(result.stdout)["passed"] is True
    assert before == [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]


def test_exact_history_slices_reconstruct_original_bytes():
    history = docs.read_json(ROOT / docs.GOVERNANCE / "history-slices.json")
    parts = []
    end = 0
    for item in history["slices"]:
        assert item["start"] == end
        data = (ROOT / item["path"]).read_bytes()
        assert len(data) == item["end"] - item["start"] == item["size"]
        assert docs.digest(data) == item["sha256"]
        parts.append(data)
        end = item["end"]
    assert end == history["source_size"]
    assert docs.digest(b"".join(parts)) == history["source_sha256"]

@pytest.mark.parametrize("field", [
    "result_profile", "phase_policy_ref", "intent_policy_ref", "authorization_policy_ref",
])
def test_tool_result_contract_static_references_reject_unknown_values(field):
    source = (ROOT / "lv_trans/agent/tool_definitions.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    declaration = next(value for name, value in docs.assignments(tree) if name == "TOOL_DEFINITIONS")
    handlers = {next(item.value.value for item in node.keywords if item.arg == "handler_key")
                for node in declaration.elts}
    next(item for item in declaration.elts[0].keywords if item.arg == field).value = ast.Constant("unknown")
    with pytest.raises(ValueError):
        docs.tool_definitions(tree, handlers)


def test_developer_context_and_toolchain():
    instructions = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert len(instructions.encode("utf-8")) <= 70
    assert not list(docs.links(instructions))
    assert not (ROOT / "scripts/_tmp_check.py").exists()
    assert not (ROOT / "tests/_tmp_test.py").exists()
    assert 'requires-python = ">=3.8"' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert docs.read_json(ROOT / "web/tsconfig.json")["compilerOptions"]["strict"] is True
    commands = docs.read_json(ROOT / "web/package.json")["scripts"]
    assert {"typecheck", "lint", "test", "contracts:check"} <= commands.keys()


def test_latest_documentation_entry_is_dated_and_attributed():
    from datetime import datetime
    import re

    log = (ROOT / "docs/项目更新文档.md").read_text(encoding="utf-8")
    latest = log.split("\n## ", 2)[1]
    timestamp = re.search(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?[+-]\d\d:\d\d", latest)
    assert timestamp and datetime.fromisoformat(timestamp.group()).tzinfo
    assert re.search(r"修改人[：:\s]+\S+", latest)
    assert "文档同步" in latest
    assert "验证" in latest or "回归" in latest
