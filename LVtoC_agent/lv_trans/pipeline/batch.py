"""阶段2：批量转换 + SDK（指南 §5）。

两阶段去重：
1. TopologyConverter — guide 路径，输出 vi_modules/ + IR，写入 SDK。
2. BatchConverter — capability / registry / resume；仅将已注册目标传为候选，
   仍需本轮源文件、依赖图与 SCC freshness 校验，不能提前记为 REUSED。

伪代码优先来自 ``.lv_trans/pseudo/*.extract.json``；无缓存且无 agent
时库 VI 签名记入 pending，不阻塞项目 VI 转换。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..application.ports import ConversionApplicationConsumer
from ..composition.conversion import compose_conversion, project_combined_outcome
from ..contracts.errors import InternalContractError
from ..batch.orchestrator import BatchConverter, BatchResult
from ..batch.state import BatchStateStore
from ..ai.service import resolve_ai_runtime
from ..lowering.mode import ConversionMode
from ..bridge.agent import LvTransAgent, TargetLanguage
from ..graph.deps_first import load_pseudo_cache, load_pseudo_records
from ..graph.project_scanner import ProjectScanner
from ..output_layout import ensure_guide_output_tree, ensure_reports_dir, extract_record_path, pseudo_dir, sdk_cache_dir
from ..registry import ConversionRegistry
from ..sdk import SDKLibrary
from .convert_merge import (
    ConvertedIndex,
    dedupe_pseudo_maps,
    mark_batch_state_from_topology,
    merge_sdk_into_shared,
    register_topology_results,
    seed_sdk_from_shared,
    sync_sdk_from_registry,
)
from .integration_validate import run_integration_suite, sdk_bundle_complete, write_integration_report
from .subvi_cache import ensure_library_signatures
from .topology_convert import TopologyConverter

from ..common.output import write_output_text


@dataclass
class BatchPipelineResult:
    guide_steps: list[str] = field(default_factory=list)
    batch: BatchResult | None = None
    dependency_graph: dict | None = None
    topology: dict | None = None
    integration: dict | None = None
    merge_stats: dict | None = None
    shared_sdk: dict | None = None


class BatchPipeline(ConversionApplicationConsumer):
    """
    M2 管线：2.1 扫描 → 2.3 依赖图 → 2.4 SDK 初始化 → 2.5 拓扑转换
    → 2.6 Batch 去重补全 → 2.8 集成验证。
    """

    def __init__(
        self,
        output_dir: Path,
        sdk: SDKLibrary | None = None,
        agent: LvTransAgent | None = None,
        shared_sdk_dir: Path | None = None,
        use_ai: bool | None = None,
        ai_client=None,
        ai_runtime=None,
    ):
        self.output_dir = output_dir.resolve()
        self.sdk = sdk or SDKLibrary()
        self.agent = agent
        # M3：共享SDK存档目录。运行前加载补充签名，运行后回灌新转换成果。
        self.shared_sdk_dir = shared_sdk_dir.resolve() if shared_sdk_dir else None
        self._application = compose_conversion(host_factories={'agent': lambda: self.agent},
                                              ai_client=ai_client, ai_runtime=ai_runtime, use_ai=use_ai)
        self._ai_runtime = self._application.model_runtime
        self._ai_client = self._ai_runtime.client
        # Share one immutable request policy across both production paths.
        self._converter = BatchConverter(agent=self.agent, ai_runtime=self._ai_runtime)
        if isinstance(self._converter, ConversionApplicationConsumer):
            self._converter.bind_conversion_application(self._application.child())
        self._scanner = ProjectScanner()

    def bind_conversion_application(self, application):
        if application.model_runtime is not self._ai_runtime:
            raise ValueError('Conversion application must use the captured model runtime')
        self._application = application
        service = application.publication_service
        if service is not None:
            from ..delivery.publication import PublicationError
            if self.shared_sdk_dir is not None:
                raise PublicationError('shared_sdk_requires_published_projection')
            self.output_dir = service.candidate_directory(self.output_dir, 'combined')
            self.sdk = service.private_sdk(self.sdk)
        if isinstance(self._converter, ConversionApplicationConsumer):
            self._converter.bind_conversion_application(application.child())

    def run(self, root, *, target='python', mode='dev', run_exec=False, skip_batch_if_topology=True):
        service = self._application.publication_service
        if service is not None and run_exec:
            from ..delivery.publication import PublicationError
            raise PublicationError('legacy_host_execution_forbidden')
        language = TargetLanguage(target)
        parsed_mode = ConversionMode.parse(getattr(mode, 'value', mode))
        targets = ((language,) if service is not None else
                   (TargetLanguage.PYTHON, TargetLanguage.C) if language == TargetLanguage.C
                   else (TargetLanguage.PYTHON,))
        return self._application.run('directory', (root,), targets,
            {'target': language, 'mode': parsed_mode, 'output_dir': self.output_dir,
             'use_ai': self._ai_runtime.effective},
            lambda accepted: self._run_legacy(root, target=language.value, mode=parsed_mode,
                run_exec=run_exec, skip_batch_if_topology=skip_batch_if_topology),
            projector=self._project_result)

    @staticmethod
    def _project_result(request, value, stage_results, descendants=()):
        if not isinstance(value, BatchPipelineResult):
            raise InternalContractError('Expected BatchPipelineResult')
        if value.batch is not None and not isinstance(value.batch, BatchResult):
            raise InternalContractError('Expected BatchResult')
        return project_combined_outcome(request, value, stage_results, descendants)

    def _run_legacy(
        self,
        root: Path,
        *,
        target: str = "python",
        mode: str = "dev",
        run_exec: bool = False,
        skip_batch_if_topology: bool = True,
    ) -> BatchPipelineResult:
        """
        Parameters
        ----------
        skip_batch_if_topology:
            Offer successfully registered topology results as reuse candidates.
            Every VI still contributes current extraction and graph facts;
            producer-policy mismatches rebuild rather than bypass validation.
        """
        mode = ConversionMode.parse(getattr(mode, "value", mode))
        self._converter.mode = mode
        root = root.resolve()
        target_lang = TargetLanguage(target)
        ensure_guide_output_tree(self.output_dir)
        steps = ["2.1 scan"]

        # Prefer on-disk extract cache; empty cache still builds a path-only graph.
        pseudo_cache = load_pseudo_cache(pseudo_dir(self.output_dir))
        if type(self._scanner) is ProjectScanner:
            self._scanner._facts_access = self._application.facts_access
        dep_graph = self._scanner.scan(root, pseudocode_cache=pseudo_cache or None)
        steps.append("2.2 pseudo_batch")
        steps.append("2.3 dependency_graph")

        ensure_reports_dir(self.output_dir)
        dep_report = {
            "project_vi_count": len(dep_graph.project_vi_paths),
            "library_vi_count": len(dep_graph.library_vi_paths),
            "levels": {str(k): v for k, v in dep_graph.levels.items()},
            "conversion_order": dep_graph.conversion_order,
        }
        write_output_text(self.output_dir / "reports" / "dependency_graph.json",
            json.dumps(dep_report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        steps.append("2.4 sdk_init")
        if self.shared_sdk_dir:
            seed_report = seed_sdk_from_shared(self.sdk, self.shared_sdk_dir)
            if seed_report is not None:
                steps.append(
                    "2.4 shared_sdk_loaded: "
                    f"+{seed_report.added_signatures} signatures, "
                    f"+{seed_report.added_functions} functions"
                )
        fetch_fn = None
        if self.agent is not None:
            fetch_fn = lambda p: self._application.owner_call(self.agent.client,
                lambda: self.agent.client.get_subvi_info(p, need_pic=False))
        lib_pending = ensure_library_signatures(
            dep_graph.library_vi_paths,
            self.sdk,
            fetch_fn=fetch_fn,
        )
        for lib_path in lib_pending:
            steps.append(f"2.4 library_pending: {Path(lib_path).name}")
        if lib_pending and not fetch_fn:
            steps.append(f"2.4 library_pending_count: {len(lib_pending)}")

        self.sdk.write_python_bundle(self.output_dir)
        steps.append("2.5 convert_topology")

        pseudo_by_path: dict[str, str] = {}
        subvi_by_path: dict[str, str] = {}
        extraction_records: dict[str, Path] = {}
        for path, record in load_pseudo_records(pseudo_dir(self.output_dir)).items():
            if record.get("pseudo"):
                pseudo_by_path[path] = record["pseudo"]
            if record.get("subvi_info"):
                subvi_by_path[path] = record["subvi_info"]
            extraction_records[path] = extract_record_path(self.output_dir, Path(path))
        pseudo_by_path, subvi_by_path = dedupe_pseudo_maps(pseudo_by_path, subvi_by_path)

        converter = TopologyConverter(
            output_dir=self.output_dir,
            sdk=self.sdk,
            ai_client=self._ai_client,
            ai_runtime=self._ai_runtime,
        )
        if isinstance(converter, ConversionApplicationConsumer):
            converter.bind_conversion_application(self._application.child())
        if isinstance(self._converter, ConversionApplicationConsumer):
            self._converter.bind_conversion_application(self._application.child())
        # use_fixture=False: only convert VIs with cached pseudo (no live LV).
        # TopologyConverter writes progress.json every 10 VIs with live counts.
        topo = converter.convert(
            dep_graph,
            pseudo_by_path,
            subvi_cache=subvi_by_path,
            extraction_records=extraction_records,
            use_fixture=False,
            run_exec=run_exec,
            skip_converted=True,
            target=target_lang,
            mode=mode,
        )

        # Publish topology outputs so Batch resume / is_stale sees them.
        registry = ConversionRegistry(self.output_dir, target_lang)
        self._application.context.scope.epoch()
        registered = register_topology_results(topo, registry, self.output_dir, target=target_lang)
        sync_sdk_from_registry(self.sdk, registry)

        batch_state = BatchStateStore(self.output_dir).load(str(root), target_lang.value, str(self.output_dir))
        mark_batch_state_from_topology(batch_state, topo)
        BatchStateStore(self.output_dir).save(batch_state)

        converted_index = ConvertedIndex.from_topology(topo)
        skip_keys = converted_index.skip_keys_for_batch() if skip_batch_if_topology else set()

        topo_report = {
            "requested_target": target_lang.value, "mode": mode.value,
            "registered_keys": sorted(topo.registered_keys),
            "registration_reasons": topo.registration_reasons,
            "artifacts": topo.artifacts,
            "producer_outcomes": topo.producer_outcomes,
            "degraded": topo.degraded,
            "converted": len(topo.converted),
            "reused": len(topo.reused),
            "failed": topo.failed,
            "skipped": topo.skipped,
            "registry_registered": registered,
        }
        write_output_text(self.output_dir / "reports" / "topology_convert.json",
            json.dumps(topo_report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if topo.failed:
            # Guide §7.4 — batch continues; failures listed for manual follow-up.
            errors_path = self.output_dir / "errors.txt"
            lines = [f"{path}\t{reason}" for path, reason in sorted(topo.failed.items())]
            write_output_text(errors_path, "\n".join(lines) + "\n", encoding="utf-8")

        steps.append("2.6 batch_convert_deduped")
        # Prefer guide Kahn order so Batch and Topology agree on leaf-first.
        order_paths = [Path(p) for p in dep_graph.conversion_order]
        batch = self._converter.convert_folder(
            root,
            target_lang,
            self.output_dir,
            skip_path_keys=skip_keys,
            order_paths=order_paths,
        )

        self._application.context.scope.epoch()
        merge_stats = converted_index.merge_batch(batch)
        merge_stats["registry_registered"] = registered
        merge_stats["skip_keys"] = len(skip_keys)
        write_output_text(self.output_dir / "reports" / "merge_stats.json",
            json.dumps(merge_stats, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        self.sdk.write_python_bundle(self.output_dir)
        self.sdk.save(sdk_cache_dir(self.output_dir))

        shared_report: dict | None = None
        if self.shared_sdk_dir:
            back_report = merge_sdk_into_shared(self.sdk, self.shared_sdk_dir)
            shared_report = {"dir": str(self.shared_sdk_dir), **back_report.to_dict()}
            write_output_text(self.output_dir / "reports" / "shared_sdk_merge.json",
                json.dumps(shared_report, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            steps.append("2.9 shared_sdk_merged")

        integration = run_integration_suite(self.output_dir, self.sdk, run_exec=run_exec)
        write_integration_report(self.output_dir, integration)
        steps.append("2.8 integration_validate" if integration.passed else "2.8 integration_failed")
        if not sdk_bundle_complete(self.output_dir):
            steps.append("2.8 sdk_bundle_incomplete")

        return BatchPipelineResult(
            guide_steps=steps,
            batch=batch,
            dependency_graph=dep_report,
            topology=topo_report,
            integration=integration.to_dict(),
            merge_stats=merge_stats,
            shared_sdk=shared_report,
        )
