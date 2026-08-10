"""
批量转换编排：容错、重试、断点续跑、指标落盘。

两阶段设计——先全量 extract 再建依赖序 codegen——避免「父 VI 先于子 VI」导致的签名缺失。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from ..ai.semantic_adapter import make_ai_semantic_fn
from ..ai.service import resolve_ai_client
from ..bridge.agent import ConversionTask, LvTransAgent, TargetLanguage
from ..bridge.extract_guard import check_after_extract, check_before_extract
from ..common.exceptions import ExtractError, ExtractErrorCode
from ..capability.strategy import ConversionStrategy, PipelineStage, build_vi_plan
from ..codegen import generate_from_ir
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
from ..graph.interface_parser import parse_interface
from ..ir.serialize import compute_ir_hash, module_to_dict
from ..registry import ConversionRegistry
from ..semantic.document import build_semantic_document, save_semantic_json
from ..semantic.merge import apply_semantic_to_ir
from ..conversion_config import ConversionConfig
from ..conversion_record import ConversionRecordBook
from ..lowering.mode import ConversionMode
from ..lowering.report import save_lowering_report
from ..pipeline.code_quality_gate import run_code_quality_gate
from ..output_layout import (
    cache_dir,
    code_dir,
    ensure_reports_dir,
    extract_record_path,
    ir_dir,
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
        return {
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


class BatchConverter:
    """
    目录级批量转换入口。

    流程：discover →（可跳过已完成）extract → 依赖拓扑/SCC 排序 → codegen → registry 登记。
    force/resume/max_retries 控制是否打 LabVIEW、是否断点续跑、瞬时失败是否重试。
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
    ):
        self.config = config
        self.agent = agent or LvTransAgent()
        # config 优先：CLI/JSON 统一入口，避免散落参数与配置不一致
        self.force = force if config is None else config.force
        self.resume = resume if config is None else config.resume
        self.max_retries = max_retries if config is None else config.max_retries
        self.run_golden = run_golden if config is None else config.run_golden
        if config is not None:
            use_ai = config.use_ai
        self.ai_client = resolve_ai_client(use_ai=use_ai)
        self.use_ai = self.ai_client.enabled if use_ai is None else bool(use_ai)
        self._ai_fn = make_ai_semantic_fn(self.ai_client) if self.use_ai else None
        self.mode = config.mode if config is not None else ConversionMode.DEV
        self.metrics = MetricsCollector()

    def convert_folder(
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
            Lowercased resolved paths already converted (e.g. by TopologyConverter).
            Skipped at extract and codegen — recorded as REUSED, no LabVIEW call.
        order_paths:
            Preferred conversion order (guide Kahn order). Remaining VIs append.
            有外部序时优先用；否则用拓扑层 flatten，保证 callee 先于 caller。
        """
        folder = folder.resolve()
        output_dir = output_dir.resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        skip_path_keys = skip_path_keys or set()

        state_store = BatchStateStore(output_dir)
        batch_state = state_store.load(str(folder), target.value, str(output_dir))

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
        # Paths already counted as REUSED (topology or resume) — skip codegen loop.
        already_recorded: set[str] = set()

        # —— Phase 1: extract（收集伪代码与接口，不写业务代码）——
        for vi_path in index.all_paths():
            path_key = str(vi_path).lower()
            task = batch_state.get(vi_path)

            # Topology / SDK already produced this VI — no extract, no codegen.
            if path_key in skip_path_keys:
                rec = registry.get_by_path(vi_path)
                item = BatchItemResult(
                    vi_path=str(vi_path),
                    status=TaskStatus.REUSED.value,
                    source_file=rec.source_file if rec else "",
                    message="skipped — converted by TopologyConverter",
                    attempts=task.attempts,
                )
                result.items.append(item)
                self._tally_result(result, TaskStatus.REUSED.value)
                task.touch(
                    status=TaskStatus.REUSED.value,
                    source_file=item.source_file,
                    message=item.message,
                )
                state_store.save(batch_state)
                already_recorded.add(path_key)
                continue

            if self.resume and not self.force and batch_state.is_done(vi_path):
                rec = registry.get_by_path(vi_path)
                status = task.status
                result.items.append(BatchItemResult(
                    vi_path=str(vi_path),
                    status=status,
                    source_file=rec.source_file if rec else "",
                    message="resumed — skipped (already done)",
                    attempts=task.attempts,
                ))
                self._tally_result(result, status)
                already_recorded.add(path_key)
                continue

            t0 = self.metrics.begin_vi()
            task.touch(status=TaskStatus.RUNNING.value)
            state_store.save(batch_state)

            try:
                extract = with_retry(
                    lambda: self._extract_one(vi_path, target, output_dir, registry),
                    max_attempts=self.max_retries,
                    on_retry=lambda n, e: self._on_retry(n, e),
                )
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
        scc_groups = find_scc_groups(graph, index, pseudo_by_path)
        scc_map = {str(p).lower(): g.group_id for g in scc_groups for p in g.vi_paths}
        if order_paths is not None:
            order = [Path(p).resolve() for p in order_paths if str(Path(p).resolve()).lower() in pseudo_by_path]
            seen_order = {str(p).lower() for p in order}
            for vi_path in index.all_paths():
                if str(vi_path).lower() not in seen_order and str(vi_path).lower() in pseudo_by_path:
                    order.append(vi_path)
        else:
            order = flatten_layers(topological_layers(graph, index, scc_groups))

        lang_dir = code_dir(output_dir, target)
        lang_dir.mkdir(parents=True, exist_ok=True)
        cache_dir(output_dir).mkdir(parents=True, exist_ok=True)

        # —— Phase 2: codegen（按序；子 VI 登记进 registry 后父 VI 才能 lookup）——
        for vi_path in order:
            path_key = str(vi_path).lower()
            # Already REUSED during extract (topology skip / resume).
            if path_key in already_recorded:
                continue
            if path_key not in pseudo_by_path:
                continue

            task = batch_state.get(vi_path)
            if self.resume and not self.force and batch_state.is_done(vi_path):
                continue

            t0 = self.metrics.begin_vi()
            task.touch(status=TaskStatus.RUNNING.value, attempts=task.attempts + 1)
            state_store.save(batch_state)

            try:
                item = self._convert_one(
                    vi_path, target, output_dir, registry, index,
                    pseudo_by_path[path_key], subvi_by_path[path_key],
                    plans[path_key], scc_groups, scc_map, lang_dir,
                )
            except Exception as exc:
                item = BatchItemResult(
                    vi_path=str(vi_path),
                    status=TaskStatus.FAILED.value,
                    message=str(exc),
                    error_kind=type(exc).__name__,
                    attempts=task.attempts,
                )

            self.metrics.end_vi(t0)
            result.items.append(item)
            self._tally_result(result, item.status, item.message)
            task.touch(
                status=item.status,
                message=item.message,
                error_kind=item.error_kind,
                source_file=item.source_file,
                attempts=task.attempts,
            )
            state_store.save(batch_state)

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
        report.write_text(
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

    def _convert_one(self, vi_path, target, output_dir, registry, index,
                     pseudo, subvi_info, plan, scc_groups, scc_map, lang_dir) -> BatchItemResult:
        """单 VI：语义 → IR → stale 检查 → 生成 → registry 登记。"""
        path_key = str(vi_path).lower()
        iface = parse_interface(subvi_info)
        dep_paths = resolve_callees(parse_call_graph(subvi_info), index, vi_path)
        dep_keys = [str(d).lower() for d in dep_paths]

        raw = parse_raw_output(vi_path, pseudo, subvi_info)
        internal = normalize_advisor_output(raw)

        use_semantic = PipelineStage.SEMANTIC.value in plan.pipeline
        semantic_doc = None
        if use_semantic:
            semantic_doc = with_retry(
                lambda: build_semantic_document(internal, ai_fn=self._ai_fn),
                max_attempts=self.max_retries if self.use_ai else 1,
                on_retry=lambda n, e: self._on_retry(n, e),
            )
            save_semantic_json(semantic_doc, semantic_dir(output_dir) / f"{vi_path.stem}.semantic.json")

        strategy = scc_strategy_for_vi(path_key, scc_groups)
        from ..pipeline.ir_stage import build_module_from_pseudo
        from ..registry.sdk_bridge import sdk_from_registry

        # registry → SDK：让 codegen 看到本批已转换子 VI 的签名
        sdk = sdk_from_registry(registry)
        module = build_module_from_pseudo(
            vi_path,
            internal.pseudo,
            internal.subvi_info,
            sdk,
            scc_strategy=strategy,
        )
        module.capability_strategy = plan.strategy.value
        sources = getattr(self, "_extract_sources", {})
        module.extraction_source = sources.get(path_key, "vi_advisor")

        if semantic_doc:
            module = apply_semantic_to_ir(module, semantic_doc)

        ir_hash = compute_ir_hash(module)
        interface_hash = iface.interface_hash
        semantic_hash = semantic_doc.semantic_hash if semantic_doc else ""
        dep_hashes = {
            dk: registry.get_by_path(index.by_path[dk]).record_hash
            for dk in dep_keys
            if dk in index.by_path and registry.get_by_path(index.by_path[dk])
        }

        # IR/接口/语义/依赖任一变化才重生成；否则 REUSED 省 COM/AI/写盘
        if not self.force and not registry.is_stale(
            vi_path, ir_hash=ir_hash, interface_hash=interface_hash,
            semantic_hash=semantic_hash, dep_keys=dep_keys,
        ):
            rec = registry.get_by_path(vi_path)
            return BatchItemResult(
                vi_path=str(vi_path),
                status=TaskStatus.REUSED.value,
                source_file=rec.source_file if rec else "",
                message="ir+semantic+deps up to date",
                scc_group=scc_map.get(path_key, ""),
                scc_strategy=strategy,
                vi_mode=rec.vi_mode if rec else "function",
                capability_strategy=plan.strategy.value,
                pipeline=plan.pipeline,
            )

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
            nonlocal quality_report, lowering_report
            source_content, header_content, quality_report, lowering_report = generate_from_ir(
                module, subvis, target,
                use_llm=self.use_ai, ai_client=self.ai_client,
            )
            return source_content, header_content

        source_content, header_content = with_retry(
            _generate,
            max_attempts=self.max_retries,
            on_retry=lambda n, e: self._on_retry(n, e),
        )
        quality_gate = run_code_quality_gate(
            vi_name=vi_path.stem,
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
            ai_client=self.ai_client,
        )
        source_content = quality_gate.source
        if quality_report:
            quality_report["code_agents"] = {
                "report_file": quality_gate.report_file,
                "accepted_optimization": quality_gate.accepted_optimization,
                "review": quality_gate.review.to_dict() if quality_gate.review else None,
            }
            save_quality_report(
                quality_report,
                quality_dir(output_dir) / f"{vi_path.stem}.quality_report.json",
            )
        if lowering_report and lowering_report.has_unlowered:
            save_lowering_report(
                lowering_report,
                lowering_dir(output_dir) / f"{vi_path.stem}.lowering.json",
            )
        source_file, header_file = self._write_sources(
            vi_path, target, lang_dir, source_content, header_content,
        )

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
        if quality_gate.blocked:
            status = TaskStatus.FAILED.value
            error_kind = "code_review"
            message = "strict generated-code review failed; deterministic baseline retained"
        elif quality_gate.degraded and status == TaskStatus.SUCCESS.value:
            status = TaskStatus.DEGRADED.value
            message = "generated-code review reported warnings; {}".format(message)

        if self.run_golden and status != TaskStatus.FAILED.value:
            try:
                golden_result = with_retry(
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

        if status != TaskStatus.FAILED.value:
            registry.register(
                vi_path, source_file, header_file=header_file, signature=subvi_info,
                pseudo_file=extract_record_path(output_dir, vi_path.stem),
                ir_file=ir_path, ir_hash=ir_hash, interface_hash=interface_hash,
                semantic_hash=semantic_hash, dep_hashes=dep_hashes,
                scc_group=scc_map.get(path_key), scc_strategy=strategy,
                vi_mode=module.mode, capability_strategy=plan.strategy.value,
            )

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
        )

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
        report_path(output_dir, "conversion_config.json").write_text(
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
        report_path(output_dir, "batch_report.json").write_text(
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
            if rec and rec.pseudo_file and Path(rec.pseudo_file).exists():
                cached = self._load_extract_record(Path(rec.pseudo_file))
                if cached:
                    post = check_after_extract(Path(vi_path), cached.get("pseudo", ""))
                    if not post.ok and post.error is not None:
                        raise post.error
                    return {**cached, "extraction_source": "cache"}
        task = ConversionTask(vi_path=vi_path, target=target, output_dir=output_dir)
        extract = self.agent.extract(task)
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

    def _load_extract_record(self, path: Path) -> dict[str, str] | None:
        if not path.exists():
            return None
        if path.suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
            return {"pseudo": data.get("pseudo", ""), "subvi_info": data.get("subvi_info", "")}
        if path.name.endswith(".pseudo.py"):
            return {"pseudo": path.read_text(encoding="utf-8"), "subvi_info": ""}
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
        path = extract_record_path(output_dir, vi_path.stem)
        payload: dict = {
            "vi_path": str(vi_path.resolve()),
            "extraction_source": source,
            "pseudo": pseudo,
            "subvi_info": subvi_info,
        }
        if errors:
            payload["errors"] = errors
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return path

    def _write_capability_plans(self, plans: dict, path: Path) -> None:
        payload = {
            k: {"features": v.features, "strategy": v.strategy.value, "pipeline": v.pipeline, "notes": v.notes}
            for k, v in plans.items()
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _save_ir(self, output_dir, vi_path, module):
        ir_dir(output_dir).mkdir(parents=True, exist_ok=True)
        ir_path = ir_dir(output_dir) / f"{vi_path.stem}.ir.json"
        ir_path.write_text(json.dumps(module_to_dict(module), ensure_ascii=False, indent=2), encoding="utf-8")
        return ir_path

    def _write_sources(self, vi_path, target, lang_dir, source_content, header_content):
        from ..types.naming import vi_to_function_name, vi_to_module_name

        if target == TargetLanguage.PYTHON:
            source = lang_dir / f"{vi_to_module_name(vi_path)}.py"
            source.write_text(source_content, encoding="utf-8")
            return source, None
        fn = vi_to_function_name(vi_path, TargetLanguage.C)
        header = lang_dir / f"{fn}.h"
        source = lang_dir / f"{fn}.c"
        header.write_text(header_content or "", encoding="utf-8")
        source.write_text(source_content, encoding="utf-8")
        return source, header
