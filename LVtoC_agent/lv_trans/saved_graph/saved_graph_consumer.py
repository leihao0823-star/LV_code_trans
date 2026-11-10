"""Opt-in saved-IR adapter to Single's existing generation and validation stages.

This adapter owns no Advisor, never publishes to the SDK, and leaves the default
Single/Batch/Workbench factories unchanged. Execution proof is a separate caller
responsibility; syntax or successful emission does not grant equivalence.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from ..application.context import AdmissionRejected, BudgetExceeded, ResourcePendingError, TaskEndedError
from ..artifacts import reduce_artifact
from ..bridge.agent import TargetLanguage
from ..common.atomic import atomic_write_text
from ..contracts.errors import DomainDiagnostic
from ..extraction.models import ExtractionRequest
from ..ir.serialize import module_from_dict, module_to_dict
from ..ir.types import TerminalDirection
from ..output_layout import ensure_guide_output_tree, guide_ir_dir
from ..pipeline.single_vi import SingleVIPipeline, SingleVIResult


class SavedGraphSinglePipeline(SingleVIPipeline):
    def __init__(self, *, provider, workspace):
        from ..ai.client import AiClient, AiConfig
        self.provider = provider
        self.workspace = workspace
        super().__init__(output_dir=workspace.path,
                         agent=SimpleNamespace(client=provider),
                         ai_client=AiClient(AiConfig(enabled=False)),
                         use_ai=False, use_llm_codegen=False)

    def run_target(self, vi_path, target, **options):
        activity = self.workspace.storage.begin_activity()
        try:
            return super().run_target(vi_path, target, **options)
        finally:
            activity.finish(released=lambda: not self.provider.resource_observation().pending)

    def run(self, vi_path, **options):
        activity = self.workspace.storage.begin_activity()
        try:
            return super().run(vi_path, **options)
        finally:
            activity.finish(released=lambda: not self.provider.resource_observation().pending)

    def _run_legacy(self, vi_path, **options):
        try:
            return super()._run_legacy(vi_path, **options)
        except Exception as error:
            code = ("GRAPH_BUDGET_EXCEEDED" if isinstance(error, BudgetExceeded) else
                    "GRAPH_OWNER_PENDING" if isinstance(error, ResourcePendingError) else
                    "GRAPH_TASK_ENDED" if isinstance(error, TaskEndedError) else
                    "CANCELED" if isinstance(error, AdmissionRejected) else "GRAPH_CONSUMER_FAILED")
            result = SingleVIResult(str(vi_path), vi_path.name,
                                    errors=["{}: {}".format(code, error)])
            result.validation["diagnostics"] = [{"code": code, "stage": "consumer",
                "path": str(vi_path), "message": str(error), "cause": type(error).__name__}]
            result.validation["worker_pending"] = self.provider.resource_observation().pending
            return result

    def _prepare_single_source(self, work):
        work.vi_path = work.vi_path.resolve()
        work.result = SingleVIResult(str(work.vi_path), work.vi_path.name)
        if (any(t not in (TargetLanguage.PYTHON, TargetLanguage.C) for t in work.targets)
                or work.run_exec or work.pseudo is not None
                or work.subvi_info is not None or work.extraction_record is not None):
            work.result.errors.append("GRAPH_CONSUMER_OPTIONS_UNSUPPORTED")
            work.result.validation["extraction"] = {"code": "GRAPH_CONSUMER_OPTIONS_UNSUPPORTED"}
            return False
        try:
            artifact = self._application.owner_call(self.provider,
                lambda: self.provider.extract(ExtractionRequest(work.vi_path)))
        except AdmissionRejected as error:
            code = ("GRAPH_OWNER_PENDING" if isinstance(error, ResourcePendingError) else
                    "GRAPH_TASK_ENDED" if isinstance(error, TaskEndedError) else "CANCELED")
            artifact = self.provider._failure(work.vi_path, code, str(error), "admission")
        work.result.validation["extraction"] = {
            "provider": artifact.provider, "ok": artifact.ok,
            "errors": artifact.errors, "diagnostics": artifact.diagnostics,
            "fallback_used": artifact.fallback_used,
        }
        if not artifact.ok:
            work.result.errors.extend("{}: {}".format(e["code"], e["message"]) for e in artifact.errors)
            return False
        work.module = module_from_dict(artifact.ir)
        work._saved_sources = artifact.diagnostics["sources"]
        work.result.steps.append("saved_graph.extract")
        return True

    @staticmethod
    def _project_result(request, value, stage_results, descendants=()):
        outcome = SingleVIPipeline._project_result(request, value, stage_results, descendants)
        extraction = value.validation.get("extraction", {})
        issues = list(extraction.get("errors", [])) + value.validation.get("diagnostics", [])
        if extraction.get("code"):
            issues = [{"code": extraction["code"], "stage": "preflight"}]
        pending = (extraction.get("diagnostics", {}).get("worker", {}).get("pending", False)
                   or value.validation.get("worker_pending", False))
        diagnostics = tuple(DomainDiagnostic(e["code"], e.get("stage", "extract"),
                            "saved_graph", "not_retryable", "pending" if pending else "healthy",
                            e["code"]) for e in issues)
        canceled = any(e["code"] == "CANCELED" for e in issues)
        return replace(outcome, diagnostics=outcome.diagnostics + diagnostics,
                       targets=tuple(replace(t, status="cancelled") if canceled else t for t in outcome.targets))

    def _prepare_single_ir(self, work):
        ensure_guide_output_tree(self.output_dir)
        module = work.module
        work.out_name = module.body[0].attrs["entry"] + ".py"
        work.result.ast_ops = len(module.body)
        work.result.subvi_deps = list(module.callees)
        # The reused rule checker needs counts only, derived from real IR terminals.
        work.ast = SimpleNamespace(
            input_controls=[t for t in module.terminals if t.direction != TerminalDirection.OUTPUT],
            output_controls=[t for t in module.terminals if t.direction != TerminalDirection.INPUT])
        work.vreport = SimpleNamespace(subvi_checks=[])
        if work.export_ir:
            atomic_write_text(guide_ir_dir(self.output_dir) / (work.out_name[:-3] + ".json"),
                              json.dumps(module_to_dict(module), ensure_ascii=True))
        work.result.steps.append("saved_graph.production_ir")

    def _attempt_generation(self, work, sdk, subvis, target):
        # Saved bodies call the saved-result adapter via an explicit import alias.
        # SDK signatures still describe the public connector wrapper.
        imports = work.module.body[0].attrs["imports"]
        bound = []
        for subvi in subvis:
            child = sdk.get_converted_function(subvi.vi_path)
            if child.get("capability_strategy") != "saved-graph-python-v1":
                raise ValueError("GRAPH_SDK_PROFILE_MISMATCH")
            entry = child["body"][0]["attrs"]["entry"]
            aliases = {alias or name for record in imports
                       if record["level"] == 1 and record["module"] == entry
                       for name, alias in record["names"] if name == entry}
            if not aliases:
                raise ValueError("GRAPH_SDK_CALL_BINDING_MISSING: " + subvi.vi_path)
            bound.extend(replace(subvi, function_name=alias) for alias in sorted(aliases))
        return super()._attempt_generation(work, sdk, bound, target)

    def _record_single_result(self, work):
        for source, expected in work._saved_sources.items():
            if hashlib.sha256(Path(source).read_bytes()).hexdigest() != expected:
                work.result.errors.append("SOURCE_CHANGED: " + source)
                work.result.validation.setdefault("diagnostics", []).append({
                    "code": "SOURCE_CHANGED", "stage": "record", "path": source})
        for path, expected in work._generated_contents:
            if path.read_bytes() != expected:
                work.result.errors.append("GENERATED_SOURCE_CHANGED: " + str(path))
                work.result.validation.setdefault("diagnostics", []).append({
                    "code": "GENERATED_SOURCE_CHANGED", "stage": "record", "path": str(path)})
        self._application.context.scope.epoch()
        work.result.validation["lowering_status"] = (work.quality_report or {}).get("lowering_status", "UNKNOWN")
        for target, artifact in list(work.result.validation["artifacts"].items()):
            work.result.validation["artifacts"][target] = reduce_artifact(target, artifact)
        if not work.result.source_file and "c" in work.result.validation["artifacts"]:
            work.result.source_file = work.result.validation["artifacts"]["c"].get("source_file", "")
        work.result.validation["saved_graph"] = {
            "profile": work.module.capability_strategy,
            "sdk_publication": "not_requested", "equivalence": "not_verified",
            "external_calls": work.module.body[0].attrs["saved_graph"].get("external_calls", []),
        }
        if "python" in work.result.validation["artifacts"]:
            from importlib import resources
            destination = Path(work.result.validation["artifacts"]["python"]["source_file"]).parent
            support = ["graph_runtime.py", "numeric_semantics.py", "runtime_support.py",
                       "variant_support.py", "lv_runtime.py", "match_pattern.py",
                       "LICENSE.lvkit", "NOTICE.lvkit"]
            for name in support:
                atomic_write_text(destination / name, resources.read_text("lv_trans.saved_graph", name, encoding="utf-8"))
            atomic_write_text(destination / "__init__.py", "")
            work.result.validation["saved_graph"]["runtime_files"] = support
        self.workspace.checkpoint()
        work.result.steps.append("saved_graph.record")
