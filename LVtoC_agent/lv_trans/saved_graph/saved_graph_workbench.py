"""Saved-graph Workbench registry with the existing authorization contracts."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import threading

from ..bridge.agent import TargetLanguage
from ..agents.contracts import ArtifactRef
from ..common.atomic import atomic_write_text
from ..application.context import ResourceLedger, ResourcePendingError, TaskEndedError
from ..graph.discovery import discover_vis
from ..desktop_tools import VI_PERMISSION_ASK
from ..workbench.production import WorkbenchToolRegistry
from ..workbench.tool_results import adapt_tool_result
from .saved_graph_batch import SavedGraphBatchConverter
from .saved_graph_session import SavedGraphSession


class SavedGraphWorkbenchRegistry(WorkbenchToolRegistry):
    def __init__(self, *, session=None, storage=None, provider_factory=None, conversations=None, select_library=None,
                 resume=False, resume_from=None, persistent_sdk=False, parse_workers=1, convert_workers=1, persistent_cache=False):
        if (session is None) == (provider_factory is None):
            raise ValueError("Supply a session or a deferred provider factory")
        if session is None and storage is None:
            raise ValueError("Deferred Workbench provider requires ManagedStorage")
        self.session = session
        self._saved_provider_factory = provider_factory
        self._select_library = select_library
        self._saved_owner_resources = session.resource_ledger() if session is not None else ResourceLedger()
        self._saved_inspections = {}
        self._saved_node_reports = {}
        self._dependency_lock = threading.RLock()
        self._saved_cache = persistent_cache
        self._refresh_sources = False
        self._ai_local_names = False
        self._parse_workers = parse_workers
        self._convert_workers = convert_workers
        self._saved_resume = resume
        self._saved_resume_from = resume_from
        self._saved_persistent_sdk = persistent_sdk
        from ..sdk.library import SDKLibrary
        self._saved_sdk = SDKLibrary()
        super().__init__(com_broker=session if session is not None else object(), conversations=conversations,
                         output_root=session.workspace.path if session is not None else storage.root,
                         storage=session.workspace.storage if session is not None else storage)
        if session is not None:
            self._storage_workspace = session.workspace

    def attach_context(self, execution):
        super().attach_context(execution)
        if self.session is None:
            self.runtime_output_root()
            provider = self._saved_provider_factory(self._storage_workspace)
            if provider.workspace is not self._storage_workspace:
                raise ValueError("Provider must use this accepted request's workspace")
            self.session = SavedGraphSession(provider, parse_workers=self._parse_workers,
                                             persistent_sources=self._saved_cache and not self._refresh_sources)
        if self._select_library is not None:
            self.session.select_library = lambda: self._select_library(execution.stop_event)

    def authorize_from_messages(self, messages):
        messages = list(messages)
        current = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
        self._ai_local_names = isinstance(current, str) and (
            "[ai naming]" in current.lower() or "[AI 命名]" in current or "[AI命名]" in current)
        return super().authorize_from_messages(messages)

    def _clear_analysis_cache(self):
        super()._clear_analysis_cache()
        self._saved_inspections.clear()
        self._saved_node_reports.clear()
        self._refresh_sources = True
        if self.session is not None:
            self.session.refresh_sources()

    def _load_sdk_cache(self):
        # Saved graph checkpoints never grant legacy registry qualification.
        pass

    def resource_owner(self):
        return self.session

    def _validated_vi_path(self, raw):
        path = Path(str(raw)).resolve()
        origin = self.session.derived_origin(path) if self.session is not None else None
        if origin is not None and self._approved_folder_contains(Path(origin["archive"])):
            return path
        path = super()._validated_vi_path(raw)
        self._sync_reader_scope(path)
        return path

    def _validated_vi_folder(self, raw):
        folder = super()._validated_vi_folder(raw)
        self._sync_reader_scope(folder)
        return folder

    def _sync_reader_scope(self, path):
        if self.session is None:
            return
        provider = self.session.provider
        folders = (Path(raw) for raw in self._approved_vi_folders)
        granted = next((folder for folder in folders if folder == path or folder in path.parents), path)
        if not any(root == granted or root in granted.parents for root in provider.allowed_roots):
            provider.allowed_roots += (granted,)

    def owner_resources(self):
        return self._saved_owner_resources

    def _execute_authorized(self, name, arguments):
        roots = tuple(Path(p).resolve() for p in
                      self._approved_vi_folders | self._approved_vi_paths if Path(p).exists())
        provider = self.session.provider
        provider.allowed_roots = tuple(dict.fromkeys(provider.allowed_roots + roots))
        activity = self.session.workspace.storage.begin_activity()
        context, stop = self._capture_execution()
        done = threading.Event()

        def cancel_on_stop():
            while not done.wait(0.02):
                if stop is not None and stop.is_set():
                    context.cancel()
                    self.session.request_cancel()
                    break

        watcher = threading.Thread(target=cancel_on_stop, daemon=True)
        watcher.start()
        try:
            return super()._execute_authorized(name, arguments)
        except InterruptedError as error:
            code = ("GRAPH_OWNER_PENDING" if isinstance(error, ResourcePendingError) else
                    "GRAPH_TASK_ENDED" if isinstance(error, TaskEndedError) else "CANCELED")
            result = {"tool": name, "ok": False, "canceled": code == "CANCELED", "errors": [code],
                      "error_codes": [code], "diagnostics": [{"code": code,
                      "worker_pending": self.session.resource_observation().pending}]}
            execution = self._wb_execution
            if execution is not None and callable(execution.publish_tool_result):
                execution.publish_tool_result(adapt_tool_result(name, result,
                    output_root=self._wb_output_root, target=self._allowed_conversion_target or ""))
            return result
        finally:
            done.set()
            watcher.join()
            activity.finish(released=lambda: not self.session.resource_observation().pending)

    def _auto_read_dependency(self, path):
        with self._dependency_lock:
            execution = self._wb_execution
            if (self.permission_mode == VI_PERMISSION_ASK or execution is None or
                    execution.is_cancelled() or self.session.cancelled or not path.is_file()):
                return False
            if not any(root == path or root in path.parents for root in self.session.provider.allowed_roots):
                if not self._grant_agent_initiated(path):
                    return False
                self._sync_reader_scope(path)
            return True

    def _request_connector_scope(self, vi_path, artifact):
        if artifact is None or artifact.ok or self.session.cancelled:
            return False
        for issue in artifact.errors:
            if issue.get("code") != "SOURCE_OUT_OF_SCOPE" or issue.get("stage") != "graph":
                continue
            dependency = Path(issue.get("path") or "")
            if not dependency.is_absolute() or dependency.suffix.lower() != ".vi":
                continue
            dependency = dependency.resolve()
            if dependency == vi_path or any(root == dependency or root in dependency.parents
                                             for root in self.session.provider.allowed_roots):
                continue
            # Offer the nearest shared LabVIEW project. Without project evidence,
            # ask only for this connector file, including for cross-drive calls.
            scope = next((folder for folder in vi_path.parents if folder.name and folder in dependency.parents
                          and (folder / (folder.name + ".lvproj")).is_file()), dependency)
            try:
                granted = self._request_path_access(scope, kind="file" if scope == dependency else "folder",
                                                    target_vi=dependency, referring_vi=vi_path)
            except (PermissionError, FileNotFoundError):
                return False
            self._sync_reader_scope(granted)
            return True
        return False

    def _inspect_vi(self, vi_path, agent=None, *, progress_tool="inspect_vi"):
        revision = self._inspection_cache_key(vi_path)
        def node_ready(path, ok, count):
            if count <= 12 or count % 32 == 0 or not ok:
                self._progress(progress_tool, count, 0, path,
                               stage="node_ready" if ok else "node_failed")

        while True:
            provider = self.session.provider
            if self.permission_mode != VI_PERMISSION_ASK and hasattr(provider, "authorize_dependency"):
                provider.authorize_dependency = self._auto_read_dependency
            try:
                artifacts, tree, external = self.session.walk(
                    [vi_path], authorize=self._validated_vi_path, on_node=node_ready)
            finally:
                if hasattr(provider, "authorize_dependency"):
                    provider.authorize_dependency = None
            root = artifacts.get(str(vi_path.resolve()).lower())
            if self.permission_mode == VI_PERMISSION_ASK:
                retry = self._request_connector_scope(vi_path, root)
            else:
                retry = False
                for node_key, artifact in artifacts.items():
                    if not artifact.ok and self._request_connector_scope(
                            Path(tree.nodes_by_path[node_key].vi_path), artifact):
                        retry = True
            if not retry:
                break
            self._require_inspection_revision(vi_path, revision)
        self._progress(progress_tool, tree.succeeded, tree.total, vi_path, stage="tree_ready")
        issues = [issue for artifact in artifacts.values() for issue in artifact.errors]
        if tree.truncated_reason:
            issues.append({"code": tree.truncated_reason, "path": str(vi_path), "stage": "closure"})
        ok = bool(root and root.ok) and not self.session.cancelled
        text = json.dumps({"representation": "saved-graph-ir-json", "ir": root.ir},
                          ensure_ascii=True, indent=2) if ok else ""
        stem = hashlib.sha256(str(vi_path).lower().encode("utf-8")).hexdigest()[:16]
        directory = self.session.workspace.path / "reports"
        tree_path = directory / (stem + "-tree.json")
        ir_path = directory / (stem + "-ir.json")
        tree.artifact_path = str(tree_path)
        for key, artifact in artifacts.items():
            if not artifact.ok:
                self._saved_node_reports.pop(Path(tree.nodes_by_path[key].vi_path), None)
                continue
            node_path = Path(artifact.vi_path)
            node_stem = hashlib.sha256(str(node_path).lower().encode("utf-8")).hexdigest()[:16]
            saved_ir = directory / (node_stem + "-ir.json")
            node_text = json.dumps({"representation": "saved-graph-ir-json", "ir": artifact.ir},
                                   ensure_ascii=True, indent=2)
            if not saved_ir.is_file() or saved_ir.read_text(encoding="utf-8") != node_text:
                atomic_write_text(saved_ir, node_text)
            node = tree.nodes_by_path[key]
            node.ir_artifact = ArtifactRef.from_path(saved_ir, schema="saved-graph-ir-json")
            self._saved_node_reports[node_path] = (node.source_fingerprint, node.ir_artifact)
        tree_payload = dict(tree.to_dict(), representation="saved-graph-ir", external_calls=external)
        atomic_write_text(tree_path, json.dumps(tree_payload, ensure_ascii=True))
        if ok:
            atomic_write_text(ir_path, text)
        tree_info = {"logic_tree_file": str(tree_path), "logic_tree_summary": tree.compact_text(),
                     "logic_tree_paths": [node.vi_path for node in tree.nodes_by_path.values()
                                          if Path(node.vi_path) != vi_path],
                     "logic_tree_stats": {name: getattr(tree, name) for name in
                         ("total", "succeeded", "degraded", "failed", "skipped", "truncated_reason")},
                     "representation": "saved-graph-ir", "external_calls": external}
        payload = {"tool": "inspect_vi", "vi_path": str(vi_path), "ok": ok,
            "degraded": bool(issues), "representation": "saved-graph-ir-json",
            "pseudo_code": text[:12000], "pseudo_total_chars": len(text),
            "pseudo_outline": "Saved graph IR JSON (not Advisor pseudocode)",
            "subvi_info": "", "subvi_paths": root.ir.get("callees", []) if ok else [],
            "logic_tree": tree_info,
            "ir_file": str(ir_path) if ok else "", "diagnostics": issues,
            "errors": [] if ok else [i["code"] for i in issues],
            "error_codes": [i["code"] for i in issues], "canceled": self.session.cancelled,
            "terminal_failure": not ok}
        self._pseudo_source_cache[revision] = text
        self._saved_inspections[revision] = payload
        self._record_inspection(vi_path, payload, revision=revision)
        for key in tree.nodes_by_path:
            self._logic_tree_file_by_path[key] = str(tree_path)
            self._main_to_subvis.setdefault(key, set()).update(tree.edges[key])
        return payload

    def restore_logic_tree(self, raw_path):
        """History is a root hint only; reread authorized saved sources this request."""
        try:
            path = self._analysis_history_path(Path(raw_path)).resolve()
            if not self._contains_analysis_path(path):
                return False
            tree = json.loads(path.read_text(encoding="utf-8"))
            root = Path(tree["root_path"]).resolve()
            if (tree.get("schema_version") != 2 or tree.get("representation") != "saved-graph-ir"
                    or str(root).lower() not in self._approved_vi_paths):
                return False
            return bool(self._inspect_vi(self._validated_vi_path(root))["ok"])
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def _inspection_for_section(self, vi_path, revision):
        cached = self._saved_inspections.get(revision)
        if cached and cached.get("ok") and revision in self._pseudo_source_cache and not self.session.cancelled:
            return cached
        return self._inspect_vi(vi_path)

    def _full_pseudo_for(self, vi_path):
        # A child of an inspected root already has a request-owned IR on disk.
        # Bind those exact bytes to the current VI before using them as evidence.
        saved = self._saved_node_reports.get(vi_path)
        if saved is None:
            return super()._full_pseudo_for(vi_path)
        fingerprint, ref = saved
        try:
            revision = self._inspection_cache_key(vi_path)
            if revision[1:] != (fingerprint["mtime_ns"], fingerprint["size"], fingerprint["sha256"]):
                return ""
            data = Path(ref.path).read_bytes()
            if hashlib.sha256(data).hexdigest() == ref.sha256:
                return data.decode("utf-8")
        except (OSError, UnicodeError):
            pass
        return ""

    def analysis_logic_view(self, path, raw, degraded):
        saved = self._saved_node_reports.get(Path(path))
        if (degraded or not saved or self.session.cancelled or self._refresh_sources
                or not self._saved_cache or not self.session._parser_implementation):
            return None
        digest = saved[1].sha256
        if hashlib.sha256(raw.encode("utf-8")).hexdigest() != digest:
            return None
        from .saved_graph_cache import saved_logic_view
        return saved_logic_view(self.session, path, raw)

    def save_interface_report(self, content):
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        path = self.session.workspace.path / "reports" / ("interfaces-" + digest + ".md")
        atomic_write_text(path, content)
        return str(path)

    def _read_vi_section(self, vi_path, offset, max_chars):
        result = super()._read_vi_section(vi_path, offset, max_chars)
        payload = self._saved_inspections[self._inspection_cache_key(vi_path)]
        result["logic_tree_file"] = payload["logic_tree"]["logic_tree_file"]
        for key in ("representation", "degraded", "diagnostics", "error_codes", "canceled", "ir_file"):
            if key in payload:
                result[key] = payload[key]
        return result

    def _inspect_vi_batch(self, vi_path_values, *, progress_tool="inspect_vi_batch"):
        results = []
        for value in vi_path_values:
            if self.session.cancelled:
                break
            results.append(self._inspect_vi(self._validated_vi_path(value), progress_tool=progress_tool))
        return {"tool": "inspect_vi_batch", "ok": all(r["ok"] for r in results) and not self.session.cancelled,
                "degraded": any(r["degraded"] for r in results), "results": results,
                "total_files": len(vi_path_values), "processed_files": len(results),
                "canceled": self.session.cancelled}

    def _inspect_vi_folder(self, folder, recursive):
        result = self._inspect_vi_batch([str(p) for p in discover_vis(folder, recursive=recursive).all_paths()],
                                        progress_tool="inspect_vi_folder")
        return dict(result, tool="inspect_vi_folder", folder=str(folder))

    def _convert_vi_batch(self, vi_path_values, target, *, progress_tool="convert_vi_batch"):
        paths = [self._validated_vi_path(p) for p in vi_path_values]

        def progress(stage, current, total):
            self._progress(progress_tool, current, total, paths[0] if paths else Path(), stage=stage)

        advisor = None
        if self._ai_local_names and self._wb_execution is not None:
            from .name_advisor import suggest_workbench_names
            execution = self._wb_execution
            advisor = lambda artifacts: suggest_workbench_names(execution, self.session.workspace, artifacts)
        converter = SavedGraphBatchConverter(session=self.session, authorize=self._validated_vi_path,
                                               resume=self._saved_resume, resume_from=self._saved_resume_from,
                                               persistent_sdk=self._saved_persistent_sdk, convert_workers=self._convert_workers,
                                               persistent_emission=self._saved_cache, name_advisor=advisor,
                                               progress=progress, verify_c=target == "c")
        converter._application.bind_context(self._task_execution_context().child())
        batch = converter.convert_paths(paths, TargetLanguage(target))
        preflight = batch.validation_preflight or {}
        self._saved_sdk = converter.sdk
        results = []
        if batch.agent_report_file or batch.items:
            progress("graph_register", 0, 0)
        for item in batch.items:
            value = converter.results.get(str(Path(item.vi_path)).lower())
            accepted = item.status in ("SUCCESS", "DEGRADED", "REUSED")
            results.append({"tool": "convert_vi", "vi_path": item.vi_path, "target": target,
                "ok": accepted, "degraded": item.artifact.get("status") in ("degraded", "not_verified"),
                "reused": item.status == "REUSED", "source_file": item.source_file,
                "generated_source": Path(item.source_file).read_text(encoding="utf-8")[:12000] if accepted else "",
                "c_sources": ({Path(p).name: Path(p).read_text(encoding="utf-8")
                               for p in item.artifact.get("files", [])} if accepted and target == "c" else {}),
                "syntax_ok": item.artifact.get("syntax") == "passed" if accepted else None,
                "lowering_status": item.artifact.get("lowering", "UNKNOWN"), "steps": item.pipeline,
                "requested_artifact": item.artifact, "requested_target_status": item.artifact.get("status", "failed"),
                "validation": value.validation if value else {},
                "errors": [] if accepted else [item.message or item.error_kind],
                "error_codes": [item.error_kind] if item.error_kind else [],
                "canceled": item.error_kind == "CANCELED"})
        return {"tool": "convert_vi_batch", "target": target, "representation": "saved-graph-ir",
                "ok": batch.failed == 0 and batch.skipped == 0,
                "degraded": bool(batch.degraded or batch.failed or
                                 preflight.get("shared_sdk", {}).get("diagnostics")),
                "canceled": self.session.cancelled or any(row["canceled"] for row in results),
                "results": results, "total_files": len(paths),
                "processed_files": len(results), "succeeded": batch.success, "failed": batch.failed,
                "degraded_files": batch.degraded, "report_file": batch.agent_report_file,
                "reused": batch.reused, "sdk_entries": len(self._saved_sdk.converted_python),
                "resume_revalidated": preflight.get("resume_revalidated", 0),
                "shared_sdk": preflight.get("shared_sdk", {}),
                "saved_graph_cache": preflight.get("saved_graph_cache", {}),
                "saved_graph_naming": preflight.get("saved_graph_naming", {}),
                "output_dir": str(self.session.workspace.path)}

    def _convert_dependency_closure(self, vi_path, target):
        batch = self._convert_vi_batch([str(vi_path)], target, progress_tool="convert_vi")
        root = next((r for r in batch["results"] if Path(r["vi_path"]) == vi_path), None)
        if root is None:
            root = {"tool": "convert_vi", "vi_path": str(vi_path), "target": target,
                    "ok": False, "errors": ["GRAPH_NOT_VISITED"]}
        return dict(root, ok=bool(root["ok"] and batch["ok"]), canceled=batch["canceled"],
                    report_file=batch["report_file"], dependency_results=batch["results"],
                    shared_sdk=batch["shared_sdk"])

    def _convert_vi(self, vi_path, target, agent=None, **options):
        if any(value is not None for value in options.values()):
            raise ValueError("Saved graph conversion accepts no legacy extraction inputs")
        return self._convert_dependency_closure(vi_path, target)

    def _convert_vi_folder(self, folder, target, recursive):
        result = self._convert_vi_batch([str(p) for p in discover_vis(folder, recursive=recursive).all_paths()],
                                        target, progress_tool="convert_vi_folder")
        return dict(result, tool="convert_vi_folder", folder=str(folder))


def open_saved_graph_workbench(db_path, *, storage, provider_factory, resume=False,
                               resume_from=None, persistent_sdk=False, **options):
    """Explicit assembly with caller-owned storage and worker configuration."""
    from ..workbench.service import WorkbenchService
    from .saved_graph_budget import saved_graph_budget_profile
    options.setdefault("finite_budget_profile", saved_graph_budget_profile())
    return WorkbenchService.open(db_path, storage=storage,
        registry_factory=lambda: SavedGraphWorkbenchRegistry(storage=storage,
            provider_factory=provider_factory, resume=resume, resume_from=resume_from,
            persistent_sdk=persistent_sdk), **options)
