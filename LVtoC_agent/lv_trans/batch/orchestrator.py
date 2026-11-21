"""
批量转换编排：容错、重试、断点续跑、指标落盘。

两阶段设计——先全量 extract 再建依赖序 codegen——避免「父 VI 先于子 VI」导致的签名缺失。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..ai.semantic_adapter import make_ai_semantic_fn
from ..ai.service import resolve_ai_runtime
from ..artifacts import reduce_artifact, artifact_accepted, claim_artifact_paths
from ..common.atomic import atomic_write_text
from ..application.materials import _producer_call, _producer_artifact, _producer_locator, _producer_extraction_source
from .freshness import (SourceIdentity, make_extraction_record, validate_extraction_record,
                        ai_policy_identity, member_facts, component_identity, resolve_source_dependencies)
from ..bridge.agent import ConversionTask, LvTransAgent, TargetLanguage
from ..bridge.extract_guard import check_after_extract, check_before_extract
from ..common.exceptions import ExtractError, ExtractErrorCode
from ..capability.strategy import ConversionStrategy, PipelineStage, build_vi_plan
from ..codegen import (generate_from_ir, _NATIVE_GENERATE_FROM_IR,
                       _NATIVE_GENERATE_FROM_IR_CODE)
from ..compat import normalize_advisor_output, parse_raw_output
from ..graph.call_graph import parse_call_graph, resolve_callees
from ..graph.dependency import (
    build_dependency_graph_from_subvi,
    find_scc_groups,
    flatten_layers,
    scc_strategy_for_vi,
    topological_layers,
)
from ..graph.discovery import discover_vis
from ..graph.plan import NodeKey, PlanIssue, plan_and_classify_dependency_graph
from ..graph.interface_parser import parse_interface
from ..ir.serialize import compute_ir_hash, module_to_dict
from ..registry import ConversionRegistry, hashing
from ..semantic.document import build_semantic_document, save_semantic_json
from ..semantic.document import (_NATIVE_BUILD_SEMANTIC_DOCUMENT,
                                 _NATIVE_BUILD_SEMANTIC_DOCUMENT_CODE)
from ..semantic.merge import apply_semantic_to_ir
from ..conversion_config import ConversionConfig
from ..conversion_record import ConversionRecordBook
from ..lowering.mode import ConversionMode
from ..lowering.report import save_lowering_report
from ..pipeline.code_quality_gate import CodeQualityGateConfig, run_code_quality_gate
from ..output_layout import (
    cache_dir,
    code_dir,
    ensure_reports_dir,
    extract_record_path,
    ir_dir,
    internal_artifact_key,
    lowering_dir,
    pseudo_dir,
    quality_dir,
    report_path,
    semantic_dir,
)
from ..quality import save_quality_report
from ..types.naming import vi_to_function_name
from ..validation.golden import GoldenCase
from ..validation.runner import noop_code_runner, run_golden_for_vi
from .metrics import MetricsCollector
from .retry import with_retry
from .state import BatchState, BatchStateStore, TaskStatus
from ..application.ports import ConversionApplicationConsumer
from ..composition.conversion import compose_conversion, project_batch_outcome
from ..contracts.errors import InternalContractError

from ..common.output import write_output_text


@dataclass
class BatchItemResult:
    """单个 VI 的转换结果快照；写入 batch_report / ConversionRecord。"""

    vi_path: str
    status: str  # TaskStatus 字符串；聚合与 resume 均依赖此字段
    vi_name: str = ""
    function_name: str = ""  # 目标语言函数名；finalize 时补齐便于报告阅读
    source_file: str = ""
    header_file: str = ""  # C 头文件路径；Python 目标为空
    message: str = ""
    error_kind: str = ""  # 粗分类（extract/unlowered/异常类名），便于 failure_reasons 聚合
    extraction_source: str = ""  # vi_advisor | cache | fixture
    attempts: int = 0
    scc_group: str = ""  # 环依赖分组 id；无环为空
    scc_strategy: str = "none"
    vi_mode: str = "function"
    capability_strategy: str = "standard"
    pipeline: list[str] = field(default_factory=list)
    golden_passed: bool | None = None  # None=未跑；与 PARTIAL_SUCCESS 对应
    artifact: dict = field(default_factory=dict)
    producer: str = ""
    cache: dict = field(default_factory=dict)


@dataclass
class BatchResult:
    """一次 convert_folder 的汇总；对应 reports/batch_report.json。"""

    root: str
    target: str
    total: int = 0
    success: int = 0
    degraded: int = 0  # 有未降低节点但仍产出代码（DEV 模式）
    partial_success: int = 0  # codegen 成功但 golden 未过
    reused: int = 0  # registry / topology / resume 跳过
    failed: int = 0
    skipped: int = 0  # 如 MANUAL_REVIEW
    converted: int = 0  # success+degraded+partial；不含 reused
    dialogs_dismissed: int = 0  # DialogGuard 自动关闭的 LabVIEW 报错弹窗数（无人值守可见性）
    parse_failed: int = 0
    parallelism: dict[str, object] = field(default_factory=dict)
    agent_report_file: str = ""
    items: list[BatchItemResult] = field(default_factory=list)
    failure_reasons: dict[str, int] = field(default_factory=dict)
    validation_preflight: dict | None = None

    def record_failure(self, reason: str) -> None:
        """截断原因键，避免报告里出现超长唯一字符串。"""
        key = (reason[:80] if reason else "unknown")
        self.failure_reasons[key] = self.failure_reasons.get(key, 0) + 1

    @staticmethod
    def _dialogs_dismissed_count() -> int:
        """读取进程级 DialogGuard 已关闭弹窗数；守卫未启动/非Windows返回0。"""
        try:
            from ..bridge.client import ViAdvisorClient

            guard = getattr(ViAdvisorClient, "_dialog_guard", None)
            return int(getattr(guard, "closed_count", 0)) if guard else 0
        except Exception:
            return 0

    def to_dict(self) -> dict:
        result = {
            "root": self.root,
            "target": self.target,
            "total": self.total,
            "success": self.success,
            "degraded": self.degraded,
            "partial_success": self.partial_success,
            "reused": self.reused,
            "failed": self.failed,
            "skipped": self.skipped,
            "converted": self.converted,
            "dialogs_dismissed": self.dialogs_dismissed,
            "parse_failed": self.parse_failed,
            "parallelism": self.parallelism,
            "agent_report_file": self.agent_report_file,
            "failure_reasons": self.failure_reasons,
            "items": [item.__dict__ for item in self.items],
        }
        if self.validation_preflight is not None:
            result["validation_preflight"] = self.validation_preflight
        return result


class BatchConverter(ConversionApplicationConsumer):
    """
    目录级批量转换入口。

    流程：discover → 当前源绑定 extract → 依赖拓扑/SCC → 复用或生成 → 原子登记完整组件。
    resume/拓扑提示仅为候选；force 绕过复用，max_retries 控制瞬时失败重试。
    """

    def __init__(
        self,
        agent: LvTransAgent | None = None,
        *,
        force: bool = False,
        resume: bool = False,
        max_retries: int = 3,
        use_ai: bool | None = None,
        run_golden: bool = False,
        config: ConversionConfig | None = None,
        ai_runtime=None,
        validation_suites=None,
        frontend: str = "lvkit",
    ):
        self._validation_suites = None
        if validation_suites is not None:
            from ..validation.admission import freeze_suites
            self._validation_suites = freeze_suites(validation_suites)
        self._validation_observations = {}
        self.config = config
        if frontend not in ("lvkit", "advisor"):
            raise ValueError("Unknown VI frontend: " + frontend)
        self._saved_graph_default = agent is None and frontend == "lvkit"
        self._agent = agent
        # config 优先：CLI/JSON 统一入口，避免散落参数与配置不一致
        self.force = force if config is None else config.force
        self.resume = resume if config is None else config.resume
        self.max_retries = max_retries if config is None else config.max_retries
        self.run_golden = run_golden if config is None else config.run_golden
        if config is not None and config.use_ai is False:
            use_ai = False
        self._application = compose_conversion(host_factories={
            'agent': lambda: self._agent if self._saved_graph_default else self.agent},
                                              ai_runtime=ai_runtime, use_ai=use_ai)
        if self._saved_graph_default:
            from ..application.context import ExecutionContext, TaskLedger
            from ..saved_graph.saved_graph_budget import saved_graph_budget_profile
            self._application.bind_context(ExecutionContext(TaskLedger(
                self._application.context.ledger.request_id,
                finite_profile=saved_graph_budget_profile())))
        self.ai_runtime = self._application.model_runtime
        self.ai_client = self.ai_runtime.client
        self.use_ai = self.ai_runtime.effective
        self._ai_fn = make_ai_semantic_fn(self.ai_client) if self.use_ai else None
        self.mode = config.mode if config is not None else ConversionMode.DEV
        self.metrics = MetricsCollector()

    @property
    def agent(self):
        if self._agent is None:
            self._agent = LvTransAgent()
        return self._agent

    @agent.setter
    def agent(self, value):
        self._agent = value

    def bind_conversion_application(self, application):
        if application.model_runtime is not self.ai_runtime:
            raise ValueError('Conversion application must use the captured model runtime')
        self._application = application

    def convert_folder(self, folder, target, output_dir, *, recursive=True,
                       skip_path_keys=None, order_paths=None):
        if type(self) is BatchConverter and self._saved_graph_default and self._application.publication_service is None:
            from ..composition.saved_graph import convert_paths
            from ..graph.discovery import discover_vis
            if skip_path_keys or order_paths or self.run_golden or self._validation_suites:
                raise ValueError("GRAPH_OPTIONS_UNSUPPORTED: saved graph uses its verified dependency order and explicit execution")
            return self._application.run('directory', (folder,), (target,),
                {'target': target, 'output_dir': output_dir, 'recursive': recursive, 'resume': self.resume},
                lambda targets: convert_paths(discover_vis(Path(folder), recursive=recursive).all_paths(),
                    targets[0], output_dir, context=self._application.context, resume=self.resume)[0],
                projector=self._project_result)
        service = self._application.publication_service
        if service is not None:
            from ..delivery.publication import PublicationError
            if self.run_golden:
                raise PublicationError('legacy_host_execution_forbidden')
            output_dir = service.candidate_directory(output_dir, 'batch')
        try:
            return self._application.run('directory', (folder,), (target,),
                {'target': target, 'output_dir': output_dir, 'recursive': recursive,
                 'force': self.force, 'resume': self.resume, 'max_retries': self.max_retries,
                 'use_ai': self.use_ai, 'run_golden': self.run_golden, 'mode': self.mode},
                lambda targets: self._convert_folder_legacy(folder, targets[0], output_dir,
                    recursive=recursive, skip_path_keys=skip_path_keys, order_paths=order_paths),
                projector=self._project_result)
        finally:
            self._validation_observations.clear()

    @staticmethod
    def _project_result(request, value, stage_results, descendants=()):
        if not isinstance(value, BatchResult):
            raise InternalContractError('Expected BatchResult')
        return project_batch_outcome(request, value, stage_results, descendants)

    def _stage_retry(self, stage, callback, **kwargs):
        return with_retry(lambda: self._application.attempt(stage, callback), **kwargs)

    def stage_retry_materials(self, vi_path, recipe, *, max_bytes, max_attempts):
        """Capture one selected producer; retries remain detached SCC candidates."""
        from .stage_retry import BatchStageRetry
        return BatchStageRetry(self, vi_path, recipe, max_bytes=max_bytes, max_attempts=max_attempts)

    def _material_recipe(self, vi_path, recipe, registry, target, inputs, callback):
        retry = getattr(self, '_batch_stage_retry', None)
        if retry is None:
            from ..application.stage_selection import current_selection
            selection = current_selection()
            if selection is not None:
                with selection.capture_batch(self, vi_path, recipe):
                    return self._material_recipe(vi_path, recipe, registry, target, inputs, callback)
        if retry is None or not retry.selected(vi_path, recipe):
            return callback()
        retry.capture_material(self._current_sdk, registry, target, inputs())
        try:
            value = callback()
        except BaseException as error:
            retry.failed(self._current_sdk)
            recovered = retry.recover_failure(error)
            if recovered is not None:
                return recovered['value']
            raise
        if (recipe == 'quality.post-codegen' and value.blocked
                and getattr(retry, '_on_failure', None) is not None):
            retry.failed(self._current_sdk)
            recovered = retry.recover_failure(RuntimeError('quality_stage_blocked'))
            if recovered is not None:
                return recovered['value']
        retry.succeeded()
        return value

    def _convert_folder_legacy(
        self,
        folder: Path,
        target: TargetLanguage,
        output_dir: Path,
        *,
        recursive: bool = True,
        skip_path_keys: set[str] | None = None,
        order_paths: list[Path] | None = None,
    ) -> BatchResult:
        """
        转换 folder 下全部 VI。

        Parameters
        ----------
        skip_path_keys:
            Prior topology candidates only; never bypass current source/graph/proof checks.
        order_paths:
            Same-layer preference only. Dependencies always precede callers.
        """
        self._validation_observations.clear()
        folder = folder.resolve()
        output_dir = output_dir.resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        skip_path_keys = skip_path_keys or set()

        state_store = BatchStateStore(output_dir)
        batch_state = state_store.load(str(folder), target.value, str(output_dir))
        batch_state.target = target.value
        # 每项分别记录，避免切换目标/版本后的一次保存升级尚未处理的旧任务。
        generation_context = {
            "generator_version": hashing.GENERATOR_VERSION,
            "generation_target": target.value,
            "generation_policy": "batch_codegen",
        }

        index = discover_vis(folder, recursive=recursive)
        result = BatchResult(root=str(folder), target=target.value, total=len(index.by_path))
        if not index.by_path:
            self._finalize(output_dir, result, batch_state, state_store, target, str(folder), None)
            return result

        registry = ConversionRegistry(output_dir, target)
        self._extract_sources = {}
        pseudo_by_path: dict[str, str] = {}
        subvi_by_path: dict[str, str] = {}
        plans: dict[str, object] = {}
        # Checkpoints and topology hints are candidates only, never Phase 1 skips.
        candidates = {
            key for key, path in index.by_path.items()
            if key in skip_path_keys or (
                self.resume and batch_state.can_resume(path, **generation_context)
            )
        }
        self._source_identities = {}
        self._prepared = {}
        self._component_context = {}
        from ..types.naming import vi_to_module_name
        public_names = {}
        collisions = set()
        for key, path in index.by_path.items():
            names = [vi_to_function_name(path, target).lower()]
            names.append((vi_to_module_name(path) if target == TargetLanguage.PYTHON else names[0]).lower())
            for name in set(names):
                if name in public_names and public_names[name] != key:
                    collisions.update((key, public_names[name]))
                public_names[name] = key

        # —— Phase 1: extract（收集伪代码与接口，不写业务代码）——
        for vi_path in index.all_paths():
            path_key = str(vi_path).lower()
            task = batch_state.get(vi_path)

            if path_key in collisions:
                self._mark_failed(batch_state, vi_path, task,
                                  RuntimeError("artifact_path_collision"), result,
                                  state_store, error_kind="artifact_path_collision")
                continue

            t0 = self.metrics.begin_vi()
            task.touch(status=TaskStatus.RUNNING.value)
            state_store.save(batch_state)

            try:
                self._source_identities[path_key] = SourceIdentity.capture(vi_path).to_dict()
                extract = self._stage_retry('extract',
                    lambda: self._extract_one(vi_path, target, output_dir, registry),
                    max_attempts=self.max_retries,
                    on_retry=lambda n, e: self._on_retry(n, e),
                )
                if SourceIdentity.capture(vi_path).to_dict() != self._source_identities[path_key]:
                    raise ValueError("source_changed_during_extraction")
            except Exception as exc:
                self._mark_failed(batch_state, vi_path, task, exc, result, state_store)
                self.metrics.end_vi(t0)
                continue

            if extract is None:
                self._mark_failed(
                    batch_state, vi_path, task,
                    RuntimeError("extraction failed (no pseudo, no fixture)"),
                    result, state_store, error_kind="extract",
                )
                self.metrics.end_vi(t0)
                continue

            pseudo_by_path[path_key] = extract["pseudo"]
            subvi_by_path[path_key] = extract["subvi_info"]
            extract_sources = getattr(self, "_extract_sources", {})
            extract_sources[path_key] = extract.get("extraction_source", "vi_advisor")
            self._extract_sources = extract_sources
            plans[path_key] = build_vi_plan(path_key, extract["pseudo"], extract["subvi_info"])
            self.metrics.end_vi(t0)

        parse_results, parse_aggregate, parse_report = self._run_parse_agents(
            output_dir,
            index,
            pseudo_by_path,
            subvi_by_path,
        )
        result.parse_failed = sum(
            1
            for value in parse_results
            if value.status.value not in {"succeeded", "canceled"}
        )
        result.parallelism = dict(
            parse_aggregate.usage.get("parallelism", {})
        )
        result.agent_report_file = str(parse_report)

        # 依赖图必须等全部 subvi_info 齐备后再建，否则边会缺失
        graph = build_dependency_graph_from_subvi(index, subvi_by_path)
        parsed_dependencies = {str(Path(value.vi_path)).lower(): value.dependencies for value in parse_results}
        self._dependencies = {}
        for key in index.by_path:
            references = set(self._application.facts_access.subvi_references(
                str(index.by_path[key]), subvi_by_path.get(key, ""), parse_call_graph).callee_paths)
            references.update(parsed_dependencies.get(key, []))
            paths, unresolved = resolve_source_dependencies(references, index.by_path.values())
            self._dependencies[key] = paths, unresolved
            graph.edges[key] = [str(path).lower() for path in paths if str(path).lower() in index.by_path]
        node_keys = {key: NodeKey(key, "batch:" + str(index.root).lower())
                     for key in index.by_path}
        frontier = []
        for key, (paths, unresolved) in self._dependencies.items():
            node = node_keys[key]
            if key not in pseudo_by_path:
                frontier.append(PlanIssue(node, key, "extraction_unavailable"))
            frontier.extend(PlanIssue(node, reference, "unresolved_dependency")
                            for reference in unresolved)
            frontier.extend(PlanIssue(node, str(path), "out_of_index_dependency")
                            for path in paths if str(path).lower() not in node_keys)
        dependency_plan, scc_groups = plan_and_classify_dependency_graph(
            graph, index, node_keys, roots=list(node_keys.values()),
            frontier=frontier, pseudo_by_path=pseudo_by_path)
        scc_map = {str(p).lower(): g.group_id for g in scc_groups for p in g.vi_paths}
        preference = {str(Path(p).resolve()).lower(): n for n, p in enumerate(order_paths or [])}
        group_by_id = {group.group_id: group for group in scc_groups}
        ordered_groups = []
        for layer in dependency_plan.layers:
            ids = {scc_map[node.locator] for node in layer}
            ordered_groups.extend(sorted(ids, key=lambda gid: (
                min(preference.get(str(p).lower(), len(preference)) for p in group_by_id[gid].vi_paths),
                sorted(str(p).lower() for p in group_by_id[gid].vi_paths),
            )))
        # Current interfaces, including all SCC members, precede IR construction.
        from ..registry.sdk_bridge import sdk_from_registry
        from ..pipeline.subvi_cache import register_subvi_from_info
        self._current_sdk = sdk_from_registry(registry)
        if self._application.publication_service is not None:
            self._current_sdk = self._application.publication_service.private_sdk(self._current_sdk)
        for key in sorted(subvi_by_path):
            register_subvi_from_info(self._current_sdk, str(index.by_path[key]), subvi_by_path[key])

        lang_dir = code_dir(output_dir, target)
        lang_dir.mkdir(parents=True, exist_ok=True)
        cache_dir(output_dir).mkdir(parents=True, exist_ok=True)

        # —— Phase 2: current facts → whole-component decision → publication ——
        exports, qualified = {}, {}
        self._quality_config = CodeQualityGateConfig.from_env()
        ai_identity = ai_policy_identity(self.ai_runtime, quality_gate=self._quality_config)
        ai_identity["llm_codegen"] = bool(self.use_ai)
        ai_identity["run_golden"] = bool(self.run_golden)
        # Review policy is separate from proof; old entries must be reviewed again.
        ai_identity["strict_review"] = self._quality_config.strict_review
        component_groups = {
            frozenset(node_keys[str(path).lower()] for path in group.vi_paths): group.group_id
            for group in scc_groups
        }
        execution_order = tuple(
            tuple(node_keys[str(path).lower()] for path in group_by_id[gid].vi_paths)
            for gid in ordered_groups
        )

        self._committed_sdk = self._current_sdk
        self._active_component = None

        def convert_component_work(component, effects):
            gid = component_groups[frozenset(component.members)]
            members = sorted(group_by_id[gid].vi_paths, key=lambda p: str(p).lower())
            keys = {str(path).lower() for path in members}
            preparation_errors = {}
            for vi_path in members:
                key = str(vi_path).lower()
                if key not in pseudo_by_path:
                    continue
                try:
                    self._prepared[key] = self._prepare_one(
                        vi_path, target, output_dir, registry, index,
                        pseudo_by_path[key], subvi_by_path[key], plans[key], scc_groups,
                    )
                except Exception as exc:
                    preparation_errors[key] = exc
            intrinsic = {}
            external = set()
            for key in sorted(keys & self._prepared.keys()):
                facts = self._prepared[key]
                intrinsic[key] = member_facts(
                    source_identity=self._source_identities[key],
                    pseudo_hash=hashing.sha256_text(pseudo_by_path[key]),
                    subvi_hash=hashing.sha256_text(subvi_by_path[key]),
                    ir_hash=facts["ir_hash"], interface_hash=facts["interface_hash"],
                    semantic_hash=facts["semantic_hash"], semantic_state=facts["semantic_state"],
                    capability_strategy=plans[key].strategy.value, vi_mode=facts["module"].mode,
                    ai_identity=ai_identity,
                )
                external.update(set(facts["dep_keys"]) - keys)
            complete = len(intrinsic) == len(keys) and not preparation_errors
            # A partial SCC has no component identity, not a smaller valid graph.
            identity = component_identity(intrinsic, [
                (key, dep) for key in sorted(keys)
                for dep in graph.callees_of(key) if dep in keys
            ], {key: exports.get(key, "missing") for key in sorted(external)},
                target=target, generation_policy="batch_codegen", mode=self.mode, ai_identity=ai_identity) if complete else {}
            exported = identity.get("exported_dependency_fingerprint", "missing")
            deps_ready = complete and all(qualified.get(key, False) for key in external)
            decisions = {}
            for key in sorted(intrinsic) if complete else []:
                facts = self._prepared[key]
                dep_hashes = {dep: exported if dep in keys else exports.get(dep, "missing")
                              for dep in facts["dep_keys"]}
                context = {"dep_hashes": dep_hashes, **identity}
                self._component_context[key] = context
                decisions[key] = registry.check_freshness(
                    index.by_path[key], ir_hash=facts["ir_hash"],
                    interface_hash=facts["interface_hash"], semantic_hash=facts["semantic_hash"],
                    semantic_state=facts["semantic_state"], dep_keys=facts["dep_keys"],
                    source_identity=self._source_identities[key], generation_policy="batch_codegen",
                    mode=self.mode.value, **context,
                )
            reuse = (self._application.source_text_profile is None and not self.force and complete and deps_ready
                     and all(not self._prepared[key]["unresolved"] for key in intrinsic)
                     and all(decision.eligible for decision in decisions.values()))
            component_items = []
            for vi_path in members:
                key = str(vi_path).lower()
                if key not in pseudo_by_path:
                    continue
                task = batch_state.get(vi_path)
                task.touch(status=TaskStatus.RUNNING.value, attempts=task.attempts + 1)
                state_store.save(batch_state)
                t0 = self.metrics.begin_vi()
                try:
                    if key in preparation_errors:
                        raise preparation_errors[key]
                    if not complete:
                        item = BatchItemResult(vi_path=str(vi_path), status=TaskStatus.FAILED.value,
                            producer="failed", error_kind="component_preparation_failed",
                            message="component preparation incomplete; generation/publication withheld")
                    elif reuse:
                        rec = registry.get_by_path(vi_path)
                        if self._validation_suites is not None:
                            from ..validation.admission import observe_manifest
                            self._validation_observations[key] = observe_manifest(
                                str(vi_path), target.value, vi_to_function_name(vi_path, target),
                                rec.manifest, interface_hash=self._prepared[key]["interface_hash"])
                        item = BatchItemResult(vi_path=str(vi_path), status=TaskStatus.REUSED.value,
                            source_file=rec.source_file, header_file=rec.header_file or "",
                            artifact=rec.artifact, producer="reused", message="validated component reuse")
                        from ..artifacts import review_state
                        if review_state(item.artifact.get("code_review")) == "degraded":
                            item.message += "; generated-code review remains degraded"
                    else:
                        item = self._convert_one(
                            vi_path, target, output_dir, registry, index,
                            pseudo_by_path[key], subvi_by_path[key], plans[key], scc_groups, scc_map, lang_dir,
                        )
                        if not deps_ready or self._prepared[key]["unresolved"]:
                            item.artifact = reduce_artifact(target.value, {
                                **item.artifact, "lowering": "DEGRADED",
                            })
                            item.message += "; dependency proof unavailable"
                            if item.status != TaskStatus.FAILED.value:
                                item.status = (TaskStatus.DEGRADED.value if artifact_accepted(item.artifact["status"], self.mode)
                                               else TaskStatus.FAILED.value)
                                item.error_kind = "dependency_unavailable"
                    decision = decisions.get(key)
                    item.cache = {"candidate": key in candidates or bool(decision and decision.candidate),
                        "decision": ("validated_resume" if key in candidates else "registry_reused") if reuse else ("forced" if self.force else "rebuilt"),
                        "reasons": list(decision.reasons) if decision else ["preparation_failed"]}
                    if item.artifact and item.producer != "reused":
                        self._write_artifact_report(item, target, output_dir)
                except Exception as exc:
                    item = BatchItemResult(vi_path=str(vi_path), status=TaskStatus.FAILED.value,
                        message=str(exc), error_kind=type(exc).__name__, producer="failed")
                self.metrics.end_vi(t0)
                component_items.append(item)
            # No member gets a usable terminal identity until the entire SCC is published.
            component_ok = complete and deps_ready and all(not self._prepared[key]["unresolved"] for key in intrinsic) and all(
                item.status in {TaskStatus.SUCCESS.value, TaskStatus.DEGRADED.value, TaskStatus.REUSED.value}
                and artifact_accepted(item.artifact.get("status", "failed"), self.mode)
                for item in component_items)
            if component_ok:
                try:
                    if reuse:
                        registry.reuse_component_effects(keys, context=self._application.context,
                                                         component_effects=effects)
                    else:
                        registrations = [self._publication_facts(item, target, output_dir, subvi_by_path, scc_map)
                                         for item in component_items]
                        registry.register_many(registrations, component_members=keys,
                                               context=self._application.context, component_effects=effects)
                except Exception as exc:
                    component_ok = False
                    for item in component_items:
                        item.status, item.producer = TaskStatus.FAILED.value, "failed"
                        item.error_kind, item.message = "publication_failed", str(exc)
            for key in keys:
                exports[key], qualified[key] = exported, component_ok
            for item in component_items:
                key = str(Path(item.vi_path)).lower()
                result.items.append(item)
                self._tally_result(result, item.status, item.message)
                task = batch_state.get(Path(item.vi_path))
                task.touch(status=item.status, message=item.message, error_kind=item.error_kind,
                    source_file=item.source_file, artifact=item.artifact, producer=item.producer,
                    **(generation_context if component_ok else {}))
                state_store.save(batch_state)

        def convert_component(component):
            from ..sdk.component import ComponentEffects
            gid = component_groups[frozenset(component.members)]
            from ..application.context import AdmissionRejected
            try:
                effects = ComponentEffects(self._committed_sdk, self._application.context,
                                           group_by_id[gid].vi_paths)
            except AdmissionRejected as error:
                for vi_path in group_by_id[gid].vi_paths:
                    if str(vi_path).lower() in pseudo_by_path:
                        self._mark_failed(batch_state, vi_path, batch_state.get(vi_path),
                                          error, result, state_store, error_kind="CANCELED")
                return
            self._active_component = effects
            self._current_sdk = effects.working
            try:
                return convert_component_work(component, effects)
            finally:
                self._active_component = None
                # Keep the final detached working reference for the existing
                # manual stage-retry API. The next component uses committed SDK.
                effects.close()

        self._application.execute_dependency_plan(
            dependency_plan, convert_component, order=execution_order)

        self._write_capability_plans(plans, cache_dir(output_dir) / "capability_strategy.json")
        self._finalize(output_dir, result, batch_state, state_store, target, str(folder), registry)
        return result

    def _run_parse_agents(
        self,
        output_dir: Path,
        index,
        pseudo_by_path: dict[str, str],
        subvi_by_path: dict[str, str],
    ):
        """Parse extracted VIs in bounded workers before coordinator publication."""

        from ..agents.coordinator import AgentCoordinator
        from ..agents.contracts import AgentTaskContext, SubVIParseRequest

        agent_root = ensure_reports_dir(output_dir) / "agents"
        requests = []
        for position, path_key in enumerate(sorted(pseudo_by_path), start=1):
            vi_path = index.by_path.get(path_key, Path(path_key))
            requests.append(
                SubVIParseRequest(
                    context=AgentTaskContext(
                        run_id="batch-parse",
                        task_id="{:05d}-{}".format(position, vi_path.stem),
                        output_root=str(agent_root),
                        execution_mode="auto",
                    ),
                    vi_path=str(vi_path),
                    pseudo_code=pseudo_by_path[path_key],
                    subvi_info=subvi_by_path.get(path_key, ""),
                )
            )
        values, aggregate = AgentCoordinator(agent_root).parse_subvis(
            requests,
            execution_mode="auto",
        )
        report = ensure_reports_dir(output_dir) / "agent_parse_report.json"
        write_output_text(report,
            json.dumps(
                {
                    "aggregate": aggregate.to_dict(),
                    "results": [value.to_dict() for value in values],
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
        return values, aggregate, report

    def _prepare_one(self, vi_path, target, output_dir, registry, index,
                     pseudo, subvi_info, plan, scc_groups):
        """Build run-local facts once before the component reuse decision."""
        path_key = str(vi_path).lower()
        iface = parse_interface(subvi_info)
        dep_paths, unresolved = self._dependencies[path_key]
        dep_keys = [str(d).lower() for d in dep_paths]

        from ..ir.source_ledger import active_profile, check_frontend, check_normalization
        check_frontend(pseudo)
        raw = parse_raw_output(vi_path, pseudo, subvi_info)
        internal = self._application.facts_access.normalize(raw, normalize_advisor_output)
        check_normalization(pseudo, internal.pseudo)
        if active_profile() is not None:
            from dataclasses import replace
            internal = replace(internal, pseudo=pseudo)

        use_semantic = PipelineStage.SEMANTIC.value in plan.pipeline
        semantic_doc = None
        if use_semantic:
            semantic_doc = self._material_recipe(vi_path, 'batch.semantic-document', registry, target,
                lambda: dict(internal=internal, plan=plan), lambda: self._stage_retry('semantic',
                lambda: _producer_call("batch.semantic-document",
                    lambda: build_semantic_document(internal, ai_fn=self._ai_fn,
                        **({"facts_access": self._application.facts_access}
                           if build_semantic_document is _NATIVE_BUILD_SEMANTIC_DOCUMENT
                           and build_semantic_document.__code__ is _NATIVE_BUILD_SEMANTIC_DOCUMENT_CODE else {})),
                    lambda: dict(internal=internal, ai_configured=self._ai_fn is not None,
                                 plan=plan)),
                max_attempts=self.max_retries if self.use_ai else 1,
                on_retry=lambda n, e: self._on_retry(n, e),
            ))
            save_semantic_json(semantic_doc, semantic_dir(output_dir) / f"{internal_artifact_key(vi_path)}.semantic.json")

        strategy = scc_strategy_for_vi(path_key, scc_groups)
        from ..pipeline.ir_stage import _NATIVE_BUILD_MODULE, build_module_from_pseudo
        from ..registry.sdk_bridge import sdk_from_registry

        # Interfaces come from this run's complete extraction, not stale entries.
        sdk = self._current_sdk
        module = self._material_recipe(vi_path, 'batch.ir', registry, target,
            lambda: dict(pseudo=internal.pseudo, subvi_info=internal.subvi_info, strategy=strategy),
            lambda: build_module_from_pseudo(
            vi_path,
            internal.pseudo,
            internal.subvi_info,
            sdk,
            scc_strategy=strategy,
            **({'facts_access': self._application.facts_access}
               if build_module_from_pseudo is _NATIVE_BUILD_MODULE else {}),
        ))
        module.capability_strategy = plan.strategy.value
        sources = getattr(self, "_extract_sources", {})
        module.extraction_source = sources.get(path_key, "vi_advisor")

        if semantic_doc:
            module = apply_semantic_to_ir(module, semantic_doc)

        ir_hash = compute_ir_hash(module)
        interface_hash = iface.interface_hash
        semantic_hash = semantic_doc.semantic_hash if semantic_doc else hashing.stable_json_hash({"semantic": "not_run"})
        semantic_state = "contributed" if semantic_doc and semantic_doc.bindings else ("empty" if semantic_doc else "not_run")
        return {
            "module": module, "sdk": sdk, "strategy": strategy,
            "use_semantic": use_semantic, "ir_hash": ir_hash,
            "interface_hash": interface_hash, "semantic_hash": semantic_hash,
            "semantic_state": semantic_state, "dep_paths": dep_paths,
            "dep_keys": sorted(set(dep_keys)), "unresolved": unresolved,
        }

    def _convert_one(self, vi_path, target, output_dir, registry, index,
                     pseudo, subvi_info, plan, scc_groups, scc_map, lang_dir) -> BatchItemResult:
        """Generate from already prepared facts; the component owns reuse/publication."""
        path_key = str(vi_path).lower()
        facts = self._prepared[path_key]
        module, sdk = facts["module"], facts["sdk"]
        strategy, use_semantic = facts["strategy"], facts["use_semantic"]
        ir_hash, interface_hash = facts["ir_hash"], facts["interface_hash"]
        semantic_hash = facts["semantic_hash"]
        dep_paths = facts["dep_paths"]
        context = self._component_context[path_key]
        dep_hashes = context["dep_hashes"]

        if not pseudo:
            return BatchItemResult(
                vi_path=str(vi_path), status=TaskStatus.FAILED.value,
                message="empty pseudo", error_kind="extract",
            )

        if plan.strategy == ConversionStrategy.MANUAL_REVIEW:
            self.metrics.metrics.manual_review += 1
            return BatchItemResult(
                vi_path=str(vi_path),
                status=TaskStatus.SKIPPED.value,
                message=plan.notes,
                capability_strategy=plan.strategy.value,
                pipeline=plan.pipeline,
            )

        ir_path = self._save_ir(output_dir, vi_path, module)
        subvis = registry.lookup_many(dep_paths)

        quality_report: dict | None = None
        lowering_report = None

        def _generate():
            codegen_facts = ({"facts_access": self._application.facts_access}
                             if generate_from_ir is _NATIVE_GENERATE_FROM_IR
                             and generate_from_ir.__code__ is _NATIVE_GENERATE_FROM_IR_CODE else {})
            return generate_from_ir(
                module, subvis, target,
                use_llm=self.use_ai, ai_client=self.ai_client, sdk=sdk, **codegen_facts,
            )

        source_content, header_content, quality_report, lowering_report = self._material_recipe(vi_path, 'codegen.request', registry, target,
            lambda: dict(module=module, subvis=subvis, target=target),
            lambda: self._stage_retry('codegen',
            _generate,
            max_attempts=self.max_retries,
            on_retry=lambda n, e: self._on_retry(n, e),
        ))
        quality_arguments = dict(
            vi_name=vi_path.stem,
            vi_path=vi_path,
            target=target.value,
            source=source_content,
            output_dir=output_dir,
            interface={
                "terminals": [
                    {
                        "name": terminal.name,
                        "direction": terminal.direction.value,
                        "type": terminal.lv_type.kind.value,
                    }
                    for terminal in module.terminals
                ]
            },
            quality_report=quality_report or {},
            lowering_report=lowering_report,
            config=self._quality_config,
        )
        quality_gate = self._material_recipe(vi_path, 'quality.post-codegen', registry, target,
            lambda: dict(quality_arguments, vi_path=str(vi_path), output_dir=str(output_dir)),
            lambda: run_code_quality_gate(**quality_arguments, ai_client=self.ai_client,
                ai_runtime=self.ai_runtime, stage_attempt=self._application.attempt))
        source_content = quality_gate.source
        from ..ir.source_ledger import check_result
        check_result(module, quality_report, source_content, header_content)
        if quality_report:
            quality_report["code_agents"] = {
                "report_file": quality_gate.report_file,
                "accepted_optimization": quality_gate.accepted_optimization,
                "review": quality_gate.review.to_dict() if quality_gate.review else None,
            }
            save_quality_report(
                quality_report,
                quality_dir(output_dir) / f"{internal_artifact_key(vi_path)}.quality_report.json",
            )
        if lowering_report and lowering_report.has_unlowered:
            save_lowering_report(
                lowering_report,
                lowering_dir(output_dir) / f"{internal_artifact_key(vi_path)}.lowering.json",
            )
        _producer_artifact("batch.artifact", lambda: dict(
            vi_path=_producer_locator(vi_path), target=target, source=source_content,
            header=header_content, quality_report=quality_report, lowering=lowering_report,
            quality_gate=quality_gate, output_dir=_producer_locator(lang_dir),
            extraction_source=_producer_extraction_source(module), plan=plan,
        ))
        source_file, header_file = self._write_sources(
            vi_path, target, lang_dir, source_content, header_content,
        )
        if getattr(module, '_source_text_profile', None) is not None:
            facts['source_ledger_artifact'] = (quality_report, source_content, header_content,
                                              source_file, header_file)
            self._check_source_ledger_artifact(facts)
        if self._validation_suites is not None:
            from ..validation.admission import observe_generated
            self._validation_observations[path_key] = observe_generated(
                str(vi_path), target.value, vi_to_function_name(vi_path, target),
                source_file.name, source_content, header_name=header_file.name if header_file else "",
                header=header_content or "", interface_hash=interface_hash)

        golden_passed: bool | None = None
        status = TaskStatus.SUCCESS.value
        message = f"strategy={plan.strategy.value} semantic={use_semantic}"
        error_kind = ""

        if quality_report and quality_report.get("lowering_status") == "DEGRADED":
            n_unlowered = len(quality_report.get("unsupported", []))
            if self.mode.fail_on_unlowered():
                status = TaskStatus.FAILED.value
                error_kind = "unlowered"
                message = (
                    f"unlowered ({n_unlowered}) not allowed in {self.mode.value} mode; "
                    f"strategy={plan.strategy.value}"
                )
            else:
                status = TaskStatus.DEGRADED.value
                message = (
                    f"unlowered ({n_unlowered}); strategy={plan.strategy.value} "
                    f"semantic={use_semantic}"
                )
        if target == TargetLanguage.C and (quality_report or {}).get("lowering_status") == "NOT_VERIFIED":
            status = TaskStatus.DEGRADED.value
            message = "C generated; lowering not fully verified; compile/runtime/behavior not run"
        if quality_gate.blocked:
            status = TaskStatus.FAILED.value
            error_kind = "code_review"
            message = "strict generated-code review failed; deterministic baseline retained"
        elif quality_gate.degraded and status == TaskStatus.SUCCESS.value:
            status = TaskStatus.DEGRADED.value
            message = "generated-code review reported warnings; {}".format(message)

        if self.run_golden and status != TaskStatus.FAILED.value:
            try:
                golden_result = self._stage_retry('golden',
                    lambda: run_golden_for_vi(
                        GoldenCase(vi_path=str(vi_path), inputs={}, expected_outputs={}),
                        run_code_fn=noop_code_runner,
                        generated_signature=subvi_info,
                    ),
                    max_attempts=self.max_retries,
                    on_retry=lambda n, e: self._on_retry(n, e),
                )
                golden_passed = golden_result.passed
                if golden_passed:
                    self.metrics.metrics.golden_pass += 1
                elif status == TaskStatus.SUCCESS.value:
                    self.metrics.metrics.golden_fail += 1
                    status = TaskStatus.PARTIAL_SUCCESS.value
                    message = f"codegen ok; golden: {golden_result.message}"
                else:
                    self.metrics.metrics.golden_fail += 1
                    message = f"{message}; golden: {golden_result.message}"
            except Exception as exc:
                self.metrics.metrics.golden_fail += 1
                if status == TaskStatus.SUCCESS.value:
                    status = TaskStatus.PARTIAL_SUCCESS.value
                    message = f"codegen ok; golden error: {exc}"
                else:
                    message = f"{message}; golden error: {exc}"
        else:
            self.metrics.metrics.golden_skipped += 1

        from ..pipeline.validate import validate_python_file
        syntax = "not_run"
        if target == TargetLanguage.PYTHON:
            syntax = "passed" if validate_python_file(source_file).get("syntax_ok") else "failed"
        artifact = reduce_artifact(target.value, {
            "generated": True, "source_file": str(source_file),
            "header_file": str(header_file) if header_file else "",
            "readability": quality_gate.readability,
            "contract": quality_gate.readability.get("contract", {}),
            "syntax": syntax, "lowering": (quality_report or {}).get("lowering_status", "NOT_VERIFIED"),
            "compile": "not_run", "runtime": "not_run", "behavior": "not_verified",
        })
        # Persist review facts in the envelope, without inventing proof-stage failures.
        artifact["code_review"] = {
            "review": quality_gate.review.to_dict() if quality_gate.review else None,
            "degraded": quality_gate.degraded, "blocked": quality_gate.blocked,
            "report_file": quality_gate.report_file,
        }
        if not artifact_accepted(artifact["status"], self.mode):
            status, error_kind = TaskStatus.FAILED.value, "artifact_policy"
            message = "{}: {}".format(self.mode.value, ", ".join(artifact["reasons"]))
        elif status != TaskStatus.FAILED.value:
            if golden_passed is False:
                status = TaskStatus.PARTIAL_SUCCESS.value
            elif status == TaskStatus.SUCCESS.value and artifact["status"] != "succeeded":
                status = TaskStatus.DEGRADED.value
        facts["ir_file"] = str(ir_path)
        self._check_source_ledger_artifact(facts)
        if self._application.publication_service is not None:
            self._application.capture_generated_bundle(
                vi_path, (target,),
                source_content if target is TargetLanguage.PYTHON else None,
                source_content if target is TargetLanguage.C else None,
                header_content, status == TaskStatus.FAILED.value)

        return BatchItemResult(
            vi_path=str(vi_path),
            status=status,
            source_file=str(source_file),
            header_file=str(header_file) if header_file else "",
            message=message,
            error_kind=error_kind,
            extraction_source=module.extraction_source,
            scc_group=scc_map.get(path_key, ""),
            scc_strategy=strategy,
            vi_mode=module.mode,
            capability_strategy=plan.strategy.value,
            pipeline=plan.pipeline,
            golden_passed=golden_passed,
            artifact=artifact,
            producer="failed" if status == TaskStatus.FAILED.value else "generated",
        )

    @staticmethod
    def _check_source_ledger_artifact(facts):
        from ..ir.source_ledger import SourceLedgerError, check_result
        artifact = facts.get('source_ledger_artifact')
        if artifact is not None:
            quality, source, header, path, header_path = artifact
            if path.read_bytes() != source.encode('utf-8') or (
                    header_path is not None and header_path.read_bytes() != header.encode('utf-8')):
                raise SourceLedgerError('generated file bytes changed before final recording')
            check_result(facts['module'], quality, source, header)

    def _write_artifact_report(self, item, target, output_dir):
        vi_path = Path(item.vi_path)
        report = ensure_reports_dir(output_dir) / "artifacts" / "{}.{}.json".format(internal_artifact_key(vi_path), target.value)
        item.artifact["report_file"] = str(report)
        atomic_write_text(report, json.dumps({"schema_version": 1, "vi_path": str(vi_path),
            "target": target.value, "artifact": item.artifact}, ensure_ascii=False, indent=2))
        return report

    def _publication_facts(self, item, target, output_dir, subvi_by_path, scc_map):
        from .freshness import build_manifest
        vi_path = Path(item.vi_path)
        key = str(vi_path).lower()
        facts = self._prepared[key]
        self._check_source_ledger_artifact(facts)
        report = Path(item.artifact["report_file"])
        manifest = build_manifest(target.value, item.source_file,
            item.header_file or None, ir=facts["ir_file"], report=report,
            extraction=extract_record_path(output_dir, vi_path))
        return dict(vi_path=vi_path, source_file=Path(item.source_file),
            header_file=Path(item.header_file) if item.header_file else None,
            signature=subvi_by_path[key], pseudo_file=extract_record_path(output_dir, vi_path),
            ir_file=Path(facts["ir_file"]), ir_hash=facts["ir_hash"],
            interface_hash=facts["interface_hash"], semantic_hash=facts["semantic_hash"],
            semantic_state=facts["semantic_state"], source_identity=self._source_identities[key],
            artifact=item.artifact, manifest=manifest, generation_policy="batch_codegen", mode=self.mode.value,
            scc_group=scc_map.get(key), scc_strategy=facts["strategy"], vi_mode=facts["module"].mode,
            capability_strategy=item.capability_strategy, **self._component_context[key])

    def _mark_failed(self, batch_state, vi_path, task, exc, result, state_store, error_kind=""):
        """extract 阶段失败：立刻落盘 state，避免中断后状态卡在 RUNNING。"""
        msg = str(exc)
        task.touch(status=TaskStatus.FAILED.value, message=msg, error_kind=error_kind or type(exc).__name__)
        state_store.save(batch_state)
        result.items.append(BatchItemResult(
            vi_path=str(vi_path),
            status=TaskStatus.FAILED.value,
            message=msg,
            error_kind=task.error_kind,
            attempts=task.attempts,
        ))
        self._tally_result(result, TaskStatus.FAILED.value, msg)

    def _tally_result(self, result: BatchResult, status: str, message: str = "") -> None:
        """把单条 status 累加到 BatchResult 计数器（与 RunMetrics 字段对齐）。"""
        if status == TaskStatus.SUCCESS.value:
            result.success += 1
            result.converted += 1
        elif status == TaskStatus.DEGRADED.value:
            result.degraded += 1
            result.converted += 1
        elif status == TaskStatus.PARTIAL_SUCCESS.value:
            result.partial_success += 1
            result.converted += 1
        elif status == TaskStatus.REUSED.value:
            result.reused += 1
        elif status == TaskStatus.SKIPPED.value:
            result.skipped += 1
        elif status == TaskStatus.FAILED.value:
            result.failed += 1
            result.record_failure(message)
            self.metrics.metrics.record_failure(message)

    def _on_retry(self, attempt: int, exc: BaseException) -> None:
        self.metrics.metrics.retry_total += 1

    def _enrich_item(
        self,
        item: BatchItemResult,
        vi_path: Path,
        target: TargetLanguage,
        registry: ConversionRegistry | None = None,
    ) -> BatchItemResult:
        """补齐报告字段（函数名、extraction_source、源文件路径）。"""
        item.vi_name = vi_path.stem
        item.function_name = vi_to_function_name(vi_path, target)
        path_key = str(vi_path).lower()
        if not item.extraction_source:
            item.extraction_source = getattr(self, "_extract_sources", {}).get(path_key, "")
        if registry and not item.source_file and item.status not in (
            TaskStatus.FAILED.value,
        ):
            rec = registry.get_by_path(vi_path)
            if rec:
                item.source_file = rec.source_file
                item.header_file = rec.header_file or ""
        return item

    def _save_conversion_records(
        self,
        output_dir: Path,
        target: TargetLanguage,
        root: str,
        items: list[BatchItemResult],
    ) -> None:
        book = ConversionRecordBook(output_dir, target, root=root)
        for item in items:
            book.add_from_batch_item(Path(item.vi_path), item, item.extraction_source)
        book.save()

    def _save_run_config(self, output_dir: Path, target: TargetLanguage, root: str) -> None:
        cfg = self.config or ConversionConfig(target=target, output_dir=output_dir)
        payload = {**cfg.to_dict(), "root": root}
        ensure_reports_dir(output_dir)
        write_output_text(report_path(output_dir, "conversion_config.json"),
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8",
        )

    def _finalize(
        self,
        output_dir,
        result,
        batch_state,
        state_store,
        target: TargetLanguage,
        root: str,
        registry: ConversionRegistry | None = None,
    ) -> None:
        """收尾：补齐 items、写 conversion records / config / metrics / batch_report。"""
        state_store.save(batch_state)
        result.dialogs_dismissed = BatchResult._dialogs_dismissed_count()
        reg = registry or ConversionRegistry(output_dir, target)
        for item in result.items:
            self._enrich_item(item, Path(item.vi_path), target, reg)
        if self._validation_suites is not None:
            from ..validation.admission import CandidateObservation, batch_preflight
            observations = [self._validation_observations.get(str(item.vi_path).lower(),
                CandidateObservation(item.vi_path, target.value, item.function_name))
                for item in result.items]
            result.validation_preflight = batch_preflight(self._validation_suites, observations)
        self._save_conversion_records(output_dir, target, root, result.items)
        self._save_run_config(output_dir, target, root)
        m = self.metrics.metrics
        m.total_vis = result.total
        m.success = result.success
        m.degraded = result.degraded
        m.partial_success = result.partial_success
        m.reused = result.reused
        m.failed = result.failed
        m.skipped = result.skipped
        m.failure_reasons = dict(result.failure_reasons)
        m.ai_calls = self.ai_client.call_count
        m.ai_success = self.ai_client.success_count
        m.ai_fail = self.ai_client.fail_count
        ensure_reports_dir(output_dir)
        self.metrics.save(report_path(output_dir, "metrics.json"))
        write_output_text(report_path(output_dir, "batch_report.json"),
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8",
        )

    def _extract_one(self, vi_path, target, output_dir, registry):
        """
        抽取伪代码：优先 registry 缓存 → vi_advisor COM → 旁路 fixture。
        非 force 时复用已有 extract，减少 LabVIEW 往返。
        """
        pre = check_before_extract(Path(vi_path))
        if not pre.ok and pre.error is not None:
            self._save_extract_record(
                output_dir, vi_path, "", "", "failed", errors=[pre.error.message],
            )
            raise pre.error

        if not self.force:
            rec = registry.get_by_path(vi_path)
            paths = [extract_record_path(output_dir, vi_path)]
            if rec and rec.pseudo_file:
                paths.append(Path(rec.pseudo_file))
            for path in dict.fromkeys(paths):
                cached = self._load_extract_record(path, vi_path)
                if cached:
                    post = check_after_extract(Path(vi_path), cached.get("pseudo", ""))
                    if post.ok:
                        return {**cached, "extraction_source": "cache"}
        task = ConversionTask(vi_path=vi_path, target=target, output_dir=output_dir)
        extract = self._application.owner_call(getattr(self.agent, 'client', None), lambda: self.agent.extract(task))
        post = check_after_extract(
            Path(vi_path), extract.pseudo_code, errors=extract.errors,
        )
        if not post.ok and post.error is not None:
            self._save_extract_record(
                output_dir, vi_path, "", extract.subvi_info, "failed",
                errors=[post.error.message, *extract.errors],
            )
            raise post.error
        if extract.pseudo_code:
            self._save_extract_record(
                output_dir, vi_path, extract.pseudo_code, extract.subvi_info, "vi_advisor",
            )
            return {
                "pseudo": extract.pseudo_code,
                "subvi_info": extract.subvi_info,
                "extraction_source": "vi_advisor",
            }
        fixture = self._load_fixture_pseudo(vi_path)
        if fixture:
            self._save_extract_record(
                output_dir, vi_path, fixture["pseudo"], fixture["subvi_info"], "fixture",
            )
            return {**fixture, "extraction_source": "fixture"}
        detail = "; ".join(extract.errors) if extract.errors else (
            "get_labview_vi_content returned empty (COM tool ran, result terminal blank)"
        )
        self._save_extract_record(
            output_dir, vi_path, "", extract.subvi_info, "failed",
            errors=extract.errors,
        )
        raise ExtractError(
            code=ExtractErrorCode.LV_EMPTY_RESULT,
            message=detail,
            vi_path=str(vi_path),
        )

    def _load_extract_record(self, path: Path, vi_path=None) -> dict[str, str] | None:
        if vi_path is None:
            return None  # Legacy records are diagnostic only, never source-bound evidence.
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if validate_extraction_record(data, vi_path).eligible:
                return {"pseudo": data["pseudo_code"], "subvi_info": data["subvi_info"]}
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None

    def _load_fixture_pseudo(self, vi_path: Path) -> dict[str, str] | None:
        """Dev/test only: sibling pseudo/<stem>.extract.json when COM fails."""
        extract_path = vi_path.parent / "pseudo" / f"{vi_path.stem}.extract.json"
        if extract_path.exists():
            data = json.loads(extract_path.read_text(encoding="utf-8"))
            return {"pseudo": data.get("pseudo", ""), "subvi_info": data.get("subvi_info", "")}
        pseudo_path = vi_path.parent / "pseudo" / f"{vi_path.stem}.pseudo.py"
        if not pseudo_path.exists():
            return None
        subvi_info = ""
        meta_path = vi_path.parent / "pseudo" / f"{vi_path.stem}.meta.json"
        if meta_path.exists():
            subvi_info = json.loads(meta_path.read_text(encoding="utf-8")).get("subvi_info", "")
        return {"pseudo": pseudo_path.read_text(encoding="utf-8"), "subvi_info": subvi_info}

    def _save_extract_record(
        self, output_dir, vi_path, pseudo, subvi_info, source: str,
        errors: list[str] | None = None,
    ) -> Path:
        """落盘 extract 产物，供 resume 与 registry.pseudo_file 指向。"""
        pseudo_dir(output_dir).mkdir(parents=True, exist_ok=True)
        path = extract_record_path(output_dir, vi_path)
        identity = getattr(self, "_source_identities", {}).get(str(vi_path).lower())
        if identity is not None and source != "fixture":
            payload = make_extraction_record(vi_path, pseudo, subvi_info, producer=source,
                source_identity=identity)
        else:
            payload = {"vi_path": str(vi_path), "pseudo_code": pseudo, "subvi_info": subvi_info}

        payload["extraction_source"] = source
        payload["pseudo"] = pseudo  # Read-only compatibility for older report consumers.
        if errors:
            payload["errors"] = errors
        atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
        return path

    def _write_capability_plans(self, plans: dict, path: Path) -> None:
        payload = {
            k: {"features": v.features, "strategy": v.strategy.value, "pipeline": v.pipeline, "notes": v.notes}
            for k, v in plans.items()
        }
        write_output_text(path, json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _save_ir(self, output_dir, vi_path, module):
        ir_dir(output_dir).mkdir(parents=True, exist_ok=True)
        ir_path = ir_dir(output_dir) / f"{internal_artifact_key(vi_path)}.ir.json"
        atomic_write_text(ir_path, json.dumps(module_to_dict(module), ensure_ascii=False, indent=2))
        return ir_path

    def _write_sources(self, vi_path, target, lang_dir, source_content, header_content):
        from ..types.naming import vi_to_function_name, vi_to_module_name

        if target == TargetLanguage.PYTHON:
            source = lang_dir / f"{vi_to_module_name(vi_path)}.py"
            claim_artifact_paths(lang_dir.parent, vi_path, [source])
            atomic_write_text(source, source_content)
            return source, None
        fn = vi_to_function_name(vi_path, TargetLanguage.C)
        header = lang_dir / f"{fn}.h"
        source = lang_dir / f"{fn}.c"
        claim_artifact_paths(lang_dir.parent, vi_path, [source, header])
        atomic_write_text(header, header_content or "")
        atomic_write_text(source, source_content)
        return source, header
