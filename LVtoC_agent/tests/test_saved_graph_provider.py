"""Owned worker lifecycle and existing Single consumer boundary, without LabVIEW."""

import ast
import hashlib
import json
from pathlib import Path
import sys
import threading
import time
import uuid

import pytest

from lv_trans.bridge.agent import TargetLanguage
from lv_trans.saved_graph.saved_graph_consumer import SavedGraphSinglePipeline
from lv_trans.saved_graph.saved_graph_ir import build_saved_graph_module
from lv_trans.saved_graph.saved_graph_provider import SavedGraphProvider
from lv_trans.extraction.models import ExtractionRequest
from lv_trans.ir.serialize import module_to_dict
from lv_trans.workbench.storage import ManagedStorage

pytestmark = pytest.mark.contract


@pytest.mark.parametrize("target", ["python", "c"])
@pytest.mark.parametrize("route", ["single", "folder", "extract"])
def test_default_cli_selects_saved_graph_without_advisor(tmp_path, monkeypatch, target, route):
    from lv_trans import __main__ as cli
    from lv_trans.composition import saved_graph
    source = tmp_path / ("project" if route == "folder" else "Main.vi")
    if route == "folder":
        source.mkdir()
    else:
        source.write_bytes(b"fixture")
    config = tmp_path / "conversion.json"
    config.write_text(json.dumps({"target": target, "output_dir": str(tmp_path / "output")}), encoding="utf-8")
    calls = []
    monkeypatch.setattr(saved_graph, "run_cli", lambda args, options: calls.append((args, options)))
    def forbidden(*args, **kwargs):
        raise AssertionError("Default CLI must not construct the Advisor chain")
    monkeypatch.setattr(cli, "LvTransAgent", forbidden)
    monkeypatch.setattr(cli, "BatchConverter", forbidden)
    argv = [str(source), "--config", str(config), "--no-ai"]
    if route == "single":
        argv.append("--convert")
    if route == "folder":
        argv.append("--folder")
    cli.main(argv)
    assert len(calls) == 1
    args, options = calls[0]
    assert args.frontend == "lvkit" and options.target.value == target
    assert options.use_ai is False and args.path == str(source)


def test_default_workbench_factory_selects_owned_saved_graph(owned):
    from lv_trans.workbench.production import make_registry_factory
    from lv_trans.saved_graph.saved_graph_workbench import SavedGraphWorkbenchRegistry
    provider, source, workspace = owned
    registry = make_registry_factory(com_broker=object(), conversations_reader=lambda: None,
                                     output_root=workspace.path, storage=workspace.storage)()
    assert isinstance(registry, SavedGraphWorkbenchRegistry)
    assert registry.session is None  # Request identity is captured at attach_context.
    assert registry._saved_resume and registry._saved_persistent_sdk


def test_worker_configuration_is_explicit_and_does_not_fallback(tmp_path, monkeypatch):
    from lv_trans.composition.saved_graph import worker_configuration
    wrong = tmp_path / "worker.json"
    wrong.write_text('{"unexpected":true}', encoding="utf-8")
    with pytest.raises(ValueError, match="GRAPH_WORKER_CONFIG_INVALID"):
        worker_configuration(wrong)
    with pytest.raises(FileNotFoundError):
        worker_configuration(tmp_path / "missing.json")


@pytest.mark.parametrize("bits", [32, 64])
def test_registered_labview_library_uses_target_registry_view(tmp_path, monkeypatch, bits):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from lv_trans.composition import saved_graph

    calls = []
    def open_key(hive, subkey, reserved, access):
        calls.append((hive, subkey, access))
        return nullcontext("opened")

    registry = SimpleNamespace(HKEY_LOCAL_MACHINE="HKLM", KEY_READ=1, KEY_WOW64_32KEY=2,
                               KEY_WOW64_64KEY=4, REG_SZ=1, REG_EXPAND_SZ=2, OpenKey=open_key,
                               QueryValueEx=lambda key, name: (str(tmp_path), 1) if name == "Path" else None)
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LV_TRANS_LABVIEW_BITNESS", str(bits))
    assert saved_graph._installed_vilib() is None
    library = tmp_path / "vi.lib"
    library.mkdir()
    assert saved_graph._installed_vilib() == library
    assert calls[-1] == ("HKLM", r"SOFTWARE\National Instruments\LabVIEW\CurrentVersion", 3 if bits == 32 else 5)


@pytest.mark.parametrize("mode", ["auto", "explicit", "authorized", "ambiguous"])
def test_vilib_discovery_respects_configured_source_roots(tmp_path, monkeypatch, mode):
    from types import SimpleNamespace
    from lv_trans.composition import saved_graph

    installed = tmp_path / "installed" / "vi.lib"
    other = tmp_path / "other" / "vi.lib"
    installed.mkdir(parents=True)
    other.mkdir(parents=True)
    def discover():
        assert mode == "auto"
        return installed
    monkeypatch.setattr(saved_graph, "_installed_vilib", discover)
    configs = {"auto": {}, "explicit": {"vilib_root": str(other)}, "authorized": {"allowed_roots": [str(other)]},
               "ambiguous": {"allowed_roots": [str(other), str(installed)]}}
    provider = saved_graph.create_provider(SimpleNamespace(path=tmp_path), config=configs[mode])
    expected = None if mode == "ambiguous" else str(installed if mode == "auto" else other)
    assert provider.vilib_root == expected
    assert (installed in provider.allowed_roots) == (mode in ("auto", "ambiguous"))


@pytest.mark.parametrize("chosen", ["installation", "vi.lib", "invalid", "cancel"])
def test_missing_vilib_asks_once_and_retries_original_roots(tmp_path, monkeypatch, chosen):
    from types import SimpleNamespace
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession

    library = tmp_path / "installation" / "vi.lib"
    library.mkdir(parents=True)
    provider = SimpleNamespace(workspace=None, allowed_roots=(tmp_path,), vilib_root=None, cancelled=False)
    session = SavedGraphSession(provider)
    root = tmp_path / "Main.vi"
    attempts, prompts = [], []
    def walk(roots, authorize, on_read, on_node):
        attempts.append(list(roots))
        issues = [] if provider.vilib_root else [{"code": "VILIB_ROOT_UNCONFIGURED"}]
        return {str(root): SimpleNamespace(errors=issues)}, None, []
    def choose():
        prompts.append(True)
        return {"installation": library.parent, "vi.lib": library, "invalid": tmp_path, "cancel": None}[chosen]
    monkeypatch.setattr(session, "_walk", walk)
    session.select_library = choose
    result, _, _ = session.walk(iter([root]))
    valid = chosen in ("vi.lib", "installation")
    assert prompts == [True] and attempts == [[root]] * (2 if valid else 1)
    assert bool(result[str(root)].errors) != valid
    assert (library in provider.allowed_roots) == valid
    if chosen == "invalid":
        assert str(tmp_path / "vi.lib") in result[str(root)].errors[0]["message"]
    session.walk([root])
    assert prompts == [True]


@pytest.mark.parametrize("code, retries", [("VILIB_DEPENDENCY_MISSING", True),
                                          ("PACKED_EXTERNAL_CONTRACT_REQUIRED", False)])
def test_only_library_diagnostics_offer_an_alternate_installation(tmp_path, monkeypatch, code, retries):
    from types import SimpleNamespace
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession

    old_library = tmp_path / "first" / "vi.lib"
    new_library = tmp_path / "second" / "vi.lib"
    old_library.mkdir(parents=True)
    new_library.mkdir(parents=True)
    session = SavedGraphSession(SimpleNamespace(workspace=None, allowed_roots=(old_library,),
                                                vilib_root=str(old_library), cancelled=False))
    def walk(*args):
        issues = [] if session.provider.vilib_root == str(new_library) else [{"code": code}]
        return {"root": SimpleNamespace(errors=issues)}, None, []
    monkeypatch.setattr(session, "_walk", walk)
    chosen = []
    def select():
        chosen.append(new_library)
        return new_library
    session.select_library = select
    result, _, _ = session.walk([tmp_path / "Main.vi"])
    assert chosen == ([new_library] if retries else [])
    assert bool(result["root"].errors) != retries


def test_portable_reader_loads_operator_sidecar_and_preserves_overrides(tmp_path, monkeypatch):
    from lv_trans.composition.saved_graph import worker_configuration

    portable = tmp_path / "LV Agent" / "LVAgentDesktop.exe"
    portable.parent.mkdir()
    portable.touch()
    sidecar = portable.with_name("saved_graph.local.json")
    token = "C/Example/Device.lvlibp/Member.vi"
    config = {"vilib_root": "C:/LabVIEW/vi.lib", "external_calls": {
        token: {"function": "example", "inputs": [11], "outputs": [1, 3]}}}
    sidecar.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("PORTABLE_EXECUTABLE_FILE", str(portable))
    monkeypatch.delenv("LVKIT_WORKER_CONFIG", raising=False)
    assert worker_configuration() == config
    sidecar.write_text('{"unsupported":1}', encoding="utf-8")
    with pytest.raises(ValueError, match="GRAPH_WORKER_CONFIG_INVALID"):
        worker_configuration()
    override = tmp_path / "override.json"
    override.write_text('{"timeout_seconds":30}', encoding="utf-8")
    monkeypatch.setenv("LVKIT_WORKER_CONFIG", str(override))
    assert worker_configuration() == {"timeout_seconds": 30}
    explicit = tmp_path / "explicit.json"
    explicit.write_text("{}", encoding="utf-8")
    assert worker_configuration(explicit) == {}


def test_reader_does_not_discover_configuration_in_the_vi_or_working_directory(tmp_path, monkeypatch):
    from lv_trans.composition import saved_graph

    monkeypatch.chdir(tmp_path)
    (tmp_path / "saved_graph.local.json").write_text('{"timeout_seconds":17}', encoding="utf-8")
    monkeypatch.setattr(saved_graph, "__file__", str(tmp_path / "bundle/lv_trans/composition/saved_graph.py"))
    monkeypatch.delenv("LVKIT_WORKER_CONFIG", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("PORTABLE_EXECUTABLE_FILE", "LVAgentDesktop.exe")
    assert saved_graph.worker_configuration() == {}
    monkeypatch.setenv("PORTABLE_EXECUTABLE_FILE", str(tmp_path / "LVAgentDesktop.exe"))
    monkeypatch.setattr(sys, "frozen", False)
    assert saved_graph.worker_configuration() == {}


@pytest.mark.parametrize("authorized", [False, True])
def test_saved_installation_aliases_require_an_explicit_source_root(tmp_path, monkeypatch, authorized):
    from types import SimpleNamespace
    pytest.importorskip("networkx")
    pytest.importorskip("PIL")
    from lv_trans.saved_graph.direct_graph_frontend import DirectGraphFrontend, GraphFrontendError
    from lv_trans.saved_graph.saved_graph_reader import read_saved_graph

    library = tmp_path / "vi.lib"
    resource = tmp_path / "resource"
    cache = tmp_path / "cache"
    for folder in (library, resource, cache):
        folder.mkdir()
    member = resource / "Exact.vi"
    member.write_bytes(b"fixture")

    class PathObserved(Exception):
        pass

    def build(frontend, path):
        frontend.resolve_call(SimpleNamespace(vi_path=path, name=member.name, qualified_name=None,
            qualified_path="<resource>/Exact.vi", id="call", node_type="iUse"))

    def load(frontend, path, *, connector_only=False):
        raise PathObserved(frontend.source_path(path))

    monkeypatch.setattr(DirectGraphFrontend, "build", build)
    monkeypatch.setattr(DirectGraphFrontend, "load", load)
    roots = [library, resource] if authorized else [library]
    payload = {"vi_path": str(library / "Owner.vi"), "allowed_roots": list(map(str, roots)),
               "cache": str(cache), "vilib_root": str(library)}
    if authorized:
        with pytest.raises(PathObserved) as result:
            read_saved_graph(payload)
        assert result.value.args == (member.resolve(),)
    else:
        with pytest.raises(GraphFrontendError) as result:
            read_saved_graph(payload)
        assert result.value.diagnostic["code"] == "SAVED_CALLEE_UNAVAILABLE"
        assert result.value.diagnostic["detail"] == "<resource>/Exact.vi"


@pytest.mark.parametrize("reference, libraries, expected", [
    ("<vilib>/Dep.vi", 1, "resolved"),
    ("<vilib>/Absent.vi", 1, "VILIB_DEPENDENCY_MISSING"),
    ("<vilib>/Dep.vi", 2, "VILIB_ROOT_UNCONFIGURED"),
    ("<vilib>/Dep.vi", 0, "VILIB_ROOT_UNCONFIGURED"),
    ("C/ThirdParty/Foo.lvlibp/Dep.vi", 0, "PACKED_EXTERNAL_CONTRACT_REQUIRED"),
])
def test_saved_callee_uses_unambiguous_library_or_reports_binding(tmp_path, monkeypatch, reference, libraries, expected):
    from types import SimpleNamespace
    from lv_trans.saved_graph.direct_graph_frontend import DirectGraphFrontend, GraphFrontendError
    from lv_trans.saved_graph.saved_graph_reader import read_saved_graph

    roots = [tmp_path / "scope"]
    roots[0].mkdir()
    for i in range(libraries):
        library = tmp_path / str(i) / "vi.lib"
        library.mkdir(parents=True)
        (library / "Dep.vi").touch()
        roots.append(library)

    def build(frontend, path):
        frontend.resolve_call(SimpleNamespace(vi_path=path, id="call", node_type="iUse", qualified_path=reference))
        assert frontend.calls["call"] == roots[1] / "Dep.vi"
        raise StopIteration("resolved")

    monkeypatch.setattr(DirectGraphFrontend, "load", lambda self, path, **kwargs: path)
    monkeypatch.setattr(DirectGraphFrontend, "build", build)
    from lv_trans.saved_graph.inprocess_provider import InProcessSavedGraphProvider
    provider = InProcessSavedGraphProvider(workspace=None, allowed_roots=roots)
    payload = {"vi_path": str(roots[0] / "Main.vi"), "allowed_roots": list(map(str, roots)),
               "cache": str(roots[0]), "vilib_root": provider.vilib_root}
    if expected == "resolved":
        with pytest.raises(StopIteration, match="resolved"):
            read_saved_graph(payload)
    else:
        with pytest.raises(GraphFrontendError) as error:
            read_saved_graph(payload, authorize_dependency=lambda path: pytest.fail(str(path)))
        assert error.value.diagnostic["code"] == expected
        assert reference in error.value.diagnostic["detail"]


def test_saved_reader_resolves_extra_vilib_only_from_unique_explicit_root(tmp_path, monkeypatch):
    from lv_trans.saved_graph.direct_graph_frontend import DirectGraphFrontend, GraphFrontendError
    from lv_trans.saved_graph.saved_graph_reader import read_saved_graph

    caller = tmp_path / "Main.vi"
    selected = tmp_path / "v1" / "ExtraVILib"
    other = tmp_path / "v2" / "ExtraVILib"
    selected.mkdir(parents=True)
    other.mkdir(parents=True)
    result = []

    def build(frontend, path):
        for tail in (["Channels", "Write.vi"], ["..", "Write.vi"]):
            result.append(frontend.saved_reference_path(path, ["<extravilib>"] + tail))
        if frontend.library_roots.get("<extravilib>") == selected:
            first = selected / "Tag-bool" / "Write.vi"
            second = selected / "Accumulator Tag-dbl" / "Write.vi"
            frontend._bind_module(str(first), "Write")
            frontend._bind_module(str(second), "Write")
            relocated = DirectGraphFrontend(library_roots={"<extravilib>": other})
            assert frontend._module_entry(first, "Write") == relocated._module_entry(other / "Tag-bool" / "Write.vi", "Write")
            assert frontend._module_entry(first, "Write") != frontend._module_entry(second, "Write")
        raise StopIteration

    monkeypatch.setattr(DirectGraphFrontend, "build", build)
    request = {"vi_path": str(caller), "cache": str(tmp_path), "allowed_roots": [str(tmp_path)]}
    with pytest.raises(StopIteration):
        read_saved_graph(request)
    assert result == [None, None]
    result.clear()
    request["allowed_roots"].append(str(selected))
    with pytest.raises(StopIteration):
        read_saved_graph(request)
    assert result == [selected / "Channels" / "Write.vi", None]
    request["allowed_roots"].append(str(other))
    with pytest.raises(GraphFrontendError) as failure:
        read_saved_graph(request)
    assert failure.value.diagnostic["code"] == "AMBIGUOUS_EXTRA_VILIB"


def test_saved_reader_requests_exact_vi_before_reading_its_connector(tmp_path, monkeypatch):
    from lv_trans.saved_graph.direct_graph_frontend import DirectGraphFrontend, GraphFrontendError
    from lv_trans.saved_graph.saved_graph_reader import read_saved_graph
    base = tmp_path / "scope"
    base.mkdir()
    vi = tmp_path / "Dep.vi"
    vi.touch()
    archive = tmp_path / "Dep.llb"
    archive.touch()
    requested = []

    def build(frontend, path):
        assert frontend.source_path(vi) == vi
        assert frontend.source_path(vi) == vi
        frontend.source_path(archive)

    def allow(path):
        requested.append(path)
        return path == vi

    monkeypatch.setattr(DirectGraphFrontend, "build", build)
    with pytest.raises(GraphFrontendError) as error:
        read_saved_graph({"vi_path": str(base / "Main.vi"), "allowed_roots": [str(base)], "cache": str(base)},
                         authorize_dependency=allow)
    assert error.value.diagnostic["code"] == "SOURCE_OUT_OF_SCOPE" and requested == [vi]


def test_saved_graph_checks_archive_scope_before_opening(tmp_path, monkeypatch):
    from types import SimpleNamespace
    pytest.importorskip("networkx")
    pytest.importorskip("PIL")
    from lv_trans._vendor.lvkit import extractor
    from lv_trans.saved_graph.direct_graph_frontend import DirectGraphFrontend, GraphFrontendError
    from lv_trans.saved_graph.saved_graph_reader import read_saved_graph

    allowed, cache = tmp_path / "allowed", tmp_path / "cache"
    allowed.mkdir()
    cache.mkdir()
    (tmp_path / "Foreign.llb").write_bytes(b"not authorized")

    def build(frontend, path):
        frontend.resolve_call(SimpleNamespace(vi_path=path, name="Member.vi", qualified_name=None,
            qualified_path="//Foreign.llb/Member.vi", id="call", node_type="iUse"))

    def forbidden(*args):
        pytest.fail("Archive extraction ran outside the source scope")

    monkeypatch.setattr(DirectGraphFrontend, "build", build)
    monkeypatch.setattr(extractor, "extract_llb", forbidden)
    with pytest.raises(GraphFrontendError) as result:
        read_saved_graph({"vi_path": str(allowed / "Owner.vi"), "allowed_roots": [str(allowed)], "cache": str(cache)})
    assert result.value.diagnostic["code"] == "SOURCE_OUT_OF_SCOPE"


def saved_workbench(provider, source, workspace):
    from types import SimpleNamespace
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    from lv_trans.saved_graph.saved_graph_workbench import SavedGraphWorkbenchRegistry
    from lv_trans.agent.config import EffectiveRunConfig
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.contracts.budgets import BudgetPolicy
    published = []
    registry = SavedGraphWorkbenchRegistry(session=SavedGraphSession(provider))
    registry.bind_execution_context(ExecutionContext(TaskLedger("saved-graph-test",
        policy=BudgetPolicy(tool_call=20, stage_attempt=100, resource=5))))
    registry.attach_context(SimpleNamespace(
        context=SimpleNamespace(request_id="saved-graph-contract-test"),
        run_configuration=EffectiveRunConfig(agent_mode="auto", vi_permission_mode="ask",
            approved_folders=(str(source.parent), str(workspace.path))),
        publish_tool_result=published.append, request_approval=lambda *args, **kwargs: False,
        is_cancelled=lambda: provider.cancelled))
    registry.authorize_from_messages([{"role": "user", "content":
        'Convert to Python: "{}"\n本地 VI 文件夹："{}"'.format(source, source.parent)}])
    return registry, published


@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("mode", ["auto", "ask", "full"])
def test_attachment_mismatch_uses_original_with_captured_read_policy(owned, monkeypatch, mode, allow):
    provider, unused, workspace = owned
    selected = unused.parent / "desktop" / "Project"
    original = unused.parent / "source" / "Project"
    selected.mkdir(parents=True)
    folder = original / "SubVI"
    folder.mkdir(parents=True)
    source = folder / "Main.vi"
    source.write_bytes(b"original")
    copy = selected / "SubVI" / "Main.vi"
    copy.parent.mkdir()
    copy.write_bytes(b"copy")
    provider.allowed_roots = (workspace.path,)
    registry, _ = saved_workbench(provider, source, workspace)
    registry.set_permission_mode(mode)
    registry.set_user_approved_paths([], [str(selected)])
    registry.authorize_from_messages([{"role": "user", "content": str(source) +
        '\n\n本轮选择的附件（路径数据）：\n本地 VI 文件夹："' + selected.as_posix() + '"'}])
    approvals = []

    def decide(kind, tool, summary):
        assert original not in provider.allowed_roots
        assert source not in provider.allowed_roots
        approvals.append((kind, tool, summary))
        return allow

    registry._wb_execution.request_approval = decide
    successful_worker(provider, source, monkeypatch)
    if mode != "ask":
        result = registry.execute("inspect_vi", {"vi_path": str(source)})
        assert result["ok"] and result["vi_path"] == str(source)
        assert not approvals and source in provider.allowed_roots and original not in provider.allowed_roots
        return
    if allow:
        result = registry.execute("inspect_vi", {"vi_path": str(source)})
        assert result["ok"] and result["vi_path"] == str(source)
        assert original in provider.allowed_roots
        assert registry._validated_vi_path(source) == source
    else:
        with pytest.raises(PermissionError, match="未批准"):
            registry._validated_vi_path(source)
        assert original not in provider.allowed_roots and source not in provider.allowed_roots
        assert registry.session.worker_requests == 0
    assert len(approvals) == 1
    kind, tool, summary = approvals[0]
    assert (kind, tool) == ("path", "inspect_vi_folder")
    assert summary["目标 VI"] == str(source)
    assert summary["所选文件夹"] == str(selected)
    assert summary["申请范围"] == str(original)
    assert summary["access"] == "read" and summary["scope"] == "本轮运行"


@pytest.mark.parametrize("mode", ["ask", "auto", "full"])
@pytest.mark.parametrize("project_marker", [False, True])
@pytest.mark.parametrize("allow", [False, True])
def test_root_connector_scope_prompts_and_retries_same_inspection(owned, monkeypatch, project_marker, allow, mode):
    from lv_trans.agent.runtime import RuntimeCore
    provider, unused, workspace = owned
    project = unused.parent / "Original"
    source = project / "Main" / "Root.vi"
    dependency = project / "Shared" / "Generate.vi"
    for path in (source, dependency):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"fixture")
    if project_marker:
        (project / "Original.lvproj").touch()
    registry, _ = saved_workbench(provider, source, workspace)
    registry.set_permission_mode(mode)
    provider.allowed_roots = (source.parent,)
    successful_worker(provider, source, monkeypatch)
    extract = provider.extract
    attempts = []

    def read(request):
        attempts.append(request.resolved_vi_path)
        if not any(root == dependency or root in dependency.parents for root in provider.allowed_roots):
            return provider._failure(dependency, "SOURCE_OUT_OF_SCOPE", "outside explicit source roots", "graph")
        return extract(request)

    monkeypatch.setattr(provider, "extract", read)
    approvals = []

    def decide(kind, tool, summary):
        assert dependency not in provider.allowed_roots and project not in provider.allowed_roots
        approvals.append(summary)
        return allow

    registry._wb_execution.request_approval = decide
    report = registry.execute("inspect_vi", {"vi_path": str(source)})
    if mode != "ask":
        assert report["ok"] and attempts == [source, source]
        assert not approvals and dependency in provider.allowed_roots and project not in provider.allowed_roots
        assert any(str(dependency) in entry for entry in registry.auto_grants_since(0))
        return
    assert report["ok"] is allow
    assert len(approvals) == 1 and approvals[0]["主 VI"] == str(source)
    assert approvals[0]["所需依赖"] == str(dependency)
    scope = project if project_marker else dependency
    assert approvals[0]["申请范围"] == str(scope)
    assert (scope in provider.allowed_roots) is allow
    assert attempts == [source] * (2 if allow else 1)
    if not allow:
        assert str(dependency) in RuntimeCore._inspection_failure_notice([report])
        assert "普通错误" in RuntimeCore._inspection_failure_notice([{"diagnostics": None, "error": "普通错误"}])


def test_saved_graph_workbench_dispatch_tree_paging_and_batch(owned, monkeypatch):
    provider, source, workspace = owned
    successful_worker(provider, source, monkeypatch)
    registry, published = saved_workbench(provider, source, workspace)
    progress = []
    registry.set_progress_callback(lambda *event: progress.append(event))
    inspected = registry.execute("inspect_vi", {"vi_path": str(source)})
    assert inspected["ok"] and inspected["logic_tree"]["logic_tree_stats"]["total"] == 1
    assert inspected["representation"] == "saved-graph-ir-json"
    tree = json.loads(Path(inspected["logic_tree"]["logic_tree_file"]).read_text(encoding="utf-8"))
    node = tree["nodes_by_path"][str(source).lower()]
    assert Path(node["ir_artifact"]["path"]).is_file()
    registry.record_analysis_status(source, "degraded")
    tree = json.loads(Path(inspected["logic_tree"]["logic_tree_file"]).read_text(encoding="utf-8"))
    assert tree["nodes_by_path"][str(source).lower()]["analysis_status"] == "degraded"
    page = registry.execute("read_vi_section", {"vi_path": str(source), "offset": 500, "max_chars": 500})
    text = Path(inspected["ir_file"]).read_text(encoding="utf-8")
    assert page["section_text"] == text[500:1000]
    converted = registry.execute("convert_vi_batch", {"vi_paths": [str(source)], "target": "python"})
    assert converted["ok"], converted
    assert converted["results"][0]["requested_artifact"]["behavior"] == "not_verified"
    assert [(name, payload["stage"]) for _, name, payload in progress] == [
        ("inspect_vi", "node_ready"), ("inspect_vi", "tree_ready"),
    ] + [
        ("convert_vi_batch", stage) for stage in
        ("graph_start", "graph_read", "graph_ready", "graph_emit", "graph_emit", "graph_register")]
    assert published and any(artifact.kind == "code" for artifact in published[-1].artifacts)
    assert registry.session.worker_requests == 1
    assert not provider.resource_observation().pending


def test_saved_graph_history_requires_authorized_root_and_fresh_source(owned, monkeypatch):
    provider, source, workspace = owned
    successful_worker(provider, source, monkeypatch)
    registry, _ = saved_workbench(provider, source, workspace)
    value = registry.execute("inspect_vi", {"vi_path": str(source)})
    tree_file = value["logic_tree"]["logic_tree_file"]
    assert not registry.restore_logic_tree(tree_file)
    registry.set_user_approved_paths([str(source)], [])
    registry.authorize_from_messages([{"role": "user", "content": 'Inspect "{}"'.format(source)}])
    assert registry.restore_logic_tree(tree_file)
    source.write_bytes(b"changed source")
    assert not registry.restore_logic_tree(tree_file)


@pytest.mark.parametrize("tool,args", [
    ("inspect_vi_folder", {"recursive": False}),
    ("convert_vi_folder", {"recursive": False, "target": "python"}),
    ("convert_vi", {"target": "python"}),
])
def test_saved_graph_folder_and_single_dispatch(owned, monkeypatch, tool, args):
    provider, source, workspace = owned
    successful_worker(provider, source, monkeypatch)
    registry, published = saved_workbench(provider, source, workspace)
    progress = []
    registry.set_progress_callback(lambda *event: progress.append(event))
    arguments = dict(args)
    arguments["folder_path" if tool.endswith("folder") else "vi_path"] = str(source.parent if tool.endswith("folder") else source)
    result = registry.execute(tool, arguments)
    assert result["ok"], result
    assert published[-1].tool_name == tool
    if tool.startswith("convert"):
        assert {name for _, name, _ in progress} == {tool}


@pytest.mark.parametrize("kind", ["timeout", "cancel", "malformed"])
def test_saved_graph_workbench_worker_failures_are_published(owned, monkeypatch, kind):
    provider, source, workspace = owned
    provider.timeout_seconds = 0.5 if kind == "timeout" else 5
    command(provider, monkeypatch, "print('malformed')" if kind == "malformed" else "import time;time.sleep(20)")
    registry, published = saved_workbench(provider, source, workspace)
    event = threading.Event()
    registry.set_stop_event(event)
    timer = threading.Timer(0.2, event.set) if kind == "cancel" else None
    if timer:
        timer.start()
    try:
        result = registry.execute("inspect_vi", {"vi_path": str(source)})
    finally:
        if timer:
            timer.join()
    expected = {"timeout": "GRAPH_TIMEOUT", "cancel": "CANCELED", "malformed": "GRAPH_INVALID_REPLY"}[kind]
    assert not result["ok"] and expected in result["error_codes"], result
    assert published[-1].status in ("failed", "canceled")
    assert not provider.resource_observation().pending


def test_saved_graph_cache_is_detached_source_checked_and_cancel_aware(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    provider, source, _ = owned
    successful_worker(provider, source, monkeypatch)
    session = SavedGraphSession(provider)
    request = ExtractionRequest(source)
    value = session.extract(request)
    value.ir.clear()
    assert session.extract(request).ir and session.worker_requests == 1
    source.write_bytes(b"changed")
    assert session.extract(request).errors[0]["code"] == "SOURCE_CHANGED" and session.worker_requests == 1
    session.request_cancel()
    assert session.extract(request).errors[0]["code"] == "CANCELED"


def graph_replies(sources, calls, *, failed=(), entries=None):
    """Finite saved graph fixture with independently chosen failed dependencies."""
    replies = {}
    for source in sources:
        if source.name in failed:
            replies[str(source)] = {"protocol": 1, "ok": False,
                "diagnostic": {"code": "UNSUPPORTED_NODE", "detail": "fixture failure", "path": str(source)}}
            continue
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        program = ast.parse("from typing import NamedTuple\nclass Result(NamedTuple):\n    value: int\ndef fixture():\n    return Result(value=7)\n")
        entry = (entries or {}).get(source, source.stem.lower())
        program.body[-1].name = entry
        for child in calls.get(source.name, []):
            name = child.stem.lower()
            program.body.insert(1, ast.parse("from .{} import {} as call_{}".format(name, name, name)).body[0])
            program.body[-1].body.insert(0, ast.parse("call_{}()".format(name)).body[0])
        pane = [{"arg_name": "value", "direction": "output", "slot": 0,
                 "type": ["numeric", "NumInt32"]}]
        graph = {"sha256": digest, "module": entry,
                 "calls": [{"callee": str(p), "frame_scope": "enabled"} for p in calls.get(source.name, [])]}
        module = build_saved_graph_module(str(source), graph, program, pane, source_sha256=digest)
        replies[str(source)] = {"protocol": 1, "ok": True, "ir": module_to_dict(module),
                               "sources": {str(source): digest}}
    return replies


def graph_worker(provider, sources, calls, monkeypatch, *, failed=(), entries=None):
    replies = graph_replies(sources, calls, failed=failed, entries=entries)
    reply_file = provider.workspace.path / "fixture-replies.json"
    reply_file.write_text(json.dumps(replies), encoding="utf-8")
    code = """import json, sys
from pathlib import Path
values = json.loads(Path({reply_file!r}).read_text(encoding="utf-8"))
for _ in (sys.stdin if "--serve" in sys.argv else [None]):
    request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    value = values[request["vi_path"]]
    value["request_id"] = request["request_id"]
    print(json.dumps(value), flush=True)
""".format(reply_file=str(reply_file))
    command(provider, monkeypatch, code)


@pytest.mark.parametrize("case", ["partial", "cycle", "limit"])
def test_saved_graph_batch_blocks_incomplete_dependencies(owned, monkeypatch, case):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    provider, root, workspace = owned
    child = root.with_name("Child.vi")
    child.write_bytes(b"child")
    calls = {root.name: [child]}
    if case == "cycle":
        calls[child.name] = [root]
    graph_worker(provider, [root, child], calls, monkeypatch,
                 failed=[child.name] if case == "partial" else [])
    session = SavedGraphSession(provider, max_nodes=1 if case == "limit" else 512)
    batch = SavedGraphBatchConverter(session=session)
    result = batch.convert_paths([root])
    assert not result.converted and result.failed
    codes = {item.error_kind for item in result.items}
    expected = {"partial": {"UNSUPPORTED_NODE", "GRAPH_DEPENDENCY_FAILED"},
                "cycle": {"GRAPH_CYCLE_UNQUALIFIED"}, "limit": {"GRAPH_NODE_LIMIT"}}[case]
    assert codes == expected
    assert batch._application.last_outcome is not None
    assert all(not item.source_file for item in result.items)


def test_saved_graph_partial_tree_keeps_diagnostics_when_paged(owned, monkeypatch):
    provider, root, workspace = owned
    child = root.with_name("Child.vi")
    child.write_bytes(b"child")
    graph_worker(provider, [root, child], {root.name: [child]}, monkeypatch, failed=[child.name])
    registry, published = saved_workbench(provider, root, workspace)
    inspected = registry.execute("inspect_vi", {"vi_path": str(root)})
    assert inspected["ok"] and inspected["degraded"]
    assert inspected["logic_tree"]["logic_tree_stats"]["failed"] == 1
    page = registry.execute("read_vi_section", {"vi_path": str(root), "offset": 0})
    assert page["ok"] and page["degraded"] and page["diagnostics"][0]["code"] == "UNSUPPORTED_NODE"
    assert published[-1].status == "degraded"


@pytest.mark.parametrize("tool", ["inspect_vi", "read_vi_section"])
def test_frame_followup_uses_current_tree_reports(owned, monkeypatch, tool):
    from types import SimpleNamespace
    from lv_trans.agent.runtime import RuntimeCore
    from lv_trans.composition.agent_host import legacy_host_ports

    provider, root, workspace = owned
    frame, helper, failed = [root.with_name(name + ".vi") for name in ("Frame46", "CaseInput", "Missing")]
    for child in (frame, helper, failed):
        child.write_bytes(child.name.encode())
    graph_worker(provider, [root, frame, helper, failed], {root.name: [frame, failed], frame.name: [helper]},
                 monkeypatch, failed=[failed.name])
    registry, _ = saved_workbench(provider, root, workspace)
    host = legacy_host_ports(registry)
    result = host.executor.execute(tool, {"vi_path": str(root)})
    runtime = SimpleNamespace(host=host, profile=SimpleNamespace(max_input_chars=24000))

    def plan(question):
        return RuntimeCore._focused_saved_graph_plan(runtime, result, [], question)

    followup = plan("完善各帧的详细逻辑")
    jobs = {job.vi_path: job for job in followup.jobs}
    assert set(jobs) == {str(root), str(frame), str(helper)}
    assert jobs[str(frame)].child_paths == [str(helper)] and jobs[str(helper)].depth == 2
    assert json.loads(jobs[str(helper)].pseudo_code)["ir"]["vi_path"] == str(helper)
    assert followup.unavailable_count == 1
    limited = plan("只解析主 VI")
    assert limited is None or [job.vi_path for job in limited.jobs] == [str(root)]
    assert plan("查看原始框图") is None

    helper.write_bytes(b"changed")
    tree_path = result.get("logic_tree_file") or result["logic_tree"]["logic_tree_file"]
    tree = json.loads(Path(tree_path).read_bytes())
    Path(tree["nodes_by_path"][str(frame).lower()]["ir_artifact"]["path"]).write_text("tampered")
    rejected = plan("完善各帧的详细逻辑")
    assert [job.vi_path for job in rejected.jobs] == [str(root)]
    assert rejected.unavailable_count == 3


def test_saved_graph_batch_keeps_request_identity_when_callee_reports_failure(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession

    provider, root, workspace = owned
    child = root.with_name("Child.vi")
    graph_worker(provider, [root], {}, monkeypatch, failed=[root.name])
    reply_file = workspace.path / "fixture-replies.json"
    replies = json.loads(reply_file.read_text(encoding="utf-8"))
    replies[str(root)]["diagnostic"]["path"] = str(child)
    reply_file.write_text(json.dumps(replies), encoding="utf-8")

    batch = SavedGraphBatchConverter(session=SavedGraphSession(provider))
    result = batch.convert_paths([root])
    item, = result.items
    assert (item.vi_path, item.status, item.error_kind) == (str(root), "FAILED", "UNSUPPORTED_NODE")
    node = batch.tree.nodes_by_path[str(root).lower()]
    assert node.extraction_diagnostics[0]["path"] == str(child)


def test_saved_graph_workbench_permission_and_target_gates_remain(owned, monkeypatch):
    provider, source, workspace = owned
    registry, _ = saved_workbench(provider, source, workspace)
    registry.set_user_approved_paths([], [])
    registry.authorize_from_messages([{"role": "user", "content": 'Inspect "{}"'.format(source)}])
    with pytest.raises(PermissionError):
        registry.execute("inspect_vi", {"vi_path": str(source)})
    assert provider._process is None
    registry.set_user_approved_paths([str(source)], [])
    registry.authorize_from_messages([{"role": "user", "content": 'Convert to Python: "{}"'.format(source)}])
    with pytest.raises(PermissionError):
        registry.execute("convert_vi", {"vi_path": str(source), "target": "c"})
    assert provider._process is None


def test_saved_graph_batch_cancellation_reaps_worker(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    provider, source, _ = owned
    command(provider, monkeypatch, "import time;time.sleep(20)")
    batch = SavedGraphBatchConverter(session=SavedGraphSession(provider))
    timer = threading.Timer(0.25, batch._application.context.cancel)
    timer.start()
    try:
        result = batch.convert_paths([source])
    finally:
        timer.join()
    assert result.skipped == 1 and result.items[0].error_kind == "CANCELED"
    assert batch._application.last_outcome.targets[0].status == "cancelled"
    assert not provider.resource_observation().pending


def test_saved_graph_batch_timeout_blocks_caller_but_keeps_independent_vi(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    provider, root, _ = owned
    child, independent = root.with_name("Child.vi"), root.with_name("Independent.vi")
    child.write_bytes(b"child")
    independent.write_bytes(b"independent")
    graph_worker(provider, [root, child, independent], {root.name: [child]}, monkeypatch)
    original_command = provider._command
    def timed_command(request):
        if Path(json.loads(request.read_text(encoding="utf-8"))["vi_path"]) == child:
            return [sys.executable, "-I", "-B", "-c", "import time;time.sleep(20)"]
        return original_command(request)
    monkeypatch.setattr(provider, "_command", timed_command)
    provider.timeout_seconds = 1
    batch = SavedGraphBatchConverter(session=SavedGraphSession(provider))
    result = batch.convert_paths([root, independent])
    items = {Path(item.vi_path).name: item for item in result.items}
    assert items[child.name].error_kind == "GRAPH_TIMEOUT"
    assert items[root.name].error_kind == "GRAPH_DEPENDENCY_FAILED"
    assert items[independent.name].source_file
    assert result.failed == 2 and result.converted == 1
    assert not provider.resource_observation().pending


@pytest.mark.parametrize("experimental_budget", [False, True])
def test_saved_graph_deferred_factory_uses_real_workbench_run_owner(owned, monkeypatch, experimental_budget):
    from dataclasses import replace
    from lv_trans.saved_graph.saved_graph_workbench import SavedGraphWorkbenchRegistry
    from lv_trans.workbench.service import WorkbenchService
    from lv_trans.saved_graph.saved_graph_workbench import open_saved_graph_workbench
    from test_workbench_execution import FakeScheduler, _wait_until
    _, source, workspace = owned
    scheduler = FakeScheduler()
    created = []
    release = threading.Event()
    generate = SavedGraphSinglePipeline._attempt_generation

    def wait_for_progress(pipeline, *args, **kwargs):
        assert release.wait(timeout=10)
        return generate(pipeline, *args, **kwargs)

    monkeypatch.setattr(SavedGraphSinglePipeline, "_attempt_generation", wait_for_progress)
    def provider_factory(current_workspace):
        provider = SavedGraphProvider(python_executable=sys.executable, dependency_path=source.parent,
            workspace=current_workspace, allowed_roots=[source.parent], timeout_seconds=5)
        successful_worker(provider, source, monkeypatch)
        created.append(provider)
        return provider
    class Client:
        def agent_stream(self, messages, stop, registry, **callbacks):
            registry.authorize_from_messages(messages)
            registry.set_progress_callback(callbacks["on_tool"])
            arguments = {"vi_path": str(source), "target": "python"}
            callbacks["on_tool"]("start", "convert_vi", arguments)
            result = registry.execute("convert_vi", arguments)
            assert result["ok"], result
            callbacks["on_tool"]("done", "convert_vi", result)
            yield "Generated candidate; behavior not verified."
    options = dict(launch_session="saved-graph-engine", storage=workspace.storage,
                   client_factory=Client, scheduler_factory=lambda: scheduler)
    if experimental_budget:
        service = open_saved_graph_workbench(source.parent / "engine.db",
            provider_factory=provider_factory, **options)
        assert service.engine._finite_budget_profile.accounts.stage_attempt == 16416
    else:
        service = WorkbenchService.open(source.parent / "engine.db", **options,
            registry_factory=lambda: SavedGraphWorkbenchRegistry(storage=workspace.storage,
                provider_factory=provider_factory))
        assert service.engine._finite_budget_profile.accounts.stage_attempt == 26
    try:
        conversation = service.create_conversation()
        state = service.get_conversation_state(conversation.id)
        service.save_conversation_state(conversation.id, state.revision,
            replace(state, approved_vi_paths=(str(source),)))
        run = service.send_message(conversation.id, 'Convert to Python: "{}"'.format(source), idempotency_key="once")
        assert len(created) == 1
        assert workspace.storage.artifact_binding(created[0].workspace.path / "candidate.py", run.request_id)
        worker = scheduler.run_next_async()
        detail = lambda: service.get_run(conversation.id, run.request_id)
        try:
            assert _wait_until(lambda: "正在生成并检查代码，共 1 个 VI。" in detail().projection.get("progress", ()))
            assert detail().status == "running" and not detail().projection["text"]
        finally:
            release.set()
            worker.join(timeout=10)
        assert not worker.is_alive()
        assert service.runs.get_run(run.request_id).status == "completed"
        records = service.artifacts.list_for_run(run.request_id)
        assert any(record.kind == "code" for record in records), records
        assert all(record.request_id == run.request_id for record in records)
        events = service.get_run_events(conversation.id, run.request_id)
        assert any(event.type.value == "tool.completed" for event in events)
        notes = [event.payload["text"] for event in events if event.type.value == "assistant.progress"]
        assert notes == ["开始转换 · {} → Python".format(source.name), "正在读取 1 个根 VI 及其依赖。", "已处理 1 个 VI 的读取。",
                         "已整理调用树，1/1 个 VI 获得 IR。", "正在生成并检查代码，共 1 个 VI。",
                         "代码处理进度 1/1 个 VI。", "正在汇总转换结果并登记工件。", "转换处理已结束。"]
        assert service.list_messages(conversation.id)[-1].payload["progress"] == notes
        assert not created[0].resource_observation().pending
        assert workspace.storage.state(created[0].workspace.unit_id) == "retained"
    finally:
        service.close()


def test_saved_graph_default_batch_budget_sdk_and_checkpoint_revalidation(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    from lv_trans.batch.state import BatchStateStore
    provider, root, workspace = owned
    sources = [root] + [root.with_name("Child{}.vi".format(i)) for i in range(7)]
    for source in sources[1:]:
        source.write_bytes(source.name.encode())
    graph_worker(provider, sources, {root.name: sources[1:]}, monkeypatch)
    session = SavedGraphSession(provider)
    sdk_sizes = []
    generate = SavedGraphSinglePipeline._attempt_generation
    def observe_sdk(pipeline, work, sdk, subvis, target):
        sdk_sizes.append(len(sdk.converted_python))
        assert set(sdk.converted_python) == {str(Path(p).resolve()).lower() for p in work.module.callees}
        return generate(pipeline, work, sdk, subvis, target)
    monkeypatch.setattr(SavedGraphSinglePipeline, "_attempt_generation", observe_sdk)
    first = SavedGraphBatchConverter(session=session)
    result = first.convert_paths([root])
    assert result.converted == 8 and result.failed == 0
    assert len(first.sdk.converted_python) == len(first.sdk.subvi_signatures) == 8
    for item in result.items:
        key = str(Path(item.vi_path).resolve()).lower()
        assert first.sdk.converted_python[key] == Path(item.source_file).read_text(encoding="utf-8")
        signature = first.sdk.subvi_signatures[key]
        assert signature.returns[0].type_name == "I32"
        assert signature.returns[0].type_details
    second = SavedGraphBatchConverter(session=session, resume=True)
    resumed = second.convert_paths([root])
    assert resumed.validation_preflight["resume_revalidated"] == 8
    assert resumed.reused == 0 and resumed.converted == 8
    assert all(item.cache["generation_skipped"] is False for item in resumed.items)
    assert session.worker_requests == 8
    assert sdk_sizes.count(0) == 14 and sdk_sizes.count(7) == 2
    state = BatchStateStore(workspace.path).load(str(root.parent), "python", str(workspace.path))
    assert len(state.tasks) == 8 and all(t.producer == "saved_graph" for t in state.tasks.values())


@pytest.mark.parametrize("tamper", ["source", "checkpoint", "artifact", "outside"])
def test_saved_graph_resume_rebuilds_stale_or_untrusted_hints(owned, monkeypatch, tamper):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    provider, source, workspace = owned
    successful_worker(provider, source, monkeypatch)
    first = SavedGraphBatchConverter(session=SavedGraphSession(provider))
    result = first.convert_paths([source])
    generated = Path(result.items[0].source_file)
    expected = generated.read_bytes()
    path = workspace.path / "reports" / "saved_graph_checkpoint.json"
    payload = json.loads(path.read_text())
    record = payload["records"][str(source).lower()]
    if tamper == "source":
        source.write_bytes(b"changed source")
        successful_worker(provider, source, monkeypatch)
    elif tamper == "checkpoint":
        payload["schema"] = 999
    elif tamper == "artifact":
        generated.write_bytes(b"raise RuntimeError('untrusted')")
        record["source_sha256"] = hashlib.sha256(generated.read_bytes()).hexdigest()
    else:
        record["relative_source"] = str(source)
    path.write_text(json.dumps(payload), encoding="utf-8")
    second = SavedGraphBatchConverter(session=SavedGraphSession(provider), resume=True)
    rebuilt = second.convert_paths([source])
    assert rebuilt.converted == 1 and not rebuilt.failed
    assert rebuilt.validation_preflight["resume_revalidated"] == 0
    assert Path(rebuilt.items[0].source_file).read_bytes() == expected


@pytest.mark.parametrize("tamper", [None, "source", "code", "version", "extra_file"])
def test_persistent_sdk_is_shared_only_after_fresh_generation(owned, monkeypatch, tamper):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    provider, root, workspace = owned
    child = root.with_name("Child.vi")
    child.write_bytes(b"child")
    graph_worker(provider, [root, child], {root.name: [child]}, monkeypatch)
    first = SavedGraphBatchConverter(session=SavedGraphSession(provider), persistent_sdk=True)
    assert first.convert_paths([root]).converted == 2
    pointer = workspace.path / "reports/saved_graph_sdk.json"
    manifest = json.loads(pointer.read_text(encoding="utf-8"))
    directory = workspace.path / manifest["directory"]
    assert manifest["schema"] == 2 and len(manifest["files"]) == 2
    assert all(Path(name).suffix == ".py" for name in manifest["files"])
    if tamper == "source":
        child.write_bytes(b"changed child")
    elif tamper == "code":
        next((directory / "converted_python").glob("*.py")).write_text("forged", encoding="utf-8")
    elif tamper == "version":
        manifest["implementation"] = "old"
        pointer.write_text(json.dumps(manifest), encoding="utf-8")
    elif tamper == "extra_file":
        (directory / "extra.json").write_text("{}", encoding="utf-8")
    workspace.storage.finish(workspace.unit_id, retained=True)
    new = workspace.storage.begin("sdk-shared-" + uuid.uuid4().hex)
    other = SavedGraphProvider(python_executable=sys.executable, dependency_path=root.parent,
        workspace=new, allowed_roots=[root.parent], timeout_seconds=5)
    try:
        graph_worker(other, [root, child], {root.name: [child]}, monkeypatch)
        second = SavedGraphBatchConverter(session=SavedGraphSession(other), persistent_sdk=True)
        result = second.convert_paths([root])
        assert result.converted == 2 and not result.failed and result.reused == 0
        receipt = result.validation_preflight["shared_sdk"]
        assert receipt["status"] == "saved"
        if tamper is None:
            assert receipt["loaded"] == 2 and receipt["used"] == 1
        elif tamper == "source":
            assert receipt["used"] == 0
        else:
            assert receipt["loaded"] == 0 and receipt["used"] == 0
            assert receipt["diagnostics"][0]["code"] == "GRAPH_SHARED_SDK_REJECTED"
        assert all(str(new.path) in item.source_file for item in result.items)
    finally:
        workspace.storage.finish(new.unit_id, released=lambda: not other.resource_observation().pending)


def test_persistent_sdk_cancellation_at_atomic_commit_does_not_publish(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    from lv_trans.saved_graph import saved_graph_sdk
    provider, source, workspace = owned
    successful_worker(provider, source, monkeypatch)
    batch = SavedGraphBatchConverter(session=SavedGraphSession(provider), persistent_sdk=True)
    write = saved_graph_sdk.atomic_write_text
    def cancel_pointer(path, value, **options):
        batch._application.context.scope.cancel()
        return write(path, value, **options)
    monkeypatch.setattr(saved_graph_sdk, "atomic_write_text", cancel_pointer)
    result = batch.convert_paths([source])
    assert result.items[0].error_kind == "CANCELED" and result.converted == 0
    assert not batch.sdk.converted_python
    assert not (workspace.path / "reports/saved_graph_sdk.json").exists()


def test_current_model_read_is_scoped_and_never_copies_credentials(tmp_path, monkeypatch):
    import sqlite3
    from lv_trans.saved_graph import saved_graph_app
    from lv_trans.workbench.model_settings import canonical_fields, service_identity
    fields = canonical_fields({"provider": "Custom", "base_url": "https://fixture.invalid/v1",
                               "model": "fixture-model", "protocol": "openai"})
    record = {"id": "selected", "fields": fields, "credential_ref": "fixture-slot",
              "models": [{"wire_id": "fixture-model"}]}
    database = tmp_path / "workbench.db"
    with sqlite3.connect(str(database)) as connection:
        connection.execute("CREATE TABLE settings_metadata(scope TEXT, metadata_json TEXT)")
        connection.executemany("INSERT INTO settings_metadata VALUES (?,?)", [
            ("chat", json.dumps(fields)),
            ("chat-connections", json.dumps({"active_id": "selected", "items": [record]}))])
    before = database.read_bytes()
    reads = []
    def load_secret(store, identity):
        reads.append(identity)
        return "fixture-only-secret"
    monkeypatch.setattr(saved_graph_app.DpapiSecretStore, "load", load_secret)
    profile, secrets = saved_graph_app.current_model(tmp_path)
    assert reads == ["fixture-slot"] and profile == fields
    assert secrets.load(service_identity(fields)) == "fixture-only-secret"
    assert secrets.load("another-endpoint") is None
    assert database.read_bytes() == before and list(tmp_path.iterdir()) == [database]
    record["fields"] = dict(fields, base_url="https://changed.invalid/v1")
    with sqlite3.connect(str(database)) as connection:
        connection.execute("UPDATE settings_metadata SET metadata_json=? WHERE scope='chat-connections'",
            (json.dumps({"active_id": "selected", "items": [record]}),))
    with pytest.raises(ValueError, match="no longer matches"):
        saved_graph_app.current_model(tmp_path)
    assert reads == ["fixture-slot"]


def test_saved_graph_resume_new_workspace_and_partial_failure(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    provider, source, workspace = owned
    failed = source.with_name("Failed.vi")
    failed.write_bytes(b"retry me")
    graph_worker(provider, [source, failed], {}, monkeypatch, failed=[failed.name])
    first = SavedGraphBatchConverter(session=SavedGraphSession(provider))
    result = first.convert_paths([source, failed])
    assert result.converted == 1 and result.failed == 1
    new = workspace.storage.begin("saved-graph-resumed-request")
    try:
        other = SavedGraphProvider(python_executable=sys.executable, dependency_path=source.parent,
            workspace=new, allowed_roots=[source.parent], timeout_seconds=5)
        graph_worker(other, [source, failed], {}, monkeypatch)
        resumed = SavedGraphBatchConverter(session=SavedGraphSession(other), resume=True,
            resume_from=workspace.path)
        value = resumed.convert_paths([source, failed])
        assert value.converted == 2 and value.validation_preflight["resume_revalidated"] == 1
        assert all(str(new.path) in item.source_file for item in value.items)
        assert len(resumed.sdk.converted_python) == 2
    finally:
        workspace.storage.finish(new.unit_id, released=lambda: not other.resource_observation().pending)


def test_saved_graph_explicit_budget_remains_binding(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    from lv_trans.application.context import ExecutionContext, TaskLedger
    from lv_trans.contracts.budgets import BudgetPolicy
    provider, source, _ = owned
    successful_worker(provider, source, monkeypatch)
    converter = SavedGraphBatchConverter(session=SavedGraphSession(provider))
    context = ExecutionContext(TaskLedger("small-budget", policy=BudgetPolicy(
        identity="explicit-small", model_call=0, http_attempt=0, tool_call=1, stage_attempt=0, resource=0)))
    converter._application.bind_context(context)
    result = converter.convert_paths([source])
    assert result.failed and result.items[0].error_kind == "GRAPH_BUDGET_EXCEEDED"
    assert converter._application.context is context and provider._process is None


@pytest.mark.parametrize("ended", [False, True])
def test_saved_graph_sdk_commit_rejects_cancellation(owned, monkeypatch, ended):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    from lv_trans.sdk.library import SDKLibrary
    provider, source, _ = owned
    successful_worker(provider, source, monkeypatch)
    converter = SavedGraphBatchConverter(session=SavedGraphSession(provider))
    original = SDKLibrary.prepare_converted_vi
    def cancel_before_commit(sdk, *args, **kwargs):
        proposal = original(sdk, *args, **kwargs)
        if ended:
            converter._application.context.ledger.seal()
        else:
            converter._application.context.cancel()
        return proposal
    monkeypatch.setattr(SDKLibrary, "prepare_converted_vi", cancel_before_commit)
    result = converter.convert_paths([source])
    assert result.items[0].error_kind == ("GRAPH_TASK_ENDED" if ended else "CANCELED")
    assert result.failed == int(ended) and result.skipped == int(not ended)
    assert not converter.sdk.converted_python and not result.items[0].source_file


def test_saved_graph_new_batch_does_not_retain_stale_sdk(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    provider, source, _ = owned
    successful_worker(provider, source, monkeypatch)
    converter = SavedGraphBatchConverter(session=SavedGraphSession(provider), resume=True)
    assert converter.convert_paths([source]).converted == 1
    assert len(converter.sdk.converted_python) == 1
    source.write_bytes(b"source changed")
    result = converter.convert_paths([source])
    assert result.failed == 1 and result.items[0].error_kind == "SOURCE_CHANGED"
    assert not converter.sdk.converted_python


def test_saved_graph_derived_member_inherits_only_verified_archive_access(owned, monkeypatch):
    provider, root, workspace = owned
    archive = root.with_name("Library.llb")
    archive.write_bytes(b"synthetic archive")
    cache = workspace.path / "cache"
    cache.mkdir()
    member = cache / "Member.vi"
    member.write_bytes(b"synthetic exact member")
    provider.allowed_roots += (workspace.path,)
    graph_worker(provider, [root, member], {root.name: [member]}, monkeypatch)
    replies_path = workspace.path / "fixture-replies.json"
    replies = json.loads(replies_path.read_text())
    origin = {"archive": str(archive), "member": member.name,
              "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
              "sha256": hashlib.sha256(member.read_bytes()).hexdigest()}
    replies[str(root)]["derived_members"] = {str(member): origin}
    replies[str(root)]["sources"].update({str(archive): origin["archive_sha256"],
                                         str(member): origin["sha256"]})
    replies_path.write_text(json.dumps(replies), encoding="utf-8")
    registry, _ = saved_workbench(provider, root, workspace)
    registry.set_user_approved_paths([str(root)], [str(root.parent)])
    registry.authorize_from_messages([{"role": "user", "content": 'Inspect "{}"'.format(root)}])
    result = registry.execute("inspect_vi", {"vi_path": str(root)})
    assert result["ok"] and result["logic_tree"]["logic_tree_stats"]["succeeded"] == 2
    assert registry._validated_vi_path(member) == member
    assert str(archive) in registry.session.extract(ExtractionRequest(member)).diagnostics["sources"]
    unknown = cache / "Unrelated.vi"
    unknown.write_bytes(b"not a bound member")
    with pytest.raises(PermissionError):
        registry._validated_vi_path(unknown)
    archive.write_bytes(b"changed archive")
    with pytest.raises(ValueError, match="SOURCE_CHANGED"):
        registry._validated_vi_path(member)
    assert registry.session.extract(ExtractionRequest(member)).errors[0]["code"] == "SOURCE_CHANGED"


def test_saved_graph_invalid_member_hash_cannot_grant_cache_access(owned, monkeypatch):
    provider, source, workspace = owned
    graph_worker(provider, [source], {}, monkeypatch)
    replies_path = workspace.path / "fixture-replies.json"
    replies = json.loads(replies_path.read_text())
    replies[str(source)]["derived_members"] = {str(source): {
        "archive": str(source), "member": "../outside.vi", "sha256": "bad", "archive_sha256": "bad"}}
    replies_path.write_text(json.dumps(replies), encoding="utf-8")
    value = provider.extract(ExtractionRequest(source))
    assert not value.ok and value.errors[0]["code"] == "GRAPH_INVALID_REPLY"


@pytest.fixture
def owned(tmp_path):
    source = tmp_path / "Fixture.vi"
    source.write_bytes(b"explicit synthetic saved-file fixture")
    storage = ManagedStorage(tmp_path.parent / uuid.uuid4().hex[:8], maintenance_seconds=0)
    workspace = storage.begin("saved-graph-contract-test")
    provider = SavedGraphProvider(python_executable=sys.executable, dependency_path=tmp_path,
                                  workspace=workspace, allowed_roots=[tmp_path], timeout_seconds=5)
    try:
        yield provider, source, workspace
    finally:
        provider.request_cancel()
        assert not provider.resource_observation().pending
        storage.finish(workspace.unit_id, released=lambda: not provider.resource_observation().pending)
        storage.close()


def command(provider, monkeypatch, code):
    monkeypatch.setattr(provider, "_command", lambda request: [sys.executable, "-I", "-B", "-c", code, str(request)])


def fixture_reply(source):
    program = ast.parse('from typing import NamedTuple\nclass Result(NamedTuple):\n    value: int\ndef fixture():\n    return Result(value=7)\n')
    pane = [{"arg_name": "value", "direction": "output", "slot": 0,
             "type": ["numeric", "NumInt32"]}]
    module = build_saved_graph_module(str(source), {"sha256": hashlib.sha256(source.read_bytes()).hexdigest(), "module": "fixture", "calls": []},
                                     program, pane, source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    return {"protocol": 1, "ok": True, "ir": module_to_dict(module),
            "sources": {str(source): hashlib.sha256(source.read_bytes()).hexdigest()}}


def successful_worker(provider, source, monkeypatch):
    reply = fixture_reply(source)
    code = "import json,sys;from pathlib import Path;r=json.loads(Path(sys.argv[1]).read_text());v=" + repr(reply)
    command(provider, monkeypatch, code + ";v['request_id']=r['request_id'];print(json.dumps(v))")


@pytest.mark.parametrize("action,code", [("timeout", "GRAPH_TIMEOUT"), ("cancel", "CANCELED")])
def test_host_parser_pending_until_actual_thread_and_staging_release(tmp_path, monkeypatch, action, code):
    from lv_trans._vendor.lvkit import staging
    from lv_trans.common.output import write_output_bytes
    from lv_trans.composition.saved_graph import create_provider
    from lv_trans.saved_graph import inprocess_provider
    from lv_trans.saved_graph.direct_graph_frontend import _BUILD_LOCK

    source = tmp_path / "Fixture.vi"
    source.write_bytes(b"saved source")
    storage = ManagedStorage(tmp_path / "runtime", maintenance_seconds=0)
    workspace = storage.begin("interrupted")
    provider = create_provider(workspace, source_roots=[source],
                               config={"timeout_seconds": 0.4 if action == "timeout" else 10})
    peer_workspace = storage.begin("waiting")
    peer = create_provider(peer_workspace, source_roots=[source], config={"timeout_seconds": 0.2})
    entered = threading.Event()
    release = threading.Event()
    accepted = []
    returned = []
    reached_parser = []

    def parse(payload, connectors, *, checkpoint):
        from lv_trans.saved_graph.direct_graph_frontend import DirectGraphFrontend

        cache = Path(payload["cache"])
        if cache.parent == peer_workspace.path:
            frontend = DirectGraphFrontend.__new__(DirectGraphFrontend)
            frontend.checkpoint = checkpoint
            with frontend._build_ownership():
                reached_parser.append(True)
            return {}
        with _BUILD_LOCK:
            write_output_bytes(staging.work_dir(cache) / "parser.tmp", b"owned")
            entered.set()
            assert release.wait(8)
        return {}

    monkeypatch.setattr(inprocess_provider, "read_saved_graph", parse)
    monkeypatch.setattr(provider, "_accept", lambda *args: accepted.append(args))
    caller = threading.Thread(target=lambda: returned.append(provider.extract(ExtractionRequest(source))))
    try:
        caller.start()
        assert entered.wait(3)
        if action == "cancel":
            provider.request_cancel()
        caller.join(3)
        assert not caller.is_alive()
        assert returned[0].errors[0]["code"] == code
        assert returned[0].diagnostics["worker"]["pending"]
        assert provider.resource_observation().pending
        if action == "timeout":
            assert provider.extract(ExtractionRequest(source)).errors[0]["code"] == "GRAPH_OWNER_PENDING"
        assert peer.extract(ExtractionRequest(source)).errors[0]["code"] == "GRAPH_TIMEOUT"
        peer._thread.join(3)
        assert not peer.resource_observation().pending and not reached_parser
        storage.finish(workspace.unit_id, discard=True, released=lambda: not provider.resource_observation().pending)
        storage.collect()
        assert workspace.path.exists()
        assert list((workspace.path / "cache").rglob("parser.tmp"))
        release.set()
        provider._thread.join(3)
        assert not provider.resource_observation().pending and not accepted
        assert workspace.path / "cache" not in staging._runs
        storage.collect()
        assert not workspace.path.exists()
    finally:
        release.set()
        caller.join(3)
        for owner in (provider, peer):
            if owner._thread is not None:
                owner._thread.join(3)
            storage.finish(owner.workspace.unit_id, discard=True, released=lambda owner=owner: not owner.resource_observation().pending)
        storage.close()


def test_host_tree_finishes_each_read_before_starting_sibling_deadlines(tmp_path, monkeypatch):
    from lv_trans.composition.saved_graph import conversion_session
    from lv_trans.saved_graph import inprocess_provider

    root, left, right = (tmp_path / name for name in ("Main.vi", "Left.vi", "Right.vi"))
    for path in (root, left, right):
        path.write_bytes(path.name.encode("ascii"))
    replies = graph_replies([root, left, right], {root.name: [left, right]})
    events = []

    def parse(payload, connectors, *, checkpoint):
        path = payload["vi_path"]
        events.append(("start", Path(path).name))
        return dict(replies[path], request_id=payload["request_id"])

    monkeypatch.setattr(inprocess_provider, "read_saved_graph", parse)
    with conversion_session(tmp_path / "run", source_roots=[tmp_path], config={}) as session:
        # Separate lanes would start deadlines while siblings wait for the shared rule hooks.
        monkeypatch.setattr(session.provider, "fork", lambda ws: pytest.fail("unexpected sibling reader"))
        _, tree, _ = session.walk([root], on_node=lambda path, ok, count: events.append(("done", path.name)))
        assert tree.succeeded == tree.total == 3
        assert not tree.truncated_reason
        assert events[:2] == [("start", root.name), ("done", root.name)]
        started = events[::2]
        assert sorted(name for _, name in started) == sorted([root.name, left.name, right.name])
        assert events == [(phase, name) for _, name in started for phase in ("start", "done")]


def test_host_releases_only_xml_after_each_read_and_charges_its_peak(tmp_path, monkeypatch):
    from lv_trans._vendor.lvkit.cache_paths import request_cache
    from lv_trans._vendor.lvkit.extractor import _cache_target
    from lv_trans.composition.saved_graph import create_provider
    from lv_trans.saved_graph import inprocess_provider
    from lv_trans.workbench.storage import StoragePolicy

    source = tmp_path / "Repeated.vi"
    source.write_bytes(b"saved fixture")
    store = ManagedStorage(tmp_path / "store", policy=StoragePolicy(workspace_max_files=10),
                           maintenance_seconds=0)
    workspace = store.begin("read-xml")
    provider = create_provider(workspace, source_roots=[source], config={})
    slots = []
    file_count = 6

    def parse(payload, connectors, *, checkpoint):
        cache = Path(payload["cache"])
        with request_cache(cache):
            slot = _cache_target(source)
            slot.mkdir(parents=True)
            slots.append(slot)
            for index in range(file_count):
                (slot / str(index)).write_bytes(b"xml")
            return dict(fixture_reply(source), request_id=payload["request_id"])

    monkeypatch.setattr(inprocess_provider, "read_saved_graph", parse)
    member = workspace.path / "cache" / "llb" / "member.vi"
    member.parent.mkdir(parents=True)
    member.write_bytes(b"derived dependency")
    try:
        for _ in range(3):
            assert provider.extract(ExtractionRequest(source)).ok
            assert not slots[-1].exists()
            assert member.read_bytes() == b"derived dependency"
        file_count = 12
        result = provider.extract(ExtractionRequest(source))
        assert result.errors[0]["code"] == "GRAPH_STORAGE_FAILED"
        assert "本轮工作区文件数" in result.errors[0]["message"]
        assert not slots[-1].exists()
        assert member.is_file()
    finally:
        store.finish(workspace.unit_id)
        store.close()


def test_host_parser_uses_request_local_cache_and_connector_state(owned, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from lv_trans.composition.saved_graph import create_provider
    from lv_trans.saved_graph import inprocess_provider

    _, source, workspace = owned
    monkeypatch.setenv("LVKIT_PYTHON", str(source.parent / "missing.exe"))
    providers = (create_provider(workspace, source_roots=[source], config={}),
                 create_provider(workspace.storage.begin("parallel-host"), source_roots=[source], config={}))
    barrier = threading.Barrier(2)
    seen = []

    def parse(payload, connectors, *, checkpoint):
        barrier.wait(3)
        checkpoint()
        seen.append((Path(payload["cache"]), connectors))
        reply = fixture_reply(source)
        reply["request_id"] = payload["request_id"]
        return reply

    def forbidden(*args, **kwargs):
        raise AssertionError("The default parser must not launch an interpreter")

    from lv_trans.saved_graph.saved_graph_cache import SavedSources
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    assert SavedSources(SavedGraphSession(providers[0], persistent_sources=True)).key

    monkeypatch.setattr(inprocess_provider, "read_saved_graph", parse)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    try:
        with ThreadPoolExecutor(2) as pool:
            requests = [pool.submit(provider.extract, ExtractionRequest(source)) for provider in providers]
            assert all(request.result(timeout=8).ok for request in requests)
        assert {path for path, _ in seen} == {owner.workspace.path / "cache" for owner in providers}
        assert seen[0][1] is not seen[1][1]
        assert all(not owner.resource_observation().pending for owner in providers)
    finally:
        other = providers[1]
        workspace.storage.finish(other.workspace.unit_id, discard=True, released=lambda: not other.resource_observation().pending)

@pytest.mark.parametrize("code,expected", [
    ("print('not json')", "GRAPH_INVALID_REPLY"),
    ("print('[]')", "GRAPH_INVALID_REPLY"),
    ("import sys;sys.exit(7)", "GRAPH_WORKER_EXIT"),
    ("print('x'*100000)", "GRAPH_RESPONSE_LIMIT"),
    ("import time;time.sleep(20)", "GRAPH_TIMEOUT"),
])
def test_owned_worker_failure_is_bounded_and_released(owned, monkeypatch, code, expected):
    provider, source, _ = owned
    provider.timeout_seconds = 0.5 if expected == "GRAPH_TIMEOUT" else 10
    provider.max_response_bytes = 1024
    command(provider, monkeypatch, code)
    result = provider.extract(ExtractionRequest(source))
    assert not result.ok and result.errors[0]["code"] == expected
    assert not result.fallback_used and result.ir is None
    assert not result.diagnostics["worker"]["pending"]
    assert provider._process.poll() is not None


@pytest.mark.parametrize("persistent", [False, True])
def test_cancel_reaps_owned_process_and_refuses_reuse(owned, monkeypatch, persistent):
    provider, source, _ = owned
    if persistent:
        provider.open_reader()
    command(provider, monkeypatch, "import time;time.sleep(20)")
    results = []
    thread = threading.Thread(target=lambda: results.append(provider.extract(ExtractionRequest(source))))
    thread.start()
    deadline = time.monotonic() + 3
    while provider._process is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert provider._process is not None
    provider.request_cancel()
    thread.join(4)
    assert not thread.is_alive()
    assert results[0].errors[0]["code"] == "CANCELED"
    assert provider.extract(ExtractionRequest(source)).errors[0]["code"] == "CANCELED"


def test_typed_ir_uses_existing_single_consumer_without_advisor(owned, monkeypatch):
    provider, source, workspace = owned
    successful_worker(provider, source, monkeypatch)
    pipeline = SavedGraphSinglePipeline(provider=provider, workspace=workspace)
    result = pipeline.run_target(source, TargetLanguage.PYTHON)
    assert result.errors == []
    assert result.validation["syntax_ok"]
    assert result.validation["artifacts"]["python"]["behavior"] == "not_verified"
    assert result.validation["extraction"]["provider"] == "lvkit_saved_graph"
    namespace = {}
    exec(Path(result.source_file).read_text(encoding="utf-8"), namespace)
    assert namespace["Fixture"]() == 7
    assert pipeline._application.last_outcome is not None
    assert not provider.resource_observation().pending


def test_distinct_saved_entries_with_same_public_c_name_cannot_overwrite(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession

    provider, first, workspace = owned
    second = first.parent / "other" / first.name
    second.parent.mkdir()
    second.write_bytes(b"other")
    graph_worker(provider, [first, second], {}, monkeypatch, entries={first: "member_one", second: "member_two"})
    batch = SavedGraphBatchConverter(session=SavedGraphSession(provider))
    result = batch.convert_paths([first, second], TargetLanguage.C)
    assert len(result.items) == 2
    assert all(item.error_kind == "GRAPH_C_SYMBOL_COLLISION" and not item.source_file for item in result.items)


def test_saved_graph_c_batch_delivers_native_artifact(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_checkpoint import SavedGraphCheckpoint
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    from test_c_typed_runtime import compile_and_run
    provider, source, workspace = owned
    successful_worker(provider, source, monkeypatch)
    converter = SavedGraphBatchConverter(session=SavedGraphSession(provider))
    result = converter.convert_paths([source], TargetLanguage.C)
    assert result.failed == 0, result.to_dict()
    item, = result.items
    assert item.artifact["abi"] == "saved-graph-value-c-v1"
    assert item.artifact["behavior"] == "not_verified"
    assert item.source_file.endswith(".c")
    c_checkpoint = SavedGraphCheckpoint(workspace, source.parent, target="c")
    c_checkpoint.load()
    assert len(c_checkpoint.previous) == 1 and not c_checkpoint.diagnostics
    python_checkpoint = SavedGraphCheckpoint(workspace, source.parent, target="python")
    python_checkpoint.load()
    assert not python_checkpoint.previous
    assert python_checkpoint.diagnostics == ["checkpoint_schema_mismatch"]
    files = {Path(p).name: Path(p).read_text(encoding="utf-8") for p in item.artifact["files"]}
    compile_and_run('''#include "Fixture.h"
int main(void) {
    sg_ctx c; sg_init(&c); sg_value *result=Fixture(&c, 0, NULL);
    int failed=c.status || !result || result->length!=1 || sg_i(result->items[0])!=7;
    sg_dispose(&c); return failed;
}
''', files)


def test_late_acceptance_is_rejected(owned, monkeypatch):
    provider, source, _ = owned
    successful_worker(provider, source, monkeypatch)
    accept = provider._accept
    def late(*args):
        result = accept(*args)
        provider.request_cancel()
        return result
    monkeypatch.setattr(provider, "_accept", late)
    assert provider.extract(ExtractionRequest(source)).errors[0]["code"] == "CANCELED"


def test_source_mutation_before_acceptance_is_not_success(owned, monkeypatch):
    provider, source, _ = owned
    successful_worker(provider, source, monkeypatch)
    accept = provider._accept
    def changed(*args):
        source.write_bytes(b"changed")
        return accept(*args)
    monkeypatch.setattr(provider, "_accept", changed)
    assert provider.extract(ExtractionRequest(source)).errors[0]["code"] == "SOURCE_CHANGED"


def test_preflight_refuses_missing_file_and_unqualified_options(owned):
    provider, source, _ = owned
    assert provider.extract(ExtractionRequest(source.with_name("Missing.vi"))).errors[0]["code"] == "VI_NOT_FOUND"
    assert provider.extract(ExtractionRequest(source, need_pic=True)).errors[0]["code"] == "GRAPH_OPTIONS_UNSUPPORTED"
    assert provider._process is None


@pytest.mark.parametrize("cancel", [False, True])
def test_consumer_projects_timeout_and_cancellation(owned, monkeypatch, cancel):
    provider, source, workspace = owned
    provider.timeout_seconds = 0.5
    command(provider, monkeypatch, "import time;time.sleep(20)")
    pipeline = SavedGraphSinglePipeline(provider=provider, workspace=workspace)
    timer = threading.Timer(0.2, provider.request_cancel) if cancel else None
    if timer:
        timer.start()
    try:
        result = pipeline.run_target(source, TargetLanguage.PYTHON)
    finally:
        if timer:
            timer.join()
    expected = "CANCELED" if cancel else "GRAPH_TIMEOUT"
    outcome = pipeline._application.last_outcome
    assert outcome.targets[0].status == ("cancelled" if cancel else "failed")
    assert outcome.diagnostics[0].code == expected
    assert outcome.diagnostics[0].resource_health == "healthy"
    assert not result.source_file and not outcome.candidates


def test_application_scope_cancellation_rejects_late_owner_result(owned, monkeypatch):
    provider, source, workspace = owned
    command(provider, monkeypatch, "import time;time.sleep(20)")
    pipeline = SavedGraphSinglePipeline(provider=provider, workspace=workspace)
    timer = threading.Timer(0.2, pipeline._application.context.scope.cancel)
    timer.start()
    try:
        result = pipeline.run_target(source, TargetLanguage.PYTHON)
    finally:
        timer.join()
    assert not result.source_file
    assert pipeline._application.last_outcome.targets[0].status == "cancelled"
    assert not provider.resource_observation().pending


def test_consumer_generation_failure_remains_structured(owned, monkeypatch):
    provider, source, workspace = owned
    successful_worker(provider, source, monkeypatch)
    pipeline = SavedGraphSinglePipeline(provider=provider, workspace=workspace)
    def reject(work):
        raise ValueError("unsupported contract fixture")
    monkeypatch.setattr(pipeline, "_generate_single_artifacts", reject)
    result = pipeline.run_target(source, TargetLanguage.PYTHON)
    assert result.validation["diagnostics"][0]["cause"] == "ValueError"
    assert pipeline._application.last_outcome.diagnostics[0].code == "GRAPH_CONSUMER_FAILED"
    assert pipeline._application.last_outcome.targets[0].status == "failed"
    assert not result.source_file


def test_graph_failure_preserves_node_and_saved_path(owned, monkeypatch):
    provider, source, _ = owned
    code = ("import json,sys;from pathlib import Path;r=json.loads(Path(sys.argv[1]).read_text());"
            "print(json.dumps(dict(protocol=1,request_id=r['request_id'],ok=False,"
            "diagnostic=dict(code='GRAPH_LOWERING_FAILED',path=r['vi_path'],node='783',detail='unknown conversion',"
            "execution_intent=dict(kind='numeric_primitive',vi=r['vi_path'],node='783',input='x',output='y',formula='exp(x)')))))")
    command(provider, monkeypatch, code)
    result = provider.extract(ExtractionRequest(source))
    assert result.errors[0]["node"] == "783"
    assert result.errors[0]["path"] == str(source)
    assert result.errors[0]["code"] == "GRAPH_LOWERING_FAILED"
    assert result.errors[0]["execution_intent"]["formula"] == "exp(x)"
    from lv_trans.agent.runtime import RuntimeCore
    notice = RuntimeCore._inspection_failure_notice([{"diagnostics": result.errors, "errors": ["GRAPH_LOWERING_FAILED"]}])
    assert "节点 783" in notice and "从端子 x 取 x，计算 exp(x)，写入端子 y" in notice
    intent = result.errors[0]["execution_intent"]
    intent.update(operation="exp", ports=[{"terminal": "x", "type": "[CDB]"}, {"terminal": "y", "type": "[CDB]"}])
    notice = RuntimeCore._inspection_failure_notice([{"diagnostics": result.errors}])
    assert "[CDB] → [CDB]" in notice and "exp(a)·(cos(b)+i·sin(b))" in notice


def test_completed_owner_can_serve_next_independent_request(owned, monkeypatch):
    provider, source, _ = owned
    successful_worker(provider, source, monkeypatch)
    first = provider.extract(ExtractionRequest(source))
    second = provider.extract(ExtractionRequest(source))
    assert first.ok and second.ok
    assert first.diagnostics["worker"]["request_id"] != second.diagnostics["worker"]["request_id"]
    assert first.ir == second.ir


def test_owned_storage_failure_never_grants_success(owned, monkeypatch):
    provider, source, workspace = owned
    successful_worker(provider, source, monkeypatch)
    original = workspace.checkpoint
    calls = []
    def fail_final():
        calls.append(1)
        if len(calls) > 1:
            raise OSError("quota fixture")
        original()
    monkeypatch.setattr(workspace, "checkpoint", fail_final)
    result = provider.extract(ExtractionRequest(source))
    assert not result.ok and result.errors[0]["code"] == "GRAPH_STORAGE_FAILED"
    assert not result.diagnostics["worker"]["pending"]


def test_transient_worker_staging_rename_is_reconciled_after_exit(owned, monkeypatch):
    provider, source, workspace = owned
    successful_worker(provider, source, monkeypatch)
    previous_command = provider._command
    def slow(request):
        arguments = previous_command(request)
        arguments[-2] = "import time;time.sleep(1.3);" + arguments[-2]
        return arguments
    monkeypatch.setattr(provider, "_command", slow)
    original = workspace.checkpoint
    calls = []
    def rename_race():
        calls.append(1)
        if len(calls) == 2:
            raise FileNotFoundError("worker moved its staging file during inventory")
        original()
    monkeypatch.setattr(workspace, "checkpoint", rename_race)
    result = provider.extract(ExtractionRequest(source))
    assert result.ok and len(calls) >= 3
    assert not result.diagnostics["worker"]["pending"]


@pytest.mark.parametrize("mode", ["transient", "persistent", "cancel"])
def test_checkpoint_sharing_failure_is_bounded_and_preserves_cancellation(owned, monkeypatch, mode):
    from lv_trans.batch.state import BatchStateStore
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession

    provider, source, workspace = owned
    successful_worker(provider, source, monkeypatch)
    converter = SavedGraphBatchConverter(session=SavedGraphSession(provider), resume=True)
    original = BatchStateStore.save
    attempts = []

    def sharing_failure(store, state):
        attempts.append(1)
        if mode == "persistent" or len(attempts) == 1:
            if mode == "cancel":
                converter._application.context.scope.cancel()
            error = PermissionError("checkpoint sharing violation fixture")
            error.winerror = 32
            raise error
        return original(store, state)

    monkeypatch.setattr(BatchStateStore, "save", sharing_failure)
    result = converter.convert_paths([source])
    checkpoint = workspace.path / "reports" / "saved_graph_checkpoint.json"
    if mode == "transient":
        assert len(attempts) == 2 and result.converted == 1
        assert len(json.loads(checkpoint.read_text(encoding="utf-8"))["records"]) == 1
    else:
        assert len(attempts) == (5 if mode == "persistent" else 1)
        assert result.converted == 0 and not result.items[0].source_file
        assert result.items[0].error_kind == ("GRAPH_CHECKPOINT_WRITE_FAILED" if mode == "persistent" else "CANCELED")
        assert not checkpoint.exists()
        assert not converter.sdk.converted_python
        if mode == "persistent":
            assert not result.agent_report_file
            outcome = converter._application.last_outcome
            assert outcome.targets[0].status == "failed"
            assert outcome.diagnostics[0].code == "GRAPH_CHECKPOINT_WRITE_FAILED"
    assert not provider.resource_observation().pending


def test_staging_release_does_not_wait_for_another_claim(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from lv_trans._vendor.lvkit import staging

    old_cache = tmp_path / "old"
    new_cache = tmp_path / "new"
    old_dir = staging.work_dir(old_cache)
    claiming = threading.Event()
    allow_write = threading.Event()
    claims = []
    original = staging._claim_run

    def delayed_write(cache):
        claims.append(cache)
        claiming.set()
        assert allow_write.wait(10)
        return original(cache)

    monkeypatch.setattr(staging, "_claim_run", delayed_write)
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(staging.work_dir, new_cache)
            try:
                assert claiming.wait(5)
                second = pool.submit(staging.work_dir, new_cache)
                pool.submit(staging.release_cache, old_cache).result(timeout=3)
                assert not old_dir.exists()
            finally:
                allow_write.set()
            left, right = first.result(), second.result()
            assert left.parent == right.parent and left != right
            assert left.is_dir() and right.is_dir() and claims == [new_cache]
    finally:
        staging.release_cache(new_cache)
        staging.release_cache(old_cache)


def test_timeout_releases_previous_worker_before_new_request(owned, monkeypatch):
    provider, source, _ = owned
    provider.timeout_seconds = 0.05
    command(provider, monkeypatch, "import time;time.sleep(20)")
    assert provider.extract(ExtractionRequest(source)).errors[0]["code"] == "GRAPH_TIMEOUT"
    previous = provider._process
    assert previous.poll() is not None
    provider.timeout_seconds = 10
    successful_worker(provider, source, monkeypatch)
    assert provider.extract(ExtractionRequest(source)).ok
    assert provider._process is not previous


@pytest.mark.parametrize("entry", ["single", "batch"])
@pytest.mark.parametrize("target_name", ["python", "c"])
def test_public_default_pipeline_uses_saved_graph_without_advisor(owned, monkeypatch, entry, target_name):
    from contextlib import contextmanager
    from lv_trans.composition import saved_graph
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    from lv_trans.contracts.targets import TargetLanguage
    from lv_trans.pipeline import single_vi
    from lv_trans.batch import orchestrator
    provider, source, workspace = owned
    successful_worker(provider, source, monkeypatch)
    def forbidden(*args, **kwargs):
        raise AssertionError("Default conversion must not construct Advisor")
    monkeypatch.setattr(single_vi, "LvTransAgent", forbidden)
    monkeypatch.setattr(orchestrator, "LvTransAgent", forbidden)
    @contextmanager
    def session(*args, **kwargs):
        yield SavedGraphSession(provider)
    monkeypatch.setattr(saved_graph, "conversion_session", session)
    target = TargetLanguage(target_name)
    if entry == "single":
        converter = single_vi.SingleVIPipeline(output_dir=workspace.path, use_ai=False)
        result = converter.run_target(source, target, export_ir=False)
        assert not result.errors and result.source_file
        assert not list((workspace.path / "ir").glob("*.json"))
        assert result.validation["extraction"]["provider"] == "lvkit_saved_graph"
    else:
        converter = orchestrator.BatchConverter(use_ai=False)
        result = converter.convert_folder(source.parent, target, workspace.path)
        assert result.converted == 1 and result.failed == 0
    assert converter._application.last_outcome is not None


def test_frozen_worker_uses_packaged_source_archive(owned, tmp_path, monkeypatch):
    from lv_trans.saved_graph import saved_graph_provider
    provider, source, workspace = owned
    monkeypatch.setattr(saved_graph_provider.sys, "frozen", True, raising=False)
    monkeypatch.setattr(saved_graph_provider.sys, "_MEIPASS", str(tmp_path), raising=False)
    with pytest.raises(ValueError, match="GRAPH_WORKER_SOURCE_MISSING"):
        provider._command(workspace.path / "request.json")
    archive = tmp_path / "lv_trans_worker_sources.zip"
    archive.write_bytes(b"source archive fixture")
    assert str(archive) in provider._command(workspace.path / "request.json")


def test_parallel_workbench_cache_revalidates_sources_dependencies_and_targets(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_batch import SavedGraphBatchConverter
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession

    original, root, workspace = owned
    store = workspace.storage
    left, right = root.with_name("Left.vi"), root.with_name("Right.vi")
    left.write_bytes(b"left")
    right.write_bytes(b"right")
    calls = {root.name: [left, right]}
    serial_fork = SavedGraphProvider.fork

    def fork(self, child_workspace):
        child = serial_fork(self, child_workspace)
        graph_worker(child, [root, left, right], calls, monkeypatch)
        return child

    monkeypatch.setattr(SavedGraphProvider, "fork", fork)

    def convert(target):
        unit = store.begin("parallel-cache-regression")
        provider = serial_fork(original, unit)
        graph_worker(provider, [root, left, right], calls, monkeypatch)
        session = SavedGraphSession(provider, parse_workers=3, persistent_sources=True)
        progress = []
        converter = SavedGraphBatchConverter(session=session, convert_workers=3, persistent_emission=True,
                                             progress=lambda *event: progress.append(event))
        result = converter.convert_paths([root], target)
        assert result.failed == result.skipped == 0 and len(result.items) == 3
        assert [event for event in progress if event[0] == "graph_read"] == [
            ("graph_read", count, 0) for count in range(1, 4)]
        assert [event for event in progress if event[0] == "graph_emit"] == [
            ("graph_emit", count, 3) for count in range(4)]
        assert not session.resource_observation().pending
        store.finish(unit.unit_id, retained=True)
        for _ in range(20):
            if not store.collect()["pending"]:
                break
        else:
            pytest.fail("Released parser shards did not drain")
        return result.validation_preflight["saved_graph_cache"], unit

    cold, _ = convert(TargetLanguage.PYTHON)
    warm, _ = convert(TargetLanguage.PYTHON)
    assert (cold["source_hits"], cold["emission_hits"]) == (0, 0)
    assert (warm["source_hits"], warm["emission_hits"]) == (3, 3)
    left.write_bytes(b"left changed")
    incremental, _ = convert(TargetLanguage.PYTHON)
    assert (incremental["source_hits"], incremental["emission_hits"]) == (2, 1)
    first_c, c_unit = convert(TargetLanguage.C)
    assert (first_c["source_hits"], first_c["emission_hits"]) == (3, 0)
    pointer = c_unit.path / "reports/saved_graph_emission_c.json"
    # A corrupt local file must not acquire producer trust from its own metadata.
    pointer.write_bytes(pointer.read_bytes() + b" ")
    rebuilt, _ = convert(TargetLanguage.C)
    assert (rebuilt["source_hits"], rebuilt["emission_hits"]) == (3, 0)
    assert rebuilt["diagnostics"] == ["GRAPH_EMISSION_CACHE_REJECTED"]


def test_model_logic_cache_across_requests_and_source_revisions(owned, monkeypatch):
    from lv_trans.agent import report_pages
    from lv_trans.agent.subtask_contracts import SubVIAnalysisJob
    from lv_trans.composition.agent_host import legacy_host_ports

    original, source, first = owned
    storage = first.storage
    renders = []
    render = report_pages.analysis_logic

    def counted(*args):
        renders.append(args[0])
        return render(*args)

    monkeypatch.setattr(report_pages, "analysis_logic", counted)
    def inspect():
        unit = storage.begin("model-logic-regression")
        provider = original.fork(unit)
        successful_worker(provider, source, monkeypatch)
        registry, _ = saved_workbench(provider, source, unit)
        registry._saved_cache = registry.session.persistent_sources = True
        host = legacy_host_ports(registry)
        result = host.executor.execute("inspect_vi", {"vi_path": str(source)})
        assert result["ok"]
        job = SubVIAnalysisJob(str(source), host.materials.read(str(source)).pseudo)
        view = host.materials.logic_view(job)
        assert "连接板原文对照" in view[1] and "直接调用的 VI" in view[1]
        storage.finish(unit.unit_id)
        return unit

    cold = inspect()
    inspect()
    assert len(renders) == 1
    next((cold.path / "reports").glob("logic-*.json")).write_bytes(b"changed")
    inspect()
    assert len(renders) == 2
    source.write_bytes(b"new source")
    inspect()
    assert len(renders) == 3


def test_source_cache_retains_earlier_roots_and_shared_children(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession

    provider, first, workspace = owned
    last, child = first.with_name("Last.vi"), first.with_name("Shared.vi")
    last.write_bytes(b"last")
    child.write_bytes(b"shared")
    sources = [first, last, child]
    calls = {first.name: [child], last.name: [child]}
    graph_worker(provider, sources, calls, monkeypatch)
    # Evict memory entries so the second closure borrows its shared child from disk.
    session = SavedGraphSession(provider, persistent_sources=True, max_cache_bytes=1)
    assert session.walk([first])[1].succeeded == 2
    assert session.walk([last])[1].succeeded == 2
    assert (session.worker_requests, session.persisted_hits) == (3, 1)
    workspace.storage.finish(workspace.unit_id, retained=True)

    unit = workspace.storage.begin("multi-root-cache")
    try:
        fresh = provider.fork(unit)
        graph_worker(fresh, sources, calls, monkeypatch)
        session = SavedGraphSession(fresh, persistent_sources=True)
        assert session.walk([first, last])[1].succeeded == 3
        assert (session.worker_requests, session.persisted_hits) == (0, 3)
    finally:
        workspace.storage.finish(unit.unit_id)


def test_connector_xml_slots_are_bounded_one_shot_and_encoding_specific(tmp_path):
    from lv_trans._vendor.lvkit.cache_paths import ConnectorXmlCache

    pool = ConnectorXmlCache(max_bytes=6, max_slots=2)
    source = tmp_path / "source"
    source.mkdir()
    (source / "vi.meta.json").write_bytes(b"m")
    (source / "vi.bin").write_bytes(b"xx")
    for key in ("old", "other", "new"):
        pool.remember(source, (key, "utf-8"))
    output = tmp_path / "restored"
    for key in (("old", "utf-8"), ("new", "cp936")):
        pool.restore(output, key, "vi.meta.json")
        assert not output.exists()
    pool.restore(output, ("new", "utf-8"), "vi.meta.json")
    assert (output / "vi.bin").read_bytes() == b"xx"
    assert (output / "vi.meta.json").read_bytes() == b"m"
    pool.restore(tmp_path / "again", ("new", "utf-8"), "vi.meta.json")
    assert not (tmp_path / "again").exists()
    (source / "vi.bin").write_bytes(b"xxxxxx")
    pool.remember(source, ("large", "utf-8"))
    assert pool.size == 3 and len(pool.entries) == 1


def test_xml_cdata_fast_path_preserves_all_control_characters():
    from lv_trans._vendor.pylabview import LVxml

    for ch in [chr(i) for i in range(128)] + ["中", chr(0x1f600)]:
        text = "a<&" + ch + "]]>b"
        if ord(ch) < 32 and ch not in ("\n", "\t"):
            expected = "<![CDATA[" + LVxml.escape_cdata_control_chars(text) + "]]>"
        else:
            expected = LVxml.ET._original_escape_cdata(text)
        assert LVxml._escape_cdata(text) == expected
    with pytest.raises(TypeError):
        LVxml._escape_cdata(None)


def test_parallel_closure_still_authorizes_cached_dependencies(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession

    provider, root, workspace = owned
    child = root.with_name("Child.vi")
    child.write_bytes(b"child")
    calls = {root.name: [child]}
    graph_worker(provider, [root, child], calls, monkeypatch)
    first = SavedGraphSession(provider, persistent_sources=True)
    _, tree, _ = first.walk([root])
    assert tree.succeeded == 2
    workspace.storage.finish(workspace.unit_id, retained=True)

    fresh_workspace = workspace.storage.begin("new-authorization")
    fresh = provider.fork(fresh_workspace)
    graph_worker(fresh, [root, child], calls, monkeypatch)
    second = SavedGraphSession(fresh, parse_workers=2, persistent_sources=True)

    def authorize(path):
        if path == child:
            raise PermissionError("child approval revoked")

    try:
        with pytest.raises(PermissionError, match="approval revoked"):
            second.walk([root], authorize=authorize)
        assert not second.resource_observation().pending
    finally:
        workspace.storage.finish(fresh_workspace.unit_id)


def test_workbench_explicit_refresh_reloads_saved_sources(owned, monkeypatch):
    from lv_trans.saved_graph.saved_graph_session import SavedGraphSession
    from lv_trans.saved_graph.saved_graph_workbench import SavedGraphWorkbenchRegistry

    provider, root, workspace = owned
    successful_worker(provider, root, monkeypatch)
    storage = workspace.storage
    assert SavedGraphSession(provider, persistent_sources=True).walk([root])[1].succeeded == 1
    storage.finish(workspace.unit_id, retained=True)

    unit = storage.begin("explicit-reread")
    fresh = provider.fork(unit)
    successful_worker(fresh, root, monkeypatch)
    session = SavedGraphSession(fresh, persistent_sources=True)
    registry = SavedGraphWorkbenchRegistry(session=session)
    registry.set_user_approved_paths([str(root)])
    try:
        assert session.walk([root])[1].succeeded == 1
        assert session.persisted_hits == 1 and session.worker_requests == 0
        registry.authorize_from_messages([{"role": "user", "content": '\u91cd\u65b0\u89e3\u6790 "' + str(root) + '"'}])
        assert session.walk([root], authorize=registry._validated_vi_path)[1].succeeded == 1
        assert session.persisted_hits == 1 and session.worker_requests == 1
    finally:
        storage.finish(unit.unit_id)


def test_workbench_batch_cancellation_before_preflight_is_reported(owned, monkeypatch):
    from lv_trans.application.context import AdmissionRejected

    provider, source, workspace = owned
    registry, _ = saved_workbench(provider, source, workspace)

    def cancel(*args, **kwargs):
        provider.request_cancel()
        raise AdmissionRejected("canceled before the batch preflight")

    monkeypatch.setattr(registry.session, "walk", cancel)
    result = registry.execute("convert_vi_batch", {"vi_paths": [str(source)], "target": "python"})
    assert not result["ok"] and result["canceled"]
    item, = result["results"]
    assert item["error_codes"] == ["CANCELED"] and not item["source_file"]

def test_reader_reuses_process_only_while_the_closure_owns_it(owned, monkeypatch):
    provider, source, _ = owned
    child = source.with_name("Child.vi")
    child.write_bytes(b"child")
    graph_worker(provider, [source, child], {}, monkeypatch)
    provider.open_reader()
    try:
        first = provider.extract(ExtractionRequest(source))
        second = provider.extract(ExtractionRequest(child))
        assert first.ok and second.ok
        a, b = (result.diagnostics["worker"] for result in (first, second))
        assert a["pid"] == b["pid"] and a["request_id"] != b["request_id"]
        assert provider.can_read() and provider.resource_observation().pending
    finally:
        provider.close_reader()
    assert not provider.resource_observation().pending
    assert provider.extract(ExtractionRequest(source)).errors[0]["code"] == "CANCELED"


@pytest.mark.parametrize("failure", ["GRAPH_TIMEOUT", "GRAPH_RESPONSE_LIMIT", "GRAPH_INVALID_REPLY"])
def test_reader_fault_retires_process_before_another_vi(owned, monkeypatch, failure):
    provider, source, _ = owned
    child = source.with_name("Child.vi")
    child.write_bytes(b"child")
    provider.timeout_seconds = 1 if failure == "GRAPH_TIMEOUT" else 10
    provider.max_response_bytes = 1024
    code = """import json, sys, time
from pathlib import Path
for _ in sys.stdin:
    request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    if Path(request["vi_path"]).name == {name!r}:
        if {failure!r} == "GRAPH_TIMEOUT":
            time.sleep(20)
        elif {failure!r} == "GRAPH_RESPONSE_LIMIT":
            print("x" * 2000, flush=True)
        else:
            print("invalid reply", flush=True)
        continue
    print(json.dumps(dict(protocol=1, request_id=request["request_id"], ok=False,
        diagnostic=dict(code="UNSUPPORTED_NODE", detail="fixture", path=request["vi_path"]))), flush=True)
""".format(name=source.name, failure=failure)
    command(provider, monkeypatch, code)
    provider.open_reader()
    try:
        first = provider.extract(ExtractionRequest(source))
        retired = provider._process
        assert first.errors[0]["code"] == failure and retired.poll() is not None
        assert first.diagnostics["worker"]["pid"] == retired.pid
        assert first.diagnostics["worker"]["exit_code"] == retired.poll()
        assert first.diagnostics["worker"]["request_id"]
        assert not provider.resource_observation().pending
        provider.timeout_seconds = 10
        second = provider.extract(ExtractionRequest(child))
        assert second.errors[0]["code"] == "UNSUPPORTED_NODE"
        assert provider._process is not retired
    finally:
        provider.close_reader()


def test_worker_xml_slots_bind_saved_path_content_and_request(owned):
    import os
    from concurrent.futures import ThreadPoolExecutor
    from lv_trans._vendor.lvkit.cache_paths import global_cache_root, request_cache, request_cache_root, vi_cache_slot

    _, source, workspace = owned
    neighbor = source.with_name("Neighbor.vi")
    neighbor.write_bytes(source.read_bytes())
    target = workspace.path / "one-directory"
    with request_cache(workspace.path):
        assert global_cache_root() == workspace.path
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(request_cache_root).result() is None
        with pytest.raises(RuntimeError), request_cache(neighbor.parent):
            assert global_cache_root() == neighbor.parent
            raise RuntimeError("interrupted request")
        assert global_cache_root() == workspace.path
        initial = vi_cache_slot(target, source)
        assert initial != vi_cache_slot(target, neighbor)
        assert initial == vi_cache_slot(target, source)
        observed = source.stat()
        source.write_bytes(b"x" * observed.st_size)
        os.utime(source, ns=(observed.st_atime_ns, observed.st_mtime_ns))
        assert initial != vi_cache_slot(target, source)
    assert request_cache_root() is None


def test_managed_xml_slots_do_not_include_the_project_folder_name(tmp_path, monkeypatch):
    pytest.importorskip("PIL")
    from lv_trans._vendor.lvkit import extractor
    from lv_trans._vendor.lvkit.cache_paths import request_cache

    project = tmp_path / ("Long LabVIEW example name " * 4).strip()
    project.mkdir()
    source = project / "Root.vi"
    source.write_bytes(b"fixture")
    cache = tmp_path / "cache"

    def unexpected(*args):
        pytest.fail("Request-owned XML used the project cache layout")

    monkeypatch.setattr(extractor, "classify", unexpected)
    with request_cache(cache):
        slot = extractor._cache_target(source)
        assert slot.parent == cache / "extract" and slot.name.startswith("vi-")
        assert project.name not in str(slot / "vi_LVSR_Field90.bin")
