"""Offline documentation inventory, reference and portable-evidence checks.

Run from any directory: python -B scripts/check_project_docs.py --check
--generate only refreshes the declared inventory; check never writes files.
No application imports, configuration values, services or Git are read.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import html
import json
import math
import os
import re
import statistics
import sys
import unicodedata
from pathlib import Path
from html.parser import HTMLParser
from functools import lru_cache
from urllib.parse import unquote, urlsplit


APP_ROOT = Path(__file__).resolve().parents[1]
GOVERNANCE = Path("docs/文档治理")
INVENTORY = GOVERNANCE / "generated-inventory.json"
REGISTRY = GOVERNANCE / "documents.json"
REFERENCES = GOVERNANCE / "historical-references.json"
EVIDENCE = GOVERNANCE / "evidence/manifest.json"
VIEWS = GOVERNANCE / "history-views.json"
SCRIPT_ADAPTERS = {
    "scripts/run_reentrancy_audit.py": "lv_trans.audit.entrypoint",
}
CONFIG_SOURCES = (
    "lv_trans/conversion_config.py", "lv_trans/agent/config.py",
    "lv_trans/ai/client.py", "lv_trans/llm/config.py",
    "lv_trans/llm/defaults.py", "lv_trans/desktop_client.py",
    "lv_trans/bridge/config.py", "lv_trans/contracts/budgets.py",
    "lv_trans/llm/model_settings.py", "lv_trans/workbench/model_settings.py",
    "lv_trans/contracts/model.py", "lv_trans/configuration.py",
)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encoded(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True,
                       allow_nan=False) + "\n").encode("utf-8")


def read_json(path: Path):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key: " + key)
            result[key] = value
        return result
    def reject_constant(value):
        raise ValueError("nonfinite JSON constant: " + value)
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs,
                      parse_constant=reject_constant)


def inside(root: Path, relative: str) -> Path:
    candidate = Path(relative)
    raw_parts = relative.split("/")
    if (candidate.is_absolute() or "\\" in relative or any(part == ".." for part in raw_parts)
            or relative != "." and any(not part or part == "." or part.endswith((" ", "."))
                                        for part in raw_parts)):
        raise ValueError("noncanonical project path: " + relative)
    root = Path(os.path.abspath(str(root)))
    path = Path(os.path.abspath(str(root / relative)))
    lexical = path.relative_to(root)
    if any(part.startswith(".") and part not in (".gitignore", ".gitattributes") for part in lexical.parts):
        raise ValueError("private/relative traversal path: " + relative)
    for parent in (path,) + tuple(path.parents):
        if parent == root.parent:
            break
        if parent.is_symlink() or getattr(parent.lstat(), "st_file_attributes", 0) & 1024:
            raise ValueError("reparse input: " + relative)
    return path


def root_json(root: Path, relative: Path):
    return read_json(inside(root, relative.as_posix()))


def output_path(root: Path, relative: str) -> Path:
    candidate = Path(relative)
    if candidate.is_absolute() or any(p in ("..", ".") or p.startswith(".") for p in candidate.parts):
        raise ValueError("invalid generated output path")
    target = root / candidate
    parent = target if target.exists() else target.parent
    while not parent.exists():
        parent = parent.parent
    inside(root, parent.relative_to(root).as_posix())
    return target


def environment_names(tree, *, source_path=None):
    """Resolve declared environment names, including literal tuple-loop bindings."""
    process, nested = set(), set()

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.bindings = {}
            self.classes = []
            self.functions = []

        def visit_ClassDef(self, node):
            self.classes.append(node.name)
            self.generic_visit(node)
            self.classes.pop()

        def visit_FunctionDef(self, node):
            if (source_path == "lv_trans/ai/client.py"
                    and self.classes == ["_ConversionAiSourceAdapter"]
                    and node.name in ("getenv", "env")):
                expected = {
                    "getenv": "@staticmethod\ndef getenv(name, *default):\n    return os.environ.get(name, *default)\n",
                    "env": "@staticmethod\ndef env(name):\n    return os.environ[name]\n",
                }
                reference = ast.parse(expected[node.name]).body[0]
                if ast.dump(node, include_attributes=False) != ast.dump(reference, include_attributes=False):
                    raise ValueError("configuration environment forwarder contract changed")
                # The exact pure forwarder has no declared key of its own.
                # Its concrete domain call sites are resolved separately below.
                return
            self.functions.append(node.name)
            self.generic_visit(node)
            self.functions.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_For(self, node):
            previous = dict(self.bindings)
            try:
                rows = ast.literal_eval(node.iter)
            except (ValueError, TypeError):
                rows = None
            if rows is not None and isinstance(node.target, (ast.Tuple, ast.List)):
                for index, target in enumerate(node.target.elts):
                    if isinstance(target, ast.Name):
                        self.bindings[target.id] = [row[index] for row in rows]
            self.generic_visit(node)
            self.bindings = previous

        def add(self, node, target):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                target.add(node.value)
            elif isinstance(node, ast.Name) and node.id in self.bindings:
                values = self.bindings[node.id]
                if not all(isinstance(value, str) for value in values):
                    raise ValueError("non-string environment declaration")
                target.update(values)
            else:
                raise ValueError("dynamic environment name needs static contract")

        def visit_Call(self, node):
            func = node.func
            if isinstance(func, ast.Attribute):
                owner = func.value
                if (func.attr == "getenv" and isinstance(owner, ast.Name) and owner.id == "os"
                        or func.attr == "get" and isinstance(owner, ast.Attribute)
                        and owner.attr == "environ"):
                    if not node.args:
                        raise ValueError("environment call has no name")
                    self.add(node.args[0], process)
                elif func.attr == "get" and isinstance(owner, ast.Name) and owner.id == "nested_env":
                    self.add(node.args[0], nested)
                elif (source_path == "lv_trans/configuration.py"
                        and self.classes == ["ConfigurationService"]
                        and self.functions == ["load_conversion_ai"]
                        and isinstance(owner, ast.Name) and owner.id == "adapter"
                        and func.attr in ("getenv", "env")):
                    if not node.args:
                        raise ValueError("configuration environment adapter call has no name")
                    self.add(node.args[0], process)
            self.generic_visit(node)

        def visit_Subscript(self, node):
            if isinstance(node.value, ast.Attribute) and node.value.attr == "environ":
                key = node.slice.value if isinstance(node.slice, ast.Index) else node.slice
                self.add(key, process)
            self.generic_visit(node)

    Visitor().visit(tree)
    return sorted(process), sorted(nested)


def assignments(tree):
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    yield target.id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            yield node.target.id, node.value


def declarations(root: Path):
    """Extract structure, never evaluate expressions or export default secrets."""
    result = []
    for relative in CONFIG_SOURCES:
        data = inside(root, relative).read_bytes()
        tree = ast.parse(data.decode("utf-8-sig"))
        classes = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                fields = [item.target.id for item in node.body
                          if isinstance(item, ast.AnnAssign)
                          and isinstance(item.target, ast.Name)]
                if fields:
                    classes.append({"name": node.name, "fields": fields})
        constants = []
        for name, value in assignments(tree):
            candidate = value
            if isinstance(value, ast.Call) and value.args:
                candidate = value.args[0]
            if isinstance(candidate, ast.Dict):
                if any(not isinstance(key, ast.Constant) or not isinstance(key.value, str)
                       for key in candidate.keys):
                    raise ValueError("dynamic configuration key needs static contract")
                keys = [key.value for key in candidate.keys]
                if len(keys) != len(set(keys)):
                    raise ValueError("duplicate configuration key")
                if keys:
                    constants.append({"name": name, "keys": keys})
        environment, nested = environment_names(tree, source_path=relative)
        result.append({"path": relative, "sha256": digest(data),
                       "classes": classes, "mapping_keys": constants,
                       "environment_names": environment, "nested_environment_keys": nested})
    return result


def tool_definitions(tree, handler_names):
    """Read the version-one declaration without importing or executing product code."""
    fields = {"name", "description", "parameters", "writes_code", "uses_com",
              "path_kind", "recent_operation", "refreshes_subvi", "artifact_role",
              "handler_key", "version", "skill_order", "result_profile",
              "phase_policy_ref", "intent_policy_ref", "authorization_policy_ref"}
    values = [value for name, value in assignments(tree) if name == "TOOL_DEFINITIONS"]
    bindings = [node for node in ast.walk(tree) if isinstance(node, ast.Name)
                and node.id == "TOOL_DEFINITIONS" and isinstance(node.ctx, (ast.Store, ast.Del))]
    if len(values) != 1 or len(bindings) != 1 or not isinstance(values[0], ast.Tuple):
        raise ValueError("tool definitions must be one explicit tuple declaration")

    def literal(node):
        if isinstance(node, ast.Constant):
            value = node.value
            if (value is None or type(value) in (str, bool, int)
                    or type(value) is float and math.isfinite(value)):
                return value
        elif isinstance(node, ast.List):
            return [literal(item) for item in node.elts]
        elif isinstance(node, ast.Dict):
            result = {}
            for key, value in zip(node.keys, node.values):
                if not isinstance(key, ast.Constant) or type(key.value) is not str:
                    raise ValueError("tool parameters require literal string keys")
                if key.value in result:
                    raise ValueError("duplicate tool parameter key")
                result[key.value] = literal(value)
            return result
        raise ValueError("dynamic tool definition requires an explicit static contract")

    def parameter_value(kind, value):
        return ((kind == "string" and type(value) is str and bool(value.strip()))
                or (kind == "boolean" and type(value) is bool)
                or (kind == "integer" and type(value) is int and value >= 0)
                or (kind == "array" and type(value) is list and bool(value)
                    and all(type(item) is str and item.strip() for item in value)))

    def parameter_spec(spec):
        if (type(spec) is not dict or set(spec) - {"type", "description", "enum", "default", "items"}
                or spec.get("type") not in ("string", "boolean", "integer", "array")
                or "description" in spec and type(spec["description"]) is not str):
            raise ValueError("invalid tool parameter property")
        kind = spec["type"]
        if kind == "array":
            items = spec.get("items")
            if (type(items) is not dict or items.get("type") != "string"
                    or set(items) - {"type", "description"}
                    or "description" in items and type(items["description"]) is not str):
                raise ValueError("tool array parameter requires string items")
        elif "items" in spec:
            raise ValueError("non-array tool parameter has items")
        if "enum" in spec:
            choices = spec["enum"]
            if (type(choices) is not list or not choices
                    or any(not parameter_value(kind, item) for item in choices)):
                raise ValueError("invalid tool parameter enum")
        if "default" in spec and (not parameter_value(kind, spec["default"])
                                   or "enum" in spec and spec["default"] not in spec["enum"]):
            raise ValueError("invalid tool parameter default")

    definitions = []
    for node in values[0].elts:
        if (not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name)
                or node.func.id != "ToolDefinition" or node.args):
            raise ValueError("unsupported tool definition constructor")
        keys = [item.arg for item in node.keywords]
        if len(keys) != len(set(keys)) or set(keys) != fields:
            raise ValueError("duplicate/unknown/missing tool definition field")
        value = {item.arg: literal(item.value) for item in node.keywords}
        if (any(type(value[key]) is not str or not value[key].strip()
                for key in ("name", "description", "handler_key", "version"))
                or not re.fullmatch(r"[a-z][a-z0-9_]*", value["name"])
                or value["version"] != "1"):
            raise ValueError("invalid tool name/description/version")
        if any(type(value[key]) is not bool for key in ("writes_code", "uses_com", "refreshes_subvi")):
            raise ValueError("non-boolean tool capability")
        if (value["path_kind"] not in ("vi", "folder", "batch", "section")
                or value["recent_operation"] not in ("vi", "folder", None)
                or value["artifact_role"] not in ("inspect", "convert", None)):
            raise ValueError("invalid tool classification")
        if (value["result_profile"] != value["name"] + "-result-v1"
                or value["phase_policy_ref"] != "selected-skill-intersection-v1"
                or value["authorization_policy_ref"] != "existing-desktop-and-native-scope-v1"
                or value["intent_policy_ref"] != (
                    "explicit-python-c-v1" if value["writes_code"] else "read-request-v1")):
            raise ValueError("invalid tool result profile or policy reference")
        handler = value["handler_key"]
        if not re.fullmatch(r"_[a-z][a-z0-9_]*", handler) or handler not in handler_names:
            raise ValueError("unknown/invalid tool handler")
        if type(value["skill_order"]) is not int or not 0 <= value["skill_order"] < 7:
            raise ValueError("invalid tool skill order")
        parameters = value["parameters"]
        if (type(parameters) is not dict or parameters.get("type") != "object"
                or set(parameters) - {"type", "properties", "required", "additionalProperties"}
                or type(parameters.get("properties")) is not dict
                or type(parameters.get("required")) is not list
                or parameters.get("additionalProperties") is not False):
            raise ValueError("invalid tool parameter schema")
        required = parameters["required"]
        if (any(type(name) is not str for name in required)
                or len(required) != len(set(required))
                or set(required) - set(parameters["properties"])):
            raise ValueError("invalid tool required parameters")
        for spec in parameters["properties"].values():
            parameter_spec(spec)
        definitions.append(value)
    names = [item["name"] for item in definitions]
    orders = [item["skill_order"] for item in definitions]
    if len(names) != len(set(names)):
        raise ValueError("duplicate tool definition")
    if len(definitions) != 7 or set(orders) != set(range(7)):
        raise ValueError("incomplete/duplicate tool skill order coverage")
    return definitions


def build_inventory(root: Path):
    scripts = []
    folder = inside(root, "scripts")
    for path in sorted(folder.glob("*.py")):
        if path.name == "_tmp_check.py":
            continue
        data = inside(root, path.relative_to(root).as_posix()).read_bytes()
        tree = ast.parse(data.decode("utf-8-sig"))
        implementation = {}
        contract_tree = tree
        adapter = SCRIPT_ADAPTERS.get(path.relative_to(root).as_posix())
        if adapter is not None:
            if not any(isinstance(node, ast.ImportFrom) and node.level == 0
                       and node.module == adapter
                       and any(item.name == "main" and item.asname in (None, "main")
                               for item in node.names) for node in tree.body):
                raise ValueError("script adapter must import its declared main")
            adapter_path = adapter.replace(".", "/") + ".py"
            adapter_data = inside(root, adapter_path).read_bytes()
            contract_tree = ast.parse(adapter_data.decode("utf-8-sig"))
            implementation = {"implementation_path": adapter_path,
                              "implementation_sha256": digest(adapter_data)}
        flags = set()
        for node in ast.walk(contract_tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "add_argument":
                    if any(not isinstance(arg, ast.Constant) or not isinstance(arg.value, str)
                           for arg in node.args):
                        raise ValueError("dynamic CLI argument needs static contract")
                    flags.update(arg.value for arg in node.args if arg.value.startswith("-"))
        scripts.append({"path": path.relative_to(root).as_posix(),
                        "sha256": digest(data), "cli_flags": sorted(flags),
                        **implementation,
                        "functions": [n.name for n in tree.body
                                      if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]})
    tool_path = "lv_trans/agent/tool_definitions.py"
    tool_data = inside(root, tool_path).read_bytes()
    host_tree = ast.parse(inside(root, "lv_trans/desktop_tools.py").read_text(encoding="utf-8"))
    host_types = [node for node in host_tree.body if isinstance(node, ast.ClassDef)
                  and node.name == "DesktopToolRegistry"]
    if len(host_types) != 1:
        raise ValueError("tool handler class missing/duplicate")
    handlers = {node.name for node in host_types[0].body if isinstance(node, ast.FunctionDef)}
    definitions = tool_definitions(ast.parse(tool_data.decode("utf-8")), handlers)
    capabilities = [{"name": item["name"], "flags": {
        "writes_code": item["writes_code"], "uses_com": item["uses_com"]}}
        for item in definitions]
    project = inside(root, "pyproject.toml").read_text(encoding="utf-8")
    entrypoints = parse_entrypoints(project)
    return {"schema": 1, "mode": "static-source-declarations-no-runtime-availability",
            "configurations": declarations(root), "scripts": scripts,
            "entrypoints": entrypoints,
            "tools": [{"name": item["name"], "parameters": item["parameters"]}
                      for item in definitions],
            "capabilities": capabilities, "tool_source": tool_path,
            "tool_source_sha256": digest(tool_data),
            "tool_result_source": "lv_trans/agent/tool_results.py",
            "tool_result_source_sha256": digest(
                inside(root, "lv_trans/agent/tool_results.py").read_bytes()),
            "tool_contracts": [{key: item[key] for key in (
                "name", "result_profile", "phase_policy_ref", "intent_policy_ref",
                "authorization_policy_ref")} for item in definitions]}


def parse_entrypoints(project: str):
    headers = re.findall(r"^\s*\[([^]\n]+)\]\s*(?:#.*)?$", project, re.M)
    if headers.count("project.scripts") != 1 or any(value.startswith("project.scripts.") for value in headers):
        raise ValueError("entrypoint section missing/duplicate/unsupported")
    section = re.split(r"^\s*\[project\.scripts\]\s*(?:#.*)?$", project, flags=re.M)[1]
    section = re.split(r"^\s*\[", section, maxsplit=1, flags=re.M)[0]
    result = {}
    for line in section.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r'''(?:([\w-]+)|"([^"\\]+)"|'([^']+)')\s*=\s*(?:"([^"\\]+)"|'([^']+)')\s*(?:#.*)?''', line)
        if not match:
            raise ValueError("unsupported entrypoint declaration")
        name = next(value for value in match.groups()[:3] if value is not None)
        value = next(value for value in match.groups()[3:] if value is not None)
        if name in result or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", value):
            raise ValueError("duplicate/invalid entrypoint")
        result[name] = value
    if not result:
        raise ValueError("empty entrypoints")
    return result


def visible_markdown(text: str) -> str:
    """Remove fenced and inline code; preserve line numbers for diagnostics."""
    lines = []
    fence = None
    for line in text.splitlines(keepends=True):
        match = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if match:
            marker = match.group(1)
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
            lines.append("\n")
        elif fence is not None:
            lines.append("\n")
        else:
            lines.append(re.sub(r"(`+).*?\1", "", line))
    return "".join(lines)


def slug(text: str) -> str:
    text = re.sub(r"<[^>]*>", "", text)
    text = re.sub(r"\[([^]]+)\]\([^)]*\)", r"\1", text)
    text = html.unescape(text).strip().lower().replace(" ", "-")
    return "".join(ch for ch in text if ch in "_-" or
                   unicodedata.category(ch)[0] in "LN")


def headings(text: str):
    seen = set()
    result = []
    # Code formatting contributes its text to GitHub heading anchors.
    fence = None
    previous = ""
    for line in text.splitlines():
        marker = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if marker:
            previous = ""
            value = marker.group(1)
            if fence is None:
                fence = value
            elif value[0] == fence[0] and len(value) >= len(fence):
                fence = None
            continue
        if fence is not None:
            continue
        match = re.match(r"^ {0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
        title = match.group(1) if match else None
        if title is None and previous and re.fullmatch(r" {0,3}(?:=+|-+)\s*", line):
            title = previous
        if title is not None:
            base = slug(title)
            candidate, count = base, 0
            while candidate in seen:
                count += 1
                candidate = base + "-" + str(count)
            seen.add(candidate)
            result.append((candidate, title))
        previous = line.strip() if title is None and not line.lstrip().startswith(("<", "|", "-", "*", ">")) else ""
    return result


class HtmlReferences(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids = set()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        for key in ("id", "name" if tag == "a" else "id"):
            if attrs.get(key):
                self.ids.add(attrs[key])
        if tag in ("a", "img"):
            value = attrs.get("href" if tag == "a" else "src")
            if value:
                self.urls.append((self.getpos()[0], value))


@lru_cache(maxsize=256)
def anchors(text: str):
    parser = HtmlReferences()
    parser.feed(visible_markdown(text))
    return {value for value, _ in headings(text)} | parser.ids


def links(text: str):
    clean = visible_markdown(text)
    definitions = {m.group(1).lower(): m.group(2).strip("<>") for m in re.finditer(
        r'^\s{0,3}\[([^]]+)\]:\s*(<[^>]+>|\S+)', clean, re.M)}
    pattern = r'''(?<!\\)!?\[[^]\n]*\]\(\s*(<[^>]+>|(?:[^()\s]|\([^()]*\))+)\s*(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\))?\s*\)'''
    for match in re.finditer(pattern, clean):
        yield clean.count("\n", 0, match.start()) + 1, html.unescape(match.group(1).strip("<>"))
    for match in re.finditer(r'(?<!\\)!?\[([^]\n]+)\]\[([^]\n]*)\]', clean):
        key = (match.group(2) or match.group(1)).lower()
        if key in definitions:
            yield clean.count("\n", 0, match.start()) + 1, definitions[key]
    for match in re.finditer(r'(?<![\\\]])!?\[([^]\n]+)\](?![(:\[])', clean):
        if match.group(1).lower() in definitions:
            yield clean.count("\n", 0, match.start()) + 1, definitions[match.group(1).lower()]
    parser = HtmlReferences()
    parser.feed(clean)
    yield from parser.urls


def render_history_views(root: Path, registry, history, manifest):
    """Derive navigable views; frozen original bytes remain separate evidence."""
    mapping = {item["source"]: item["view"] for item in manifest["views"]}
    if len(mapping) != len(manifest["views"]) or len(set(mapping.values())) != len(mapping):
        raise ValueError("duplicate history view")
    rendered = {}
    for source, view in mapping.items():
        entry = registry["documents"][source]
        data = inside(root, source).read_bytes()
        manifest_item = next(item for item in manifest["views"] if item["source"] == source)
        if (digest(data) != entry.get("frozen_sha256")
                or digest(data) != manifest_item.get("source_sha256")
                or len(data) != manifest_item.get("source_size")
                or entry.get("original_path", source) != manifest_item.get("original_path")):
            raise ValueError("history view source is not the frozen original")
        base = entry.get("original_path", source)
        text = data.decode("utf-8-sig")
        replacements = {}
        for _, url in links(text):
            if urlsplit(url).scheme in ("http", "https", "mailto", "app"):
                continue
            record = history["references"].get(source + "|" + url)
            if record:
                parsed = urlsplit(record["replacement"])
                target = Path(os.path.abspath(str((root / source).parent / unquote(parsed.path))))
            else:
                if reference_error(root, base, url):
                    raise ValueError("unresolved historical reference")
                parsed = urlsplit(url)
                target = Path(os.path.abspath(str((root / base).parent / unquote(parsed.path)))) \
                    if parsed.path else Path(os.path.abspath(str(root / base)))
                # A former self-link refers to this historical view, not the current guide.
                if target == Path(os.path.abspath(str(root / base))):
                    target = root / source
            relative = target.relative_to(root).as_posix()
            if relative in mapping:
                target = root / mapping[relative]
            destination = Path(os.path.relpath(target, (root / view).parent)).as_posix()
            if parsed.fragment:
                destination += "#" + parsed.fragment
            destination = destination.replace(" ", "%20")
            replacements[url] = destination
        # Rebase targets only on non-fenced lines. No source/evidence bytes are edited.
        result = []
        fence = None
        for line in text.splitlines(keepends=True):
            marker = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
            if marker:
                value = marker.group(1)
                if fence is None:
                    fence = value
                elif value[0] == fence[0] and len(value) >= len(fence):
                    fence = None
                result.append(line)
                continue
            if fence is None:
                for old, new in sorted(replacements.items(), key=lambda item: -len(item[0])):
                    pattern = r'''(\]\(\s*<?)''' + re.escape(old) + r'''(?=>?\s*(?:["'(]|\)))'''
                    line = re.sub(pattern, lambda match: match.group(1) + new, line)
                    line = line.replace('="' + old + '"', '="' + new + '"')
                    line = line.replace("='" + old + "'", "='" + new + "'")
                    line = re.sub(r"(\]:\s*)" + re.escape(old) + r"(?=\s|$)",
                                  lambda match: match.group(1) + new, line)
            result.append(line)
        original = Path(os.path.relpath(root / source, (root / view).parent)).as_posix()
        prefix = ("> 历史派生阅读视图（retired），原时点事实/失败不变。"
                  "源码链接只提供当前文件导航，不认证旧行语义。"
                  "原字节法证材料：[冻结原件](" + original + ")；SHA256 " + digest(data) + "。\n\n")
        rendered[view] = (prefix + "".join(result)).encode("utf-8")
    return rendered


def check_history(root: Path, registry, history):
    errors = []
    slices = root_json(root, GOVERNANCE / "history-slices.json")
    parts = []
    end = 0
    for item in slices["slices"]:
        data = inside(root, item["path"]).read_bytes()
        if (item["start"] != end or len(data) != item["end"] - item["start"]
                or len(data) != item["size"] or digest(data) != item["sha256"]):
            errors.append("history slice identity/boundary: " + item["path"])
        parts.append(data)
        end = item["end"]
    if end != slices["source_size"] or digest(b"".join(parts)) != slices["source_sha256"]:
        errors.append("history reconstruction mismatch")
    views = render_history_views(root, registry, history, root_json(root, VIEWS))
    for path, data in views.items():
        if inside(root, path).read_bytes() != data:
            errors.append("history view stale: " + path)
    return {"slices": len(parts), "views": len(views), "errors": errors}


def document_paths(root: Path):
    result = []
    def walk(folder):
        checked = inside(root, folder.relative_to(root).as_posix())
        for path in sorted(checked.iterdir()):
            path = inside(root, path.relative_to(root).as_posix())
            if path.is_dir():
                walk(path)
            elif path.suffix.lower() == ".md":
                result.append(path.relative_to(root).as_posix())
    walk(root / "docs")
    result += [name for name in ("README.md", "AGENTS.md", "CLAUDE.md", "web/README.md")
               if (root / name).exists() and inside(root, name).is_file()]
    return sorted(result)


def reference_error(root: Path, source: str, url: str):
    parsed = urlsplit(url)
    if parsed.scheme in ("https", "http", "mailto", "app"):
        return None
    if parsed.scheme:
        return "unsupported-scheme"
    raw = unquote(parsed.path).replace("\\", "/")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        return "absolute-local-path"
    path = Path(os.path.abspath(str((root / source).parent / raw))) if raw else root / source
    try:
        relative = path.relative_to(Path(os.path.abspath(str(root)))).as_posix()
    except ValueError:
        return "outside-application"
    if any(part.casefold() in ("output", "config", "mock", "node_modules", ".venv", ".git", ".aws", ".codex", ".agents", ".claude")
           for part in Path(relative).parts):
        return "nonportable-target"
    if not path.exists():
        return "missing-file"
    try:
        inside(root, relative)
    except ValueError:
        return "reparse-target"
    if parsed.fragment and path.is_file():
        fragment = unquote(parsed.fragment)
        if path.suffix.lower() == ".md":
            if fragment not in anchors(path.read_text(encoding="utf-8-sig")):
                return "missing-anchor"
        elif re.fullmatch(r"L\d+(?:-L\d+)?", fragment):
            numbers = [int(x) for x in re.findall(r"\d+", fragment)]
            count = len(path.read_text(encoding="utf-8-sig").splitlines())
            if min(numbers) < 1 or max(numbers) > count or numbers != sorted(numbers):
                return "invalid-source-line"
        elif fragment.startswith("symbol.") and path.suffix == ".py":
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            name = fragment[7:]
            for part in name.split("."):
                tree = next((n for n in tree.body if isinstance(n, (ast.ClassDef, ast.FunctionDef,
                            ast.AsyncFunctionDef)) and n.name == part), None)
                if tree is None:
                    return "missing-source-symbol"
        else:
            return "unsupported-source-fragment"
    return None


def check_links(root: Path, registry, history):
    errors = []
    actual = document_paths(root)
    entries = registry["documents"]
    if sorted(entries) != actual:
        errors.append({"kind": "document-coverage", "missing": sorted(set(actual) - set(entries)),
                       "stale": sorted(set(entries) - set(actual))})
    overrides = history["references"]
    used = set()
    count = 0
    historical = 0
    for source in actual:
        entry = entries.get(source, {})
        if entry.get("status") not in ("proposed", "accepted", "implemented", "retired"):
            errors.append({"source": source, "kind": "invalid-status"})
        if not entry.get("version") or not entry.get("acceptance"):
            errors.append({"source": source, "kind": "missing-version-acceptance"})
        data = inside(root, source).read_bytes()
        base = entry.get("original_path", source)
        if "frozen_sha256" in entry and digest(data) != entry["frozen_sha256"]:
            errors.append({"source": source, "kind": "historical-bytes-changed"})
        for line, url in links(data.decode("utf-8-sig")):
            count += 1
            problem = reference_error(root, base, url)
            key = source + "|" + url
            if key in overrides:
                used.add(key)
                record = overrides[key]
                replacement = record.get("replacement", "")
                valid = (problem is not None and record.get("original_error") == problem and record.get("reason")
                         and record.get("original_path", base) == base
                         and record.get("disposition") in ("historical-unavailable", "portable-evidence",
                                                          "repository-companion")
                         and replacement and not urlsplit(replacement).scheme
                         and reference_error(root, source, replacement) is None)
                if not valid:
                    errors.append({"source": source, "line": line, "url": url,
                                   "kind": "invalid-historical-resolution"})
                else:
                    historical += 1
            elif problem:
                errors.append({"source": source, "line": line, "url": url, "kind": problem})
    for key in sorted(set(overrides) - used):
        errors.append({"key": key, "kind": "stale-historical-resolution"})
    return {"documents": len(actual), "references": count,
            "explicit_resolutions": historical, "errors": errors}


def check_evidence(root: Path, manifest):
    errors = []
    paths = set()
    for item in manifest["files"]:
        relative = item["path"]
        if relative.casefold() in paths:
            errors.append("duplicate evidence path: " + relative)
        paths.add(relative.casefold())
        try:
            data = inside(root, relative).read_bytes()
            if digest(data) != item["sha256"] or len(data) != item["size"]:
                errors.append("evidence changed: " + relative)
        except (OSError, ValueError) as exc:
            errors.append("invalid evidence path: " + relative + ": " + type(exc).__name__)
    return {"files": len(paths), "errors": errors}


def replay_evidence(root: Path):
    """Recompute historical aggregate statistics; never launch a measurement."""
    evidence = check_evidence(root, root_json(root, EVIDENCE))
    if evidence["errors"]:
        raise ValueError("portable fixture/harness identity mismatch")
    folder = root / GOVERNANCE / "evidence"
    noise = root_json(root, GOVERNANCE / "evidence/readiness01-v2-analysis.json")
    smoke = root_json(root, GOVERNANCE / "evidence/smoke06-v2-analysis.json")
    invalid = root_json(root, GOVERNANCE / "evidence/readiness-noise-retest01-v2-analysis.json")
    if (smoke["status"] != "functional_only" or len(smoke["rounds"]) != 18
            or smoke["comparisons"] or smoke["performance_accepted"] is not False
            or invalid["status"] != "invalid" or invalid["rounds"] or invalid["comparisons"]
            or invalid["performance_accepted"] is not False):
        raise ValueError("historical failure/functional disposition changed")
    if len(noise["comparisons"]) != 5 or len(noise["rounds"]) != 30:
        raise ValueError("historical readiness sample coverage changed")
    statuses = []
    for comparison in noise["comparisons"]:
        rebuilt = {}
        for side in ("before", "after"):
            item = comparison[side]
            values = item["raw"]
            if len(values) != 10 or any(type(x) not in (int, float) or not math.isfinite(x) or x < 0
                                        for x in values):
                raise ValueError("invalid historical metric sample")
            mean = sum(values) / len(values)
            if mean <= 0 or statistics.median(values) <= 0:
                raise ValueError("zero historical metric baseline")
            stats = {"n": len(values), "p50": statistics.median(values),
                     "p95": sorted(values)[math.ceil(.95 * len(values)) - 1],
                     "cv": math.sqrt(sum((x - mean) ** 2 for x in values) / len(values)) / mean}
            if any(not math.isclose(stats[key], item[key], rel_tol=1e-12, abs_tol=1e-12)
                   for key in stats):
                raise ValueError("historical statistics mismatch")
            rebuilt[side] = stats
        left, right = rebuilt["before"], rebuilt["after"]
        status = ("noise_blocked" if max(left["cv"], right["cv"]) > .05 else
                  "passed" if all(right[k] <= left[k] * 1.05 for k in ("p50", "p95"))
                  else "regression")
        if comparison["status"] != status or any(not math.isclose(
                comparison["ratios"][key], right[key] / left[key], rel_tol=1e-12)
                for key in ("p50", "p95")):
            raise ValueError("historical gate/ratio mismatch")
        # Bind raw comparison arrays back to the carried formal rounds, not just summaries.
        for phase, side in (("H0S1", "before"), ("H1S1", "after")):
            samples = [r["metrics"][comparison["metric"]] for r in noise["rounds"]
                       if r["spec"].get("sample_kind") == "formal" and r["spec"]["phase"] == phase]
            if samples != comparison[side]["raw"]:
                raise ValueError("formal-round/summary sample mismatch")
        statuses.append(status)
    if statuses.count("noise_blocked") != 1 or noise["status"] != "noise_blocked" \
            or noise["performance_accepted"] is not False:
        raise ValueError("historical noise rejection changed")
    return {"passed": True, "scope": "historical analysis consistency only; no native measurement",
            "comparisons_replayed": len(statuses), "performance_accepted": False,
            "statuses": [smoke["status"], noise["status"], invalid["status"]]}


def check(root: Path):
    current = build_inventory(root)
    inventory_ok = inside(root, INVENTORY.as_posix()).read_bytes() == encoded(current)
    registry, history = root_json(root, REGISTRY), root_json(root, REFERENCES)
    link_result = check_links(root, registry, history)
    evidence = check_evidence(root, root_json(root, EVIDENCE))
    archives = check_history(root, registry, history)
    return {"inventory_matches": inventory_ok, "links": link_result, "evidence": evidence,
            "history": archives,
            "passed": inventory_ok and not link_result["errors"] and not evidence["errors"]
                      and not archives["errors"]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=APP_ROOT)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--generate", action="store_true")
    action.add_argument("--replay-evidence", action="store_true")
    action.add_argument("--generate-views", action="store_true")
    args = parser.parse_args(argv)
    try:
        root = Path(os.path.abspath(str(args.root)))
        inside(root, "scripts")
        if args.generate:
            target = output_path(root, INVENTORY.as_posix())
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(encoded(build_inventory(root)))
            print("Generated " + INVENTORY.as_posix())
            return 0
        if args.generate_views:
            rendered = render_history_views(root, root_json(root, REGISTRY),
                                            root_json(root, REFERENCES), root_json(root, VIEWS))
            for relative, data in rendered.items():
                target = output_path(root, relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            print("Generated history views: " + str(len(rendered)))
            return 0
        result = replay_evidence(root) if args.replay_evidence else check(root)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result["passed"] else 1
    except (OSError, ValueError, KeyError, SyntaxError, StopIteration, TypeError) as exc:
        print("documentation check failed: " + type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
