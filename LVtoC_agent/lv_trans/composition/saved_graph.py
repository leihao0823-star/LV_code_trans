"""One saved-graph composition boundary for desktop, CLI, Single and Batch.

The host remains Python 3.8 compatible. The separately provisioned worker uses
Python >=3.10 and pinned lvkit/pylabview; missing configuration never falls back
to Advisor. Source roots are capability bounds, not an authorization decision.
"""

from __future__ import annotations

from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import uuid

from ..common.atomic import atomic_write_text
from ..contracts.targets import TargetLanguage
from ..saved_graph.saved_graph_provider import SavedGraphProvider
from ..saved_graph.saved_graph_session import SavedGraphSession
from ..saved_graph.saved_graph_batch import SavedGraphBatchConverter
from ..workbench.storage import ManagedStorage


def worker_configuration(path=None):
    selected = path or os.environ.get("LVKIT_WORKER_CONFIG")
    local = Path(__file__).resolve().parents[2] / "config" / "saved_graph.local.json"
    if selected is None and local.is_file():
        selected = local
    config = json.loads(Path(selected).read_text(encoding="utf-8")) if selected else {}
    if not isinstance(config, dict):
        raise ValueError("GRAPH_WORKER_CONFIG_INVALID: expected an object")
    supported = {"python_executable", "dependency_path", "allowed_roots", "vilib_root",
                 "external_calls", "timeout_seconds", "max_response_bytes"}
    if set(config) - supported:
        raise ValueError("GRAPH_WORKER_CONFIG_INVALID: unknown fields")
    interpreter = config.get("python_executable") or os.environ.get("LVKIT_PYTHON")
    dependencies = config.get("dependency_path") or os.environ.get("LVKIT_DEPENDENCIES")
    bundled = Path(__file__).resolve().parents[1] / "_worker"
    development = Path(__file__).resolve().parents[2] / ".venv-lvkit"
    if not interpreter and (development / "Scripts" / "python.exe").is_file():
        interpreter = str(development / "Scripts" / "python.exe")
        dependencies = dependencies or str(development / "Lib" / "site-packages")
    if not interpreter and (bundled / "python.exe").is_file():
        interpreter = str(bundled / "python.exe")
        dependencies = dependencies or str(bundled / "Lib" / "site-packages")
    if not interpreter and sys.version_info >= (3, 10):
        interpreter = sys.executable
    if not dependencies and interpreter == sys.executable:
        spec = importlib.util.find_spec("lvkit")
        if spec and spec.origin:
            dependencies = str(Path(spec.origin).parent.parent)
    if not interpreter or not dependencies:
        raise ValueError("GRAPH_WORKER_NOT_CONFIGURED: set LVKIT_WORKER_CONFIG or install the packaged worker")
    config.update(python_executable=interpreter, dependency_path=dependencies)
    roots = config.get("allowed_roots", [])
    if not isinstance(roots, list) or any(not isinstance(p, str) for p in roots):
        raise ValueError("GRAPH_WORKER_CONFIG_INVALID: allowed_roots must be path strings")
    return config


def create_provider(workspace, *, source_roots=(), config=None):
    config = dict(worker_configuration() if config is None else config)
    configured = config.pop("allowed_roots", [])
    roots = list(dict.fromkeys(str(Path(p).resolve()) for p in
                 list(configured) + list(source_roots) + [workspace.path]))
    if config.get("vilib_root"):
        roots.append(config["vilib_root"])
    return SavedGraphProvider(workspace=workspace, allowed_roots=roots, **config)


@contextmanager
def conversion_session(output_dir, *, source_roots=(), config=None):
    # Source conversion owns a managed workspace even when no desktop is open.
    storage = ManagedStorage(Path(output_dir).resolve() / ".saved_graph")
    activity = storage.begin_activity()
    workspace = None
    session = None
    try:
        workspace = storage.begin("conversion-" + uuid.uuid4().hex)
        session = SavedGraphSession(create_provider(workspace, source_roots=source_roots, config=config), parse_workers=4)
        yield session
    finally:
        pending = session is not None and session.resource_observation().pending
        if pending:
            session.request_cancel()
        if workspace is not None:
            storage.finish(workspace.unit_id, retained=True,
                           released=lambda: session is None or not session.resource_observation().pending)
        activity.finish(released=lambda: session is None or not session.resource_observation().pending)
        if not pending:
            storage.close()
        else:
            def close_after_release():
                while session.resource_observation().pending:
                    threading.Event().wait(0.1)
                storage.close()
            threading.Thread(target=close_after_release, daemon=True,
                             name="saved-graph-owner-cleanup").start()


def convert_paths(paths, target, output_dir, *, context=None, resume=False, config=None, export_ir=True):
    paths = tuple(Path(p).resolve() for p in paths)
    if not paths:
        from ..batch.orchestrator import BatchResult
        return BatchResult("", target.value), {}
    roots = [p if p.is_dir() else p.parent for p in paths]
    with conversion_session(output_dir, source_roots=roots, config=config) as session:
        converter = SavedGraphBatchConverter(session=session, resume=resume, persistent_sdk=True,
                                             export_ir=export_ir)
        if context is not None:
            converter._application.bind_context(context.child())
        batch = converter.convert_paths(paths, target)
        return batch, dict(converter.results)


def convert_single(owner, vi_path, targets, *, run_exec=False, export_ir=True):
    from ..pipeline.single_vi import SingleVIResult
    if run_exec:
        raise ValueError("GRAPH_EXECUTION_REQUIRES_RUNNER: configure external calls in an explicit execution runner")
    result = None
    for target in targets:
        batch, results = convert_paths([vi_path], target, owner.output_dir,
                                      context=owner._application.context, export_ir=export_ir)
        current = results.get(str(Path(vi_path).resolve()).lower())
        if current is None:
            current = SingleVIResult(str(vi_path), Path(vi_path).name,
                errors=[i.error_kind + ": " + i.message for i in batch.items if i.error_kind])
        if result is None:
            result = current
        else:
            result.errors.extend(current.errors)
            result.warnings.extend(current.warnings)
            result.steps.extend(current.steps)
            result.validation.setdefault("artifacts", {}).update(current.validation.get("artifacts", {}))
            if "c_files" in current.validation:
                result.validation["c_files"] = current.validation["c_files"]
    return result


def run_cli(args, config):
    from ..graph.discovery import discover_vis
    if args.pic or config.run_golden or config.deps_first:
        raise ValueError("GRAPH_OPTIONS_UNSUPPORTED: diagram capture and automatic LabVIEW execution require an explicit runner")
    source = Path(args.path).resolve()
    if args.folder and not source.is_dir():
        raise ValueError("Not a directory: " + str(source))
    paths = discover_vis(source, recursive=config.recursive).all_paths() if source.is_dir() else [source]
    with conversion_session(config.output_dir, source_roots=[source if source.is_dir() else source.parent]) as session:
        if args.convert or args.folder or source.is_dir():
            converter = SavedGraphBatchConverter(session=session, resume=config.resume, persistent_sdk=True)
            result = converter.convert_paths(paths, config.target)
            print(json.dumps(result.to_dict(), ensure_ascii=True, indent=2))
            if result.failed or result.skipped:
                raise SystemExit(1)
        else:
            artifacts, tree, external = session.walk(paths)
            report = {"representation": "saved-graph-ir", "roots": [str(p) for p in paths],
                      "modules": {k: a.ir for k, a in artifacts.items() if a.ok},
                      "errors": [e for a in artifacts.values() for e in a.errors],
                      "logic_tree": tree.to_dict(),
                      "external_calls": external, "truncated_reason": tree.truncated_reason}
            path = session.workspace.path / "reports" / "saved_graph_extract.json"
            atomic_write_text(path, json.dumps(report, ensure_ascii=True))
            print(str(path))
            if report["errors"] or tree.truncated_reason:
                raise SystemExit(1)
