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
from ..workbench.production import WorkbenchToolRegistry
from ..workbench.tool_results import adapt_tool_result
from .saved_graph_batch import SavedGraphBatchConverter
from .saved_graph_session import SavedGraphSession


class SavedGraphWorkbenchRegistry(WorkbenchToolRegistry):
    def __init__(self, *, session=None, storage=None, provider_factory=None, conversations=None,
                 resume=False, resume_from=None, persistent_sdk=False, parse_workers=1, convert_workers=1, persistent_cache=False):
        if (session is None) == (provider_factory is None):
            raise ValueError("Supply a session or a deferred provider factory")
        if session is None and storage is None:
            raise ValueError("Deferred Workbench provider requires ManagedStorage")
        self.session = session
        self._saved_provider_factory = provider_factory
        self._saved_owner_resources = session.resource_ledger() if session is not None else ResourceLedger()
        self._saved_inspections = {}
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

    def authorize_from_messages(self, messages):
        messages = list(messages)
        current = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
        self._ai_local_names = isinstance(current, str) and (
            "[ai naming]" in current.lower() or "[AI 命名]" in current or "[AI命名]" in current)
        return super().authorize_from_messages(messages)

    def _clear_analysis_cache(self):
        super()._clear_analysis_cache()
        self._saved_inspections.clear()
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
        return super()._validated_vi_path(raw)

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

    def _inspect_vi(self, vi_path, agent=None):
        revision = self._inspection_cache_key(vi_path)
        artifacts, tree, external = self.session.walk([vi_path], authorize=self._validated_vi_path)
        root = artifacts.get(str(vi_path.resolve()).lower())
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
                continue
            node_path = Path(artifact.vi_path)
            node_stem = hashlib.sha256(str(node_path).lower().encode("utf-8")).hexdigest()[:16]
            saved_ir = directory / (node_stem + "-ir.json")
            node_text = json.dumps({"representation": "saved-graph-ir-json", "ir": artifact.ir},
                                   ensure_ascii=True, indent=2)
            if not saved_ir.is_file() or saved_ir.read_text(encoding="utf-8") != node_text:
                atomic_write_text(saved_ir, node_text)
            tree.nodes_by_path[key].ir_artifact = ArtifactRef.from_path(saved_ir, schema="saved-graph-ir-json")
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

    def _read_vi_section(self, vi_path, offset, max_chars):
        result = super()._read_vi_section(vi_path, offset, max_chars)
        payload = self._saved_inspections[self._inspection_cache_key(vi_path)]
        for key in ("representation", "degraded", "diagnostics", "error_codes", "canceled"):
            result[key] = payload[key]
        return result

    def _inspect_vi_batch(self, vi_path_values):
        results = []
        for value in vi_path_values:
            if self.session.cancelled:
                break
            results.append(self._inspect_vi(self._validated_vi_path(value)))
        return {"tool": "inspect_vi_batch", "ok": all(r["ok"] for r in results) and not self.session.cancelled,
                "degraded": any(r["degraded"] for r in results), "results": results,
                "total_files": len(vi_path_values), "processed_files": len(results),
                "canceled": self.session.cancelled}

    def _inspect_vi_folder(self, folder, recursive):
        result = self._inspect_vi_batch([str(p) for p in discover_vis(folder, recursive=recursive).all_paths()])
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
                                               progress=progress)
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
