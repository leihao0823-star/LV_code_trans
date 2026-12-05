"""Saved-IR recipe using Batch outcomes and the shared Python/C backends."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from ..artifacts import artifact_accepted, reduce_artifact
from ..application.context import AdmissionRejected, BudgetExceeded, ExecutionContext, ResourcePendingError, TaskEndedError, TaskLedger
from ..batch.orchestrator import BatchConverter, BatchItemResult, BatchResult
from ..bridge.agent import TargetLanguage
from ..contracts.errors import DomainDiagnostic
from ..common.atomic import atomic_write_text
from ..graph.dependency import DependencyGraph, dependency_layers, find_scc_partition
from ..graph.discovery import ViIndex, discover_vis
from .saved_graph_consumer import AcceptedSavedArtifact, RuntimeDelivery, SavedGraphSinglePipeline
from .saved_graph_budget import saved_graph_budget_profile
from .saved_graph_cache import SavedEmissionCache
from .saved_graph_checkpoint import CheckpointWriteFailed, SavedGraphCheckpoint
from .saved_graph_sdk import SavedGraphSharedSDK
from ..sdk.library import SDKLibrary
from ..types.naming import vi_to_function_name
from ..workbench.errors import WorkbenchError


class SavedGraphBatchConverter(BatchConverter):
    def __init__(self, *, session, authorize=lambda p: p, resume=False, resume_from=None,
                 persistent_sdk=False, export_ir=True, convert_workers=1, persistent_emission=False,
                 name_advisor=None, progress=None, verify_c=False):
        self.session = session
        self.workspace = session.workspace
        self.authorize = authorize
        self.verify_c = verify_c
        self.results = {}
        self.tree = None
        self.sdk = SDKLibrary()
        self.resume_from = resume_from
        self.persistent_sdk = persistent_sdk
        self.export_ir = export_ir
        self.convert_workers = max(1, min(4, int(convert_workers)))
        self.shared_sdk = None
        self.name_advisor = name_advisor
        self._graph_progress = progress
        self._names = {}
        self.persistent_emission = persistent_emission and name_advisor is None
        self.emission_cache = None
        from ..ai.client import AiClient, AiConfig
        from ..ai.service import resolve_ai_runtime
        super().__init__(agent=SimpleNamespace(client=session), use_ai=False,
                         ai_runtime=resolve_ai_runtime(AiClient(AiConfig(enabled=False)), use_ai=False),
                         force=not resume, resume=resume, max_retries=1)
        self._application.bind_context(ExecutionContext(TaskLedger(
            self._application.context.ledger.request_id,
            finite_profile=saved_graph_budget_profile(session.max_nodes))))

    def convert_paths(self, paths, target=TargetLanguage.PYTHON):
        paths = tuple(Path(p).resolve() for p in paths)
        activity = self.workspace.storage.begin_activity()
        try:
            return self._application.run("list", paths, (target,), {"target": target},
                lambda targets: self._run_paths_checked(paths, targets[0]), projector=self._project_result)
        except (AdmissionRejected, BudgetExceeded) as error:
            return self._admission_result(paths, target, error)
        finally:
            if self.shared_sdk is not None:
                self.shared_sdk.close()
            if self.emission_cache is not None:
                self.emission_cache.close()
            activity.finish(released=lambda: not self.session.resource_observation().pending)

    def _run_paths_checked(self, paths, target):
        try:
            return self._run_paths(paths, target)
        except CheckpointWriteFailed as error:
            self.sdk = SDKLibrary()
            result = BatchResult(str(paths[0].parent) if paths else "", getattr(target, "value", str(target)))
            result.items = [BatchItemResult(str(p), "FAILED", error_kind="GRAPH_CHECKPOINT_WRITE_FAILED",
                                           message=str(error)) for p in paths]
            return self._finish(result, persist=False)

    def _admission_code(self, error):
        # Some SDK barriers report a generic refusal; retain the actual scope cause.
        if type(error) is AdmissionRejected:
            try:
                self._application.context.scope.epoch()
            except AdmissionRejected as current:
                error = current
        return ("GRAPH_BUDGET_EXCEEDED" if isinstance(error, BudgetExceeded) else
                "GRAPH_OWNER_PENDING" if isinstance(error, ResourcePendingError) else
                "GRAPH_TASK_ENDED" if isinstance(error, TaskEndedError) else "CANCELED")

    def _admission_result(self, paths, target, error):
        self.sdk = SDKLibrary()
        code = self._admission_code(error)
        value = BatchResult(str(paths[0].parent) if paths else "", getattr(target, "value", str(target)))
        value.items = [BatchItemResult(str(p), "SKIPPED" if code == "CANCELED" else "FAILED",
                       error_kind=code, message=str(error)) for p in paths]
        return self._finish(value)

    def convert_folder(self, folder, target, output_dir, *, recursive=True,
                       skip_path_keys=None, order_paths=None):
        if Path(output_dir).resolve() != self.workspace.path or skip_path_keys or order_paths:
            raise ValueError("Saved graph Batch requires its owned output and complete fresh closure")
        self.authorize(Path(folder).resolve())
        return self.convert_paths(discover_vis(Path(folder), recursive=recursive).all_paths(), target)

    @staticmethod
    def _project_result(request, value, stage_results, descendants=()):
        outcome = BatchConverter._project_result(request, value, stage_results, descendants)
        issues = tuple(DomainDiagnostic(item.error_kind, "batch", "saved_graph",
                       "not_retryable", "healthy", item.error_kind)
                       for item in value.items if item.error_kind)
        canceled = any(item.error_kind == "CANCELED" for item in value.items)
        return replace(outcome, diagnostics=outcome.diagnostics + issues,
                       targets=tuple(replace(t, status="cancelled") if canceled else t for t in outcome.targets))

    def _run_paths(self, paths, target):
        self.results = {}
        self.sdk = SDKLibrary()
        result = BatchResult(str(paths[0].parent) if paths else "", target.value)
        checkpoint = SavedGraphCheckpoint(self.workspace, result.root, target=target.value, resume_from=self.resume_from,
                                          context=self._application.context)
        if self.resume:
            try:
                checkpoint.load()
            except (ValueError, OSError, WorkbenchError) as error:
                result.items = [BatchItemResult(str(path), "FAILED", error_kind="GRAPH_RESUME_UNAVAILABLE",
                                               message=str(error)) for path in paths]
                return self._finish(result)
        if target not in (TargetLanguage.PYTHON, TargetLanguage.C):
            for path in paths:
                result.items.append(BatchItemResult(str(path), "FAILED", error_kind="GRAPH_TARGET_UNSUPPORTED"))
            return self._finish(result)
        on_read = None
        if self._graph_progress is not None:
            self._graph_progress("graph_start", 0, len(paths))
            on_read = lambda count: self._graph_progress("graph_read", count, 0)
        try:
            artifacts, tree, external = self._application.owner_call(self.session,
                lambda: self.session.walk(paths, authorize=self.authorize, on_read=on_read))
        except (AdmissionRejected, BudgetExceeded) as error:
            return self._admission_result(paths, target, error)
        self.tree = tree
        if self._graph_progress is not None:
            self._graph_progress("graph_ready", tree.succeeded, tree.total)
        name_status = {"status": "not_requested", "accepted": 0}
        if self.name_advisor is not None and not tree.failed and not tree.truncated_reason and not self.session.cancelled:
            if self._graph_progress is not None:
                self._graph_progress("graph_naming", 0, 0)
            self._names, name_status = self.name_advisor(artifacts)
        self.emission_cache = SavedEmissionCache(self.session, target, self._application.context,
                                                 self.persistent_emission)
        self.emission_cache.load()
        if self.persistent_sdk and target == TargetLanguage.PYTHON:
            self.shared_sdk = SavedGraphSharedSDK(self.session, self._application.context)
            self.shared_sdk.load(artifacts)
        all_paths = [Path(a.vi_path) for a in artifacts.values()]
        c_collisions = set()
        if target == TargetLanguage.C:
            public_names = {}
            for artifact in artifacts.values():
                if artifact.ok:
                    path = Path(artifact.vi_path)
                    symbol = vi_to_function_name(path, target).casefold()
                    public_names.setdefault(symbol, []).append(str(path).lower())
            c_collisions = {key for keys in public_names.values() if len(keys) > 1 for key in keys}
        index = ViIndex(Path(result.root), {str(p).lower(): p for p in all_paths})
        cyclic = set()
        for component in find_scc_partition(DependencyGraph(tree.edges), index):
            if len(component) > 1 or (component and component[0] in tree.edges.get(component[0], [])):
                cyclic.update(component)
        failed = set()
        fingerprints = {}
        emission_keys = {}
        emission_hits = 0
        runtime = RuntimeDelivery()
        if self._graph_progress is not None:
            self._graph_progress("graph_emit", 0, len(all_paths))
        pool_context = (ThreadPoolExecutor(max_workers=self.convert_workers) if self.convert_workers > 1
                        else nullcontext())
        with pool_context as pool:
            for layer in dependency_layers(all_paths, tree.edges):
                for offset in range(0, len(layer), self.convert_workers):
                    group = layer[offset:offset + self.convert_workers]
                    submitted = {}
                    if self.persistent_emission:
                        for path in group:
                            key = str(path).lower()
                            artifact = artifacts[key]
                            if artifact.ok:
                                emission_keys[key] = self.emission_cache.fingerprint(artifact,
                                    [emission_keys.get(child, "failed") for child in tree.edges[key]])
                    if pool is not None:
                        for path in group:
                            key = str(path).lower()
                            artifact = artifacts[key]
                            if self._failure_code(key, artifact, tree, cyclic, failed, c_collisions):
                                continue
                            try:
                                pipeline = self._new_pipeline(artifact, runtime, emission_keys.get(key))
                                submitted[key] = (pipeline, pool.submit(pipeline.run_target, path, target, export_ir=self.export_ir))
                            except (KeyError, ValueError, OSError, AdmissionRejected) as error:
                                submitted[key] = error
                    for path in group:
                        key = str(path).lower()
                        artifact = artifacts[key]
                        fingerprint = (checkpoint.fingerprint(artifact,
                            [fingerprints.get(child, "failed") for child in tree.edges[key]]) if artifact.ok else "")
                        fingerprints[key] = fingerprint
                        code = self._failure_code(key, artifact, tree, cyclic, failed, c_collisions)
                        item = BatchItemResult(str(path), "FAILED", vi_name=path.name,
                            extraction_source=self.session.name, producer="saved_graph", attempts=1,
                            capability_strategy="saved-graph-python-v1")
                        if code:
                            item.error_kind = code
                            item.message = code
                            if code == "CANCELED":
                                item.status = "SKIPPED"
                        else:
                            previous = checkpoint.candidate(key, fingerprint) if self.resume else None
                            try:
                                if pool is None:
                                    pipeline = self._new_pipeline(artifact, runtime, emission_keys.get(key))
                                    value = pipeline.run_target(path, target, export_ir=self.export_ir)
                                else:
                                    task = submitted[key]
                                    if isinstance(task, Exception):
                                        raise task
                                    pipeline, future = task
                                    value = future.result()
                            except (KeyError, ValueError, OSError, AdmissionRejected) as error:
                                item.error_kind = (self._admission_code(error) if isinstance(error, AdmissionRejected)
                                                   else "GRAPH_SDK_DEPENDENCY_INVALID")
                                item.status = "SKIPPED" if item.error_kind == "CANCELED" else "FAILED"
                                item.message = str(error)
                                failed.add(key)
                                result.items.append(item)
                                checkpoint.record(item, fingerprint)
                                if self._graph_progress is not None:
                                    self._graph_progress("graph_emit", len(result.items), len(all_paths))
                                continue
                            self.results[key] = value
                            proof = reduce_artifact(target.value, value.validation.get("artifacts", {}).get(target.value, {}))
                            accepted = not value.errors and artifact_accepted(proof["status"], "dev")
                            item.artifact = proof
                            item.source_file = proof.get("source_file", value.source_file) if accepted else ""
                            item.function_name = Path(item.source_file).stem if accepted else ""
                            item.pipeline = list(value.steps)
                            item.message = "; ".join(value.errors)
                            item.status = "SUCCESS" if accepted else "FAILED"
                            if accepted and proof["status"] in ("degraded", "not_verified"):
                                item.status = "DEGRADED"
                            if not accepted:
                                errors = (value.validation.get("extraction", {}).get("errors", [])
                                          or value.validation.get("diagnostics", []))
                                item.error_kind = errors[0]["code"] if errors else "GRAPH_GENERATION_FAILED"
                            else:
                                source = Path(item.source_file).read_bytes()
                                def validate():
                                    self._application.context.scope.epoch()
                                    if self.session.cancelled or Path(item.source_file).read_bytes() != source:
                                        raise ValueError("GRAPH_SDK_SOURCE_CHANGED")
                                    for saved_path, digest in artifact.diagnostics["sources"].items():
                                        if hashlib.sha256(Path(saved_path).read_bytes()).hexdigest() != digest:
                                            raise ValueError("SOURCE_CHANGED")
                                try:
                                    sdk_ir = dict(artifact.ir, source_file=item.source_file,
                                                  function_name=vi_to_function_name(path, target))
                                    if target == TargetLanguage.C:
                                        sdk_ir.update(c_source_file=item.source_file,
                                                      c_header_file=proof.get("header_file", ""),
                                                      target_abis={"c": proof.get("abi")})
                                    self.sdk.prepare_converted_vi(str(path), sdk_ir, source.decode("utf-8"),
                                        validate=validate, context=self._application.context).commit()
                                    value.validation["saved_graph"]["sdk_publication"] = "request_local"
                                    value.validation["saved_graph"]["resume"] = (
                                        "revalidated" if previous == source else "rebuilt")
                                    if self.persistent_emission:
                                        self.emission_cache.record(emission_keys[key], pipeline.emission_value)
                                    if pipeline.emission_hit:
                                        emission_hits += 1
                                        item.cache = {"decision": "verified_emission", "generation_skipped": True}
                                    elif previous == source:
                                        item.cache = {"decision": "checkpoint_revalidated", "generation_skipped": False}
                                        item.message = "Checkpoint revalidated through fresh IR, generation and quality checks"
                                except (ValueError, OSError, AdmissionRejected) as error:
                                    item.error_kind = (self._admission_code(error) if isinstance(error, AdmissionRejected)
                                        else "CANCELED" if self.session.cancelled else "GRAPH_SDK_REJECTED")
                                    item.status = "SKIPPED" if item.error_kind == "CANCELED" else "FAILED"
                                    item.message = str(error)
                                    item.source_file = ""
                        if item.status in ("FAILED", "SKIPPED"):
                            failed.add(key)
                        result.items.append(item)
                        checkpoint.record(item, fingerprint)
                        if self._graph_progress is not None:
                            self._graph_progress("graph_emit", len(result.items), len(all_paths))
        present = {str(Path(i.vi_path)).lower() for i in result.items}
        for path in paths:
            if str(path).lower() not in present:
                result.items.append(BatchItemResult(str(path), "SKIPPED", error_kind=tree.truncated_reason or "GRAPH_NOT_VISITED"))
        result.validation_preflight = {"representation": "saved-graph-ir", "external_calls": external,
                                       "truncated_reason": tree.truncated_reason,
                                       "behavior": "not_verified", "sdk_publication": "request_local",
                                       "sdk_entries": len(self.sdk.converted_python),
                                       "resume_revalidated": sum(i.cache.get("decision") == "checkpoint_revalidated"
                                                                 for i in result.items),
                                       "resume": self.resume, "resume_diagnostics": checkpoint.diagnostics}
        if not failed and not tree.truncated_reason and not self.session.cancelled:
            self.emission_cache.save()
        name_status["accepted"] = sum(row["reason"] == "subagent_grounded" for value in self.results.values()
                                      for row in value.validation.get("saved_graph", {}).get("local_names", []))
        result.validation_preflight["saved_graph_naming"] = name_status
        result.validation_preflight["saved_graph_cache"] = {
            "source_hits": getattr(self.session, "persisted_hits", 0), "emission_hits": emission_hits,
            "diagnostics": self.emission_cache.diagnostics,
        }
        if self.shared_sdk is not None:
            if not failed and not tree.truncated_reason:
                try:
                    self.shared_sdk.save(self.sdk)
                except AdmissionRejected:
                    raise
                except (OSError, ValueError, WorkbenchError) as error:
                    self.shared_sdk.status = "failed"
                    self.shared_sdk.diagnostics.append({"code": "GRAPH_SHARED_SDK_WRITE_FAILED",
                                                        "detail": str(error)})
            result.validation_preflight["shared_sdk"] = self.shared_sdk.receipt()
        return self._finish(result)

    def _new_pipeline(self, artifact, runtime, emission_key):
        provider = self.session if self.convert_workers == 1 else AcceptedSavedArtifact(self.session, artifact)
        pipeline = SavedGraphSinglePipeline(provider=provider, workspace=self.workspace, runtime_delivery=runtime,
                                            emission=self.emission_cache if emission_key else None,
                                            emission_key=emission_key, verify_c=self.verify_c,
                                            name_advice=self._names.get(str(Path(artifact.vi_path).resolve()).lower()))
        pipeline.sdk = self._dependency_sdk(artifact)
        pipeline._application.bind_context(self._application.context.child())
        return pipeline

    def _failure_code(self, key, artifact, tree, cyclic, failed, c_collisions=()):
        code = ""
        if self.session.cancelled:
            code = "CANCELED"
        elif not artifact.ok:
            code = artifact.errors[0]["code"]
        elif key in c_collisions:
            code = "GRAPH_C_SYMBOL_COLLISION"
        elif key in cyclic:
            code = "GRAPH_CYCLE_UNQUALIFIED"
        elif tree.truncated_reason:
            code = tree.truncated_reason
        elif any(child in failed for child in tree.edges[key]):
            code = "GRAPH_DEPENDENCY_FAILED"
        return code

    def _dependency_sdk(self, artifact):
        """Capture only this module's callees in Single's stage material."""
        sdk = SDKLibrary()
        for callee in artifact.ir["callees"]:
            key = str(Path(callee).resolve()).lower()
            metadata = self.sdk.converted_functions[key]
            code = self.sdk.converted_python[key]
            if self.shared_sdk is not None:
                code = self.shared_sdk.dependency_code(key, code)
            def validate():
                self._application.context.scope.epoch()
                if Path(metadata["source_file"]).read_bytes() != code.encode("utf-8"):
                    raise ValueError("GRAPH_SDK_SOURCE_CHANGED")
            sdk.prepare_converted_vi(callee, metadata, code, validate=validate,
                                     context=self._application.context).commit()
        return sdk

    def _finish(self, result, *, persist=True):
        result.total = len(result.items)
        result.success = sum(i.status == "SUCCESS" for i in result.items)
        result.degraded = sum(i.status == "DEGRADED" for i in result.items)
        result.failed = sum(i.status == "FAILED" for i in result.items)
        result.skipped = sum(i.status == "SKIPPED" for i in result.items)
        result.reused = sum(i.status == "REUSED" for i in result.items)
        result.converted = result.success + result.degraded
        for item in result.items:
            if item.error_kind:
                result.record_failure(item.error_kind)
        if persist:
            report = self.workspace.path / "reports" / "saved_graph_batch.json"
            result.agent_report_file = str(report)
            atomic_write_text(report, json.dumps(result.to_dict(), ensure_ascii=True))
        return result
