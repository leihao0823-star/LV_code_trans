"""阶段1：单VI转换管线（指南 §4，11步）。

数据流：VI → 伪代码 → VI_AST → EnrichedVI_AST → IR → vi_modules/*.py → 验证 → SDK。
AI 只参与语义命名与结果校验；最终代码由 IR 模板生成。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from ..bridge.agent import ConversionTask, LvTransAgent, TargetLanguage
from ..codegen import (generate_from_ir, _NATIVE_GENERATE_FROM_IR,
                       _NATIVE_GENERATE_FROM_IR_CODE)
from ..codegen.readability_plan import measure_readability
from ..compat.advisor_cycle import parse_advisor_graph_cycle
from ..ir import subvis_from_sdk
from ..ir.serialize import module_to_dict, compute_ir_hash
from ..artifacts import reduce_artifact, claim_artifact_paths
from ..batch.freshness import SourceIdentity, make_extraction_record, load_extraction_record, ai_policy_identity, member_facts
from ..common.atomic import atomic_write_text
from ..application.materials import _producer_artifact, _producer_locator, _producer_extraction_source
from ..registry.hashing import canonical_path_key
from ..graph.interface_parser import parse_interface
from ..output_layout import ensure_guide_output_tree, guide_ir_dir, vi_modules_dir, internal_artifact_key, extract_record_path
from ..pipeline.code_quality_gate import run_code_quality_gate
from ..pipeline.ir_stage import _NATIVE_BUILD_FROM_ENRICHED, build_module_from_enriched
from ..pipeline.validate import exec_python_file, validate_conversion_result, validate_python_file
from ..parser import PseudocodeParser
from ..sdk import SDKLibrary
from ..sdk.library import ParamSignature, SubVISignature
from ..registry import hashing
from ..application.stages import StageIdentityError, StageInputIdentity
from ..application.single_conversion import SingleConversionSteps, SingleConversionUseCase
from ..semantic import SemanticAnalyzer
from ..semantic.merge import apply_semantic_to_ir
from ..ai.result_validate import ai_validate_conversion
from ..ai.semantic_adapter import make_ai_semantic_fn
from ..ai.service import AiRuntime, resolve_ai_runtime
from ..bridge.extract_guard import check_after_extract, check_before_extract
from ..types.naming import bounded_path_component, normalize_filename, vi_to_function_name
from .fix_retry import try_auto_fix
from .prepare_vi import _NATIVE_PREPARE_VI, prepare_vi
from ..application.ports import ConversionApplicationConsumer, ExecutionContextConsumer
from ..composition.conversion import ConversionApplication, compose_conversion, project_single_outcome
from ..contracts.errors import InternalContractError
from ..contracts.conversion import ConversionRequest

# Guide §7.4 — syntax/runtime auto-fix cap before recording failure.
_MAX_EXEC_RETRIES = 3


def _stage_sdk_snapshot(value):
    """Copy only known SDK records and inert values; never call custom serializers."""
    active = set()

    def visit(item):
        kind = type(item)
        if item is None or any(kind is known for known in (str, bool, int, float)):
            return item
        if not any(kind is known for known in (dict, list, SDKLibrary, SubVISignature, ParamSignature)):
            raise StageIdentityError("sdk_stage_type")
        if id(item) in active:
            raise StageIdentityError("sdk_stage_cycle")
        active.add(id(item))
        try:
            if kind is list:
                return [visit(child) for child in item]
            if kind is dict:
                result = {}
                for key, child in item.items():
                    if type(key) is not str:
                        raise StageIdentityError("sdk_stage_key")
                    result[key] = visit(child)
                return result
            names = [field.name for field in fields(kind)]
            data = vars(item)
            if any(type(key) is not str for key in data) or set(data) != set(names):
                raise StageIdentityError("sdk_stage_fields")
            return {"record": kind.__name__,
                    "fields": {name: visit(data[name]) for name in names}}
        finally:
            active.remove(id(item))

    try:
        return visit(value)
    except RecursionError as exc:
        raise StageIdentityError("sdk_stage_depth") from exc


@dataclass
class SingleVIResult:
    vi_path: str
    vi_name: str
    ast_ops: int = 0
    subvi_deps: list[str] = field(default_factory=list)
    source_file: str = ""
    validation: dict[str, Any] = field(default_factory=dict)
    steps: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Soft issues (AI review, pending subVI) — code may still be usable/degraded
    warnings: list[str] = field(default_factory=list)
    registration_facts: dict[str, Any] = field(default_factory=dict)


@dataclass
class _SingleConversionWork:
    """Live data owned by one conversion; never cached or shared across runs."""
    vi_path: Path
    use_fixture: bool
    pseudo: str | None
    subvi_info: str | None
    run_exec: bool
    export_ir: bool
    emit_c: bool
    extraction_record: Path | None
    result: Any = None
    source_identity: Any = None
    bound_record: Any = None
    extraction_file: Any = None
    pseudo_text: Any = None
    subvi_text: Any = None
    ast: Any = None
    vreport: Any = None
    internal: Any = None
    semantic_doc: Any = None
    module: Any = None
    out_name: Any = None
    source: Any = None
    quality_report: Any = None
    lowering: Any = None
    quality_gate: Any = None
    out_path: Any = None
    c_call_contract: Any = None
    targets: tuple[TargetLanguage, ...] = (TargetLanguage.PYTHON,)
    sdk_view: Any = None
    c_header: Any = None
    bundle_c_source: Any = None


class SingleVIPipeline(ConversionApplicationConsumer, ExecutionContextConsumer):
    """
    M1 管线（指南 §4）：

    1.1 提取伪代码 → 1.2 Parser → 1.3 子VI签名缓存
    1.4–1.7 连线板校验 / 变量语义 / 枚举Cluster / EnrichedAST
    1.8 IR → 1.9 CodeGen → 1.10 语法+exec（可选自动修复）→ 1.11 结果校验
    """

    def __init__(
        self,
        *,
        output_dir: Path,
        sdk: SDKLibrary | None = None,
        agent: LvTransAgent | None = None,
        ai_client=None,
        use_ai: bool | None = None,
        use_llm_codegen: bool = True,
        ai_runtime: AiRuntime | None = None,
        conversion_application: ConversionApplication | None = None,
        frontend: str = "lvkit",
    ):
        self.output_dir = output_dir.resolve()
        if frontend not in ("lvkit", "advisor"):
            raise ValueError("Unknown VI frontend: " + frontend)
        self._saved_graph_default = agent is None and frontend == "lvkit"
        self.sdk = sdk or SDKLibrary()
        self._agent = agent
        self.parser = PseudocodeParser()
        self.semantic = SemanticAnalyzer()
        if conversion_application is not None:
            if not isinstance(conversion_application, ConversionApplication):
                raise TypeError('Expected a ConversionApplication')
            if conversion_application.model_runtime is not ai_runtime:
                raise ValueError('Conversion application must use the captured model runtime')
            self._application = conversion_application
        else:
            self._application = compose_conversion(host_factories={
                'agent': lambda: self._agent if self._saved_graph_default else self.agent},
                                                  ai_runtime=ai_runtime, ai_client=ai_client, use_ai=use_ai)
        self._ai_runtime = self._application.model_runtime
        if self._saved_graph_default and conversion_application is None:
            from ..application.context import ExecutionContext, TaskLedger
            from ..saved_graph.saved_graph_budget import saved_graph_budget_profile
            self._application.bind_context(ExecutionContext(TaskLedger(
                self._application.context.ledger.request_id,
                finite_profile=saved_graph_budget_profile())))
        self._ai_client = self._ai_runtime.client
        self._ai_fn = make_ai_semantic_fn(self._ai_client) if self._ai_runtime.effective else None
        self._use_llm_codegen = use_llm_codegen
        self._bind_publication_candidate()

    @property
    def agent(self):
        if self._agent is None:
            self._agent = LvTransAgent()
        return self._agent

    @agent.setter
    def agent(self, value):
        self._agent = value

    def bind_conversion_application(self, application):
        if application.model_runtime is not self._ai_runtime:
            raise ValueError('Conversion application must use the captured model runtime')
        self._application = application
        self._bind_publication_candidate()

    def _bind_publication_candidate(self):
        service = self._application.publication_service
        if service is not None:
            self.output_dir = service.candidate_directory(self.output_dir, 'single')
            self.sdk = service.private_sdk(self.sdk)

    def bind_execution_context(self, context):
        self._application.bind_context(context)

    def frontend_retry_materials(self, *, max_bytes, max_attempts):
        """Opt-in failed synthetic frontend capture; detached results only."""
        from .frontend_retry import FrontendRetry
        return FrontendRetry(self, max_bytes=max_bytes, max_attempts=max_attempts)

    def artifact_retry_materials(self, *, max_bytes, max_attempts):
        """Opt-in native codegen/review recovery; no artifact file replay."""
        from .artifact_retry import ArtifactStageRetry
        return ArtifactStageRetry(self, max_bytes=max_bytes, max_attempts=max_attempts)

    def _attempt_generation(self, work, sdk, subvis, target):
        retry = getattr(self, '_artifact_retry', None)
        if retry is not None:
            retry.capture_codegen(work, sdk, subvis, target)
        try:
            result = self._application.attempt('codegen', lambda: generate_from_ir(
                work.module, subvis, target,
                use_llm=target is TargetLanguage.PYTHON and self._use_llm_codegen and self._ai_runtime.effective,
                ai_client=self._ai_client, sdk=sdk, **({'facts_access': self._application.facts_access}
                    if generate_from_ir is _NATIVE_GENERATE_FROM_IR
                    and generate_from_ir.__code__ is _NATIVE_GENERATE_FROM_IR_CODE else {})))
        except BaseException as error:
            if retry is not None:
                retry.failed(sdk)
                recovered = retry.recover_failure(error)
                if recovered is not None:
                    return recovered['value']
            raise
        if retry is not None:
            retry.succeeded()
        return result

    def _attempt_quality(self, work, sdk, **arguments):
        retry = getattr(self, '_artifact_retry', None)
        if retry is None:
            return run_code_quality_gate(**arguments, ai_client=self._ai_client,
                ai_runtime=self._ai_runtime, stage_attempt=self._application.attempt)
        from .code_quality_gate import CodeQualityGateConfig
        arguments.setdefault('config', CodeQualityGateConfig.from_env())
        arguments['output_dir'] = str(arguments['output_dir'])
        arguments['vi_path'] = str(arguments['vi_path'])
        retry.capture_quality(work, sdk, arguments)
        try:
            result = run_code_quality_gate(**arguments, ai_client=self._ai_client,
                ai_runtime=self._ai_runtime, stage_attempt=self._application.attempt)
        except BaseException as error:
            retry.failed(sdk)
            recovered = retry.recover_failure(error)
            if recovered is not None:
                return recovered['value']
            raise
        if result.blocked and getattr(retry, '_on_failure', None) is not None:
            retry.failed(sdk)
            recovered = retry.recover_failure(RuntimeError('quality_stage_blocked'))
            if recovered is not None:
                return recovered['value']
        retry.succeeded()
        return result

    def run(self, vi_path, *, use_fixture=True, pseudo=None, subvi_info=None,
            run_exec=False, export_ir=True, emit_c=False, extraction_record=None):
        if self._application.publication_service is not None and run_exec:
            from ..delivery.publication import PublicationError
            raise PublicationError('legacy_host_execution_forbidden')
        if self._application.publication_service is not None:
            return self.run_target(vi_path, TargetLanguage.C if emit_c else TargetLanguage.PYTHON,
                use_fixture=use_fixture, pseudo=pseudo, subvi_info=subvi_info,
                run_exec=run_exec, export_ir=export_ir, extraction_record=extraction_record)
        targets = ((TargetLanguage.PYTHON, TargetLanguage.C) if emit_c else (TargetLanguage.PYTHON,))
        return self._application.run('single', (vi_path,), targets,
            {'output_dir': self.output_dir, 'use_ai': self._ai_runtime.effective},
            lambda accepted_targets: self._run_legacy(vi_path, use_fixture=use_fixture, pseudo=pseudo,
                subvi_info=subvi_info, run_exec=run_exec, export_ir=export_ir,
                emit_c=TargetLanguage.C in accepted_targets, extraction_record=extraction_record),
            projector=self._project_result)

    def run_target(self, vi_path, target: TargetLanguage, *, use_fixture=True,
                   pseudo=None, subvi_info=None, run_exec=False, export_ir=True,
                   extraction_record=None):
        """Execute one explicit internal target; legacy run keeps its dual C adapter.

        C candidates carry no compile/runtime/behavior proof and do not publish a
        Python implementation. Cross-C-only implementation lookup is not provided.
        """
        if self._application.publication_service is not None and run_exec:
            from ..delivery.publication import PublicationError
            raise PublicationError('legacy_host_execution_forbidden')
        if type(target) is not TargetLanguage:
            raise TypeError("Expected a TargetLanguage")
        if target is TargetLanguage.C and run_exec:
            raise ValueError("run_exec requires the Python target")
        return self._application.run('single', (vi_path,), (target,),
            {'target': target, 'output_dir': self.output_dir, 'use_ai': self._ai_runtime.effective},
            lambda accepted_targets: self._run_legacy(
                vi_path, use_fixture=use_fixture, pseudo=pseudo, subvi_info=subvi_info,
                run_exec=run_exec, export_ir=export_ir,
                emit_c=TargetLanguage.C in accepted_targets,
                extraction_record=extraction_record, targets=accepted_targets),
            projector=self._project_result)

    @staticmethod
    def _project_result(request, value, stage_results, descendants=()):
        if not isinstance(value, SingleVIResult):
            raise InternalContractError('Expected SingleVIResult')
        return project_single_outcome(request, value, stage_results, descendants)


    def _semantic_stage_identity(self, vi_path, pseudo, subvi_info, source_identity,
                                 bound_record, *, use_fixture, run_exec, export_ir, emit_c, observed_sdk=None):
        request = self._application.last_request
        if type(request) is not ConversionRequest:
            return None
        try:
            sdk = self.sdk if observed_sdk is None else observed_sdk
            if type(sdk) is not SDKLibrary:
                raise StageIdentityError("sdk_stage_type")
            options = request.options.to_dict()
            options.update(use_fixture=use_fixture, run_exec=run_exec, export_ir=export_ir,
                           emit_c=emit_c, use_llm_codegen=self._use_llm_codegen)
            return StageInputIdentity.capture(
                "semantic", request.policy_ref.identity,
                (("policy", request.policy_ref.to_dict()), ("source_selection", request.source.to_dict()),
                 ("model_observation", {"effective": self._ai_runtime.effective}),
                 ("vi_path", str(vi_path)), ("pseudo", pseudo), ("subvi_info", subvi_info),
                 ("source_observation", source_identity), ("extraction_record", bound_record),
                 ("sdk", _stage_sdk_snapshot(sdk))),
                tuple(target.value for target in request.targets), options,
                (("registry", hashing.REGISTRY_SCHEMA_VERSION), ("ir", hashing.IR_VERSION),
                 ("semantic", hashing.SEMANTIC_VERSION), ("generator", hashing.GENERATOR_VERSION),
                 ("types", hashing.TYPE_SYSTEM_VERSION), ("compat", hashing.COMPAT_VERSION)),
                ("effectful_frontend", "source_binding_unverified", "producer_profile_unbound",
                 "sdk_snapshot_not_transactional"),
            )
        except (StageIdentityError, RuntimeError, KeyError):
            # Custom legacy inputs still execute, without a complete identity observation.
            return None

    def _run_legacy(
        self,
        vi_path: Path,
        *,
        use_fixture: bool = True,
        pseudo: str | None = None,
        subvi_info: str | None = None,
        run_exec: bool = False,
        export_ir: bool = True,
        emit_c: bool = False,
        extraction_record: Path | None = None,
        targets: tuple[TargetLanguage, ...] | None = None,
    ) -> SingleVIResult:
        if (type(self) is SingleVIPipeline and self._saved_graph_default
                and pseudo is None and subvi_info is None and extraction_record is None
                and self._application.publication_service is None):
            from ..composition.saved_graph import convert_single
            return convert_single(self, vi_path, targets or (
                (TargetLanguage.PYTHON, TargetLanguage.C) if emit_c else (TargetLanguage.PYTHON,)),
                run_exec=run_exec, export_ir=export_ir)
        work = _SingleConversionWork(
            vi_path, use_fixture, pseudo, subvi_info, run_exec, export_ir, emit_c, extraction_record,
            targets=targets if targets is not None else (
                (TargetLanguage.PYTHON, TargetLanguage.C) if emit_c else (TargetLanguage.PYTHON,)
            ),
        )
        self._artifact_effects = None
        try:
            from ..application.stage_selection import single_capture, current_selection
            if current_selection() is not None and type(self.sdk) is SDKLibrary:
                from ..sdk.component import ComponentEffects
                self._artifact_effects = ComponentEffects(self.sdk, self._application.context, [vi_path])
                self.sdk = self._artifact_effects.working
            if targets == (TargetLanguage.C,):
                work.sdk_view = self._application.generated_materials.view(
                    self.sdk, self._application.context, self.output_dir)
            use_case = SingleConversionUseCase(SingleConversionSteps(
                self._prepare_single_source, self._prepare_single_ir, self._generate_single_artifacts,
                self._validate_single_artifacts, self._record_single_result,
            ))
            with single_capture(self):
                use_case.run(work)
            if work.sdk_view is not None and work.result is not None:
                work.result.validation["c_declaration_materials"] = work.sdk_view.publish(
                    module=work.module, source_observation=work.source_identity,
                    source=work.source, header=work.c_header,
                    artifact=work.result.validation.get("artifacts", {}).get("c", {}),
                    call_contract=work.c_call_contract,
                    member_facts=work.result.registration_facts.get("member_facts"),
                    unlowered=bool(work.lowering and work.lowering.has_unlowered),
                    errors=tuple(work.result.errors))
            if self._application.bundle_store is not None and work.result is not None:
                self._application.capture_generated_bundle(
                    work.vi_path, work.targets, work.source, work.bundle_c_source,
                    work.c_header, bool(work.result.errors))
            effects = self._artifact_effects
            if effects is not None and getattr(work, '_sdk_recorded', False) and not work.result.errors:
                def validate():
                    if work.source_identity is not None and SourceIdentity.capture(work.vi_path).to_dict() != work.source_identity:
                        raise ValueError('single_source_changed_before_effect_commit')
                    for path, expected in work._generated_contents:
                        if path.read_bytes() != expected:
                            raise ValueError('single_source_artifact_changed_before_effect_commit')
                    if work.quality_gate is not None and work.quality_gate.blocked:
                        raise ValueError('single_quality_blocked')
                effects.commit_local(validate, python_implementation=TargetLanguage.PYTHON in work.targets)
            return work.result
        finally:
            effects, self._artifact_effects = self._artifact_effects, None
            if effects is not None:
                self.sdk = effects.base
                if not effects.committed and work.sdk_view is not None:
                    work.sdk_view.discard_owned_publication()
                effects.close()

    def _prepare_single_source(self, work: _SingleConversionWork):
        vi_path = work.vi_path
        use_fixture = work.use_fixture
        pseudo = work.pseudo
        subvi_info = work.subvi_info
        run_exec = work.run_exec
        export_ir = work.export_ir
        emit_c = work.emit_c
        extraction_record = work.extraction_record
        vi_path = vi_path.resolve()
        work.vi_path = vi_path
        if work.sdk_view is not None:
            work.sdk_view.begin(vi_path)
        ensure_guide_output_tree(self.output_dir)
        result = SingleVIResult(vi_path=str(vi_path), vi_name=vi_path.stem)
        work.result = result
        # Fixture-only inputs may have no real VI; these remain non-registerable.
        try:
            source_identity = SourceIdentity.capture(vi_path).to_dict() if vi_path.is_file() else None
        except OSError as exc:
            result.errors.append("source_unavailable: " + str(exc))
            return False
        bound_record = None
        if extraction_record is not None:
            bound_record, freshness = load_extraction_record(extraction_record, vi_path)
            if not freshness.eligible:
                result.errors.extend(freshness.reasons)
                return False
            if ((pseudo is not None and pseudo != bound_record["pseudo_code"])
                    or (subvi_info is not None and subvi_info != bound_record["subvi_info"])):
                result.errors.append("extraction_material_mismatch")
                return False
            pseudo, subvi_info = bound_record["pseudo_code"], bound_record["subvi_info"]
        public_paths = []
        if TargetLanguage.PYTHON in work.targets:
            public_paths.append(vi_modules_dir(self.output_dir) / normalize_filename(vi_path.name))
        c_call_contract = None
        if emit_c:
            c_name = vi_to_function_name(vi_path, TargetLanguage.C)
            public_paths.extend(self.output_dir / "c" / (c_name + suffix) for suffix in (".c", ".h"))
        try:
            claim_artifact_paths(self.output_dir, vi_path, public_paths)
        except (OSError, ValueError) as exc:
            result.errors.append(str(exc))
            return False

        if pseudo is not None:
            pseudo_text, subvi_text, err = pseudo, subvi_info or "", ""
            if not err and pseudo_text:
                guard = check_after_extract(vi_path, pseudo_text)
                if not guard.ok and guard.error is not None:
                    err = guard.error.message
        else:
            pseudo_text, subvi_text, err = self._application.attempt('extract',
                lambda: self._step_extract(vi_path, use_fixture=use_fixture),
                classify=lambda value: 'failed' if value[2] else 'success')
        try:
            if source_identity is not None and SourceIdentity.capture(vi_path).to_dict() != source_identity:
                err = "source_changed_during_extraction"
        except OSError:
            err = "source_unavailable"
        if err:
            result.errors.append(err)
            result.steps.append("1.1 extract_aborted")
            return False
        extraction_file = Path(extraction_record).resolve() if bound_record else None
        if source_identity is not None and pseudo is None and not use_fixture:
            extraction_file = extract_record_path(self.output_dir, vi_path)
            atomic_write_text(extraction_file, json.dumps(make_extraction_record(
                vi_path, pseudo_text, subvi_text, producer="single", source_identity=source_identity,
            ), ensure_ascii=False, indent=2))
        graph_cycle = parse_advisor_graph_cycle(pseudo_text)
        if graph_cycle is not None:
            result.validation["advisor_graph_cycle"] = graph_cycle.to_dict()
            node_summary = ", ".join(graph_cycle.nodes) or "unlabeled nodes"
            result.warnings.append(
                f"AdvisorGraphCycle: wire endpoints unavailable ({node_summary})"
            )
        result.steps.append("1.1 extract")

        work.source_identity = source_identity
        work.bound_record = bound_record
        work.extraction_file = extraction_file
        work.pseudo_text = pseudo_text
        work.subvi_text = subvi_text
        work.c_call_contract = c_call_contract
        return True

    def _prepare_single_ir(self, work: _SingleConversionWork):
        sdk = self.sdk if work.sdk_view is None else work.sdk_view
        use_fixture = work.use_fixture
        # Signature fetching remains opt-in to the non-fixture extraction path.
        fetch_fn = None
        if not use_fixture:
            fetch_fn = lambda p: self._application.owner_call(self.agent.client,
                lambda: self.agent.client.get_subvi_info(p, need_pic=False))
        retry = getattr(self, '_frontend_retry', None)
        if retry is not None:
            fetch_fn = retry.capture(work, sdk, fetch_fn)
        try:
            prepared = self._attempt_single_frontend(work, sdk, fetch_fn)
        except BaseException as error:
            if retry is not None:
                retry.failed(sdk)
                recovered = retry.recover_failure(error)
                if recovered is not None:
                    self._lower_single_frontend(work, sdk, recovered['prepared'])
                    return
            raise
        if retry is not None:
            retry.succeeded()
        self._lower_single_frontend(work, sdk, prepared)

    def _attempt_single_frontend(self, work, sdk, fetch_fn):
        return self._application.attempt('semantic', lambda: prepare_vi(
            work.vi_path, work.pseudo_text, work.subvi_text, sdk,
            parser=self.parser, semantic=self.semantic, fetch_fn=fetch_fn,
            ai_fn=self._ai_fn if self._ai_runtime.effective else None,
            **({'facts_access': self._application.facts_access}
               if prepare_vi is _NATIVE_PREPARE_VI else {}),
        ), capture_identity=lambda: self._semantic_stage_identity(
            work.vi_path, work.pseudo_text, work.subvi_text, work.source_identity, work.bound_record,
            use_fixture=work.use_fixture, run_exec=work.run_exec, export_ir=work.export_ir,
            emit_c=work.emit_c, observed_sdk=sdk,
        ))

    def _lower_single_frontend(self, work, sdk, prepared):
        vi_path, result, export_ir = work.vi_path, work.result, work.export_ir
        ast, vreport = prepared.ast, prepared.report
        internal, semantic_doc = prepared.internal, prepared.semantic_document
        enriched, var_sem = prepared.enriched, prepared.var_semantics
        result.ast_ops = len(ast.operations)
        result.subvi_deps = list(ast.subvi_dependencies)
        result.steps.append("1.2 parse")
        for dep in prepared.pending_signatures:
            result.steps.append(f"1.3 subvi pending: {Path(dep).name}")
        result.steps.append("1.3 subvi_cache")
        result.validation["semantic_sources"] = semantic_doc.sources
        result.validation["semantic_ai_contribution"] = semantic_doc.ai_contribution
        result.validation["semantic_confidence"] = semantic_doc.confidence

        result.steps.append("1.4 verify_params")
        result.steps.append("1.5 trace_variables")
        result.steps.append("1.6 enum_cluster")
        result.steps.append("1.7 enrich")
        result.validation["connector_ok"] = enriched.validation.connector_ok
        result.validation["named_vars"] = len(var_sem)

        module = build_module_from_enriched(
            prepared.enriched, vi_path, internal.subvi_info, sdk, pseudo=internal.pseudo,
            **({'facts_access': self._application.facts_access}
               if build_module_from_enriched is _NATIVE_BUILD_FROM_ENRICHED else {}),
        )
        module = apply_semantic_to_ir(module, semantic_doc)
        result.steps.append("1.8 ir_ast")

        out_name = normalize_filename(vi_path.name)
        if export_ir:
            ir_path = guide_ir_dir(self.output_dir) / (internal_artifact_key(vi_path) + ".json")
            atomic_write_text(ir_path, json.dumps(module_to_dict(module), ensure_ascii=False, indent=2))
            result.validation["ir_file"] = str(ir_path)

        work.ast = ast
        work.vreport = vreport
        work.internal = internal
        work.semantic_doc = semantic_doc
        work.module = module
        work.out_name = out_name

    def _generate_single_artifacts(self, work: _SingleConversionWork):
        work._source_ledger_artifacts = []
        work._generated_contents = []
        vi_path = work.vi_path
        sdk = self.sdk if work.sdk_view is None else work.sdk_view
        emit_c = work.emit_c
        module = work.module
        out_name = work.out_name
        ast = work.ast
        vreport = work.vreport
        result = work.result
        c_call_contract = work.c_call_contract
        subvis = subvis_from_sdk(sdk, callees=list(module.callees),
            **({'target': TargetLanguage.C, 'output_dir': self.output_dir / 'c'}
               if work.sdk_view is not None else {}))
        source = quality_report = lowering = quality_gate = out_path = None
        result.validation["artifacts"] = {}
        from .code_quality_gate import CodeQualityGateConfig
        delivery_review = replace(CodeQualityGateConfig.from_env(), strict_review=True)
        interface_summary = {
            "terminals": [
                {"name": terminal.name, "direction": terminal.direction.value,
                 "type": terminal.lv_type.kind.value}
                for terminal in module.terminals
            ]
        }
        if TargetLanguage.PYTHON in work.targets:
            source, _, quality_report, lowering = self._attempt_generation(work, sdk, subvis, TargetLanguage.PYTHON)
            preliminary = validate_conversion_result(
                source=source,
                vi_name=result.vi_name,
                input_control_count=len(ast.input_controls),
                output_control_count=len(ast.output_controls),
                subvi_checks=vreport.subvi_checks,
                run_result=None,
            )
            quality_gate = self._attempt_quality(work, sdk,
                vi_name=result.vi_name,
                vi_path=vi_path,
                target="python",
                source=source,
                output_dir=self.output_dir,
                interface=interface_summary,
                rule_checks=preliminary["checks"],
                quality_report=quality_report or {},
                lowering_report=lowering,
                config=delivery_review,
            )
            source = quality_gate.source
            result.validation["code_agents"] = {
                "report_file": quality_gate.report_file,
                "accepted_optimization": quality_gate.accepted_optimization,
                "review": quality_gate.review.to_dict() if quality_gate.review else None,
                "diagnostics": list(quality_gate.diagnostics),
            }
            if quality_gate.degraded:
                result.warnings.append("generated code review reported warnings")
                result.validation["degraded"] = True
            if quality_gate.blocked:
                result.errors.append("generated code was blocked by strict review")
            py_dir = vi_modules_dir(self.output_dir)
            out_path = py_dir / out_name
            _producer_artifact("single.python-artifact", lambda: dict(
                vi_path=_producer_locator(vi_path), target=TargetLanguage.PYTHON,
                source=source, header=None, quality_report=quality_report, lowering=lowering,
                quality_gate=quality_gate, output_dir=_producer_locator(out_path),
                extraction_source=_producer_extraction_source(module),
            ))
            from ..ir.source_ledger import check_result
            check_result(module, quality_report, source)
            if getattr(module, '_source_text_profile', None) is not None:
                work._source_ledger_artifacts.append((quality_report, source, None, out_path, None))
            atomic_write_text(out_path, source)
            work._generated_contents.append((out_path, source.encode('utf-8')))
            result.source_file = str(out_path)
            result.steps.append("1.9 codegen")
            result.steps.append("1.9 optimize_review")

            result.validation["artifacts"] = {
                "python": {"generated": True, "source_file": str(out_path),
                           "readability": quality_gate.readability,
                           "contract": quality_gate.readability.get("contract", {}),
                           "lowering": lowering.status if lowering else "not_verified",
                           "code_review": ("failed" if quality_gate.blocked else
                                           "degraded" if quality_gate.degraded else
                                           "passed" if quality_gate.review else "not_verified"),
                           "compile": "not_run", "runtime": "not_run", "behavior": "not_verified"},
            }
        if emit_c:
            # Shared assessment, independent C status; Python remains the primary artifact.
            from ..types.naming import vi_to_function_name as _fn_name

            c_source, header_content, c_quality, c_lowering = self._attempt_generation(work, sdk, subvis, TargetLanguage.C)
            c_gate = self._attempt_quality(work, sdk,
                vi_name=result.vi_name, vi_path=vi_path, target="c", source=c_source,
                output_dir=self.output_dir, interface=interface_summary,
                quality_report=c_quality or {}, lowering_report=c_lowering,
                config=replace(delivery_review, optimize_with_ai=False))
            header_gate = self._attempt_quality(work, sdk,
                vi_name=result.vi_name, vi_path=vi_path, target="c", source=header_content or "",
                output_dir=self.output_dir, interface=interface_summary,
                quality_report={}, lowering_report=c_lowering, write_report=False,
                config=CodeQualityGateConfig(optimize_with_ai=False, review_with_ai=False,
                                             strict_review=True))
            c_source = c_gate.source
            header_content = header_gate.source
            result.validation["code_agents_c"] = {
                "report_file": c_gate.report_file,
                "review": c_gate.review.to_dict() if c_gate.review else None,
                "header_review": header_gate.review.to_dict() if header_gate.review else None,
            }
            if c_gate.blocked or header_gate.blocked:
                result.errors.append("C code review blocked generated artifact")
            elif c_gate.degraded or header_gate.degraded:
                result.warnings.append("C code review reported warnings")
                result.validation["degraded"] = True
            c_call_contract = (c_quality or {}).get("c_call_contract")
            work.c_header = header_content or ""
            if self._application.bundle_store is not None:
                work.bundle_c_source = c_source
            c_dir = self.output_dir / "c"
            c_dir.mkdir(parents=True, exist_ok=True)
            c_fn = _fn_name(vi_path, TargetLanguage.C)
            _producer_artifact("single.c-artifact", lambda: dict(
                vi_path=_producer_locator(vi_path), target=TargetLanguage.C,
                source=c_source, header=header_content, quality_report=c_quality, lowering=c_lowering,
                quality_gate=None, output_dir=_producer_locator(c_dir),
                extraction_source=_producer_extraction_source(module),
            ))
            from ..ir.source_ledger import check_result
            check_result(module, c_quality, c_source, header_content)
            if getattr(module, '_source_text_profile', None) is not None:
                work._source_ledger_artifacts.append((c_quality, c_source, header_content,
                                                     c_dir / f'{c_fn}.c', c_dir / f'{c_fn}.h'))
            atomic_write_text(c_dir / f"{c_fn}.h", header_content or "")
            atomic_write_text(c_dir / f"{c_fn}.c", c_source)
            work._generated_contents.extend(((c_dir / f"{c_fn}.h", (header_content or '').encode('utf-8')),
                                             (c_dir / f"{c_fn}.c", c_source.encode('utf-8'))))
            result.validation["c_files"] = [str(c_dir / f"{c_fn}.h"), str(c_dir / f"{c_fn}.c")]
            result.validation["artifacts"]["c"] = {
                "generated": True, "source_file": str(c_dir / f"{c_fn}.c"),
                "header_file": str(c_dir / f"{c_fn}.h"), "files": result.validation["c_files"],
                "syntax": "not_run",
                "abi": (c_quality or {}).get("abi", "legacy-scalar-v1"),
                "runtime_delivery": (c_quality or {}).get("runtime_delivery", "legacy"),
                "readability": (c_quality or {}).get("readability", {}),
                "contract": (c_quality or {}).get("readability", {}).get("contract", {}),
                "code_review": ("failed" if c_gate.blocked or header_gate.blocked else
                                "degraded" if c_gate.degraded or header_gate.degraded else "passed"),
                "lowering": c_lowering.status if c_lowering else "not_verified",
                "compile": "not_run", "runtime": "not_run", "behavior": "not_verified",
            }
            if result.validation["artifacts"]["c"]["contract"].get("status") == "failed":
                result.warnings.append("C artifact contract failed; generated files are not validated output")
                result.validation["degraded"] = True
            if c_lowering and c_lowering.has_unlowered:
                result.warnings.append("C artifact contains unsupported lowering; not compiled or behavior-verified")
                result.validation["degraded"] = True
            result.steps.append("1.9 codegen_c")
            if TargetLanguage.PYTHON not in work.targets:
                source, quality_report, lowering = c_source, c_quality, c_lowering
                out_path = c_dir / f"{c_fn}.c"

        work.source = source
        work.quality_report = quality_report
        work.lowering = lowering
        work.quality_gate = quality_gate
        work.out_path = out_path
        work.c_call_contract = c_call_contract

    def _validate_single_artifacts(self, work: _SingleConversionWork):
        if TargetLanguage.PYTHON not in work.targets:
            # Legacy run_exec is Python-only; C proof remains explicitly not run.
            return
        vi_path = work.vi_path
        run_exec = work.run_exec
        source = work.source
        out_path = work.out_path
        quality_gate = work.quality_gate
        ast = work.ast
        vreport = work.vreport
        pseudo_text = work.pseudo_text
        result = work.result
        syntax = validate_python_file(out_path)
        result.validation["artifacts"]["python"]["syntax"] = "passed" if syntax.get("syntax_ok") else "failed"
        result.validation["syntax_ok"] = syntax.get("syntax_ok", False)
        if not syntax.get("syntax_ok"):
            result.errors.append(syntax.get("error", "syntax check failed"))
        result.steps.append("1.10 validate_syntax")

        run_result = None
        if run_exec:
            for attempt in range(1, _MAX_EXEC_RETRIES + 1):
                run_result = self._application.attempt('review',
                    lambda: exec_python_file(out_path, working_directory=self.output_dir),
                    classify=lambda value: 'success' if value.get('run_ok') else 'failed')
                if run_result.get("run_ok"):
                    break
                fixed = try_auto_fix(source, run_result)
                if not fixed or fixed == source:
                    break
                from ..ir.source_ledger import check_result
                check_result(work.module, work.quality_report, fixed)
                source = fixed
                atomic_write_text(out_path, source)
                result.steps.append(f"1.10 exec_fix_attempt_{attempt}")
            result.validation["run_ok"] = bool(run_result and run_result.get("run_ok"))
            result.validation["artifacts"]["python"]["runtime"] = "passed" if result.validation["run_ok"] else "failed"
            if run_result and not run_result.get("run_ok"):
                err = run_result.get("error") or (run_result.get("stderr") or "runtime failed")[:200]
                result.errors.append(err)
            result.steps.append("1.10 exec")

        if source != quality_gate.source:
            # Runtime repair is outside the candidate gate; do not reuse its proof.
            artifact = result.validation["artifacts"]["python"]
            prior = artifact["readability"]
            contract = dict(artifact["contract"])
            if contract.get("status") != "failed":
                contract["status"] = "not_verified"
            contract["reason"] = "source changed by runtime repair after code quality gate"
            measured = measure_readability(
                source, "python", contract=contract, passes=prior.get("passes", []),
                planned_naming=prior.get("planned_naming", prior.get("naming", {})),
            )
            measured["name_plan_fingerprint"] = prior.get("name_plan_fingerprint")
            artifact.update(readability=measured, contract=contract, code_review="not_verified",
                            post_gate_repair=True)
            syntax = validate_python_file(out_path)
            artifact["syntax"] = "passed" if syntax.get("syntax_ok") else "failed"
            result.validation["syntax_ok"] = bool(syntax.get("syntax_ok"))
            if not syntax.get("syntax_ok"):
                result.errors.append(syntax.get("error", "repaired source syntax check failed"))

        result_check = validate_conversion_result(
            source=source,
            vi_name=result.vi_name,
            input_control_count=len(ast.input_controls),
            output_control_count=len(ast.output_controls),
            subvi_checks=vreport.subvi_checks,
            run_result=run_result,
        )
        result.validation["result_ok"] = result_check["result_ok"]
        result.validation["result_checks"] = result_check["checks"]
        if self._ai_runtime.effective:
            ai_check = ai_validate_conversion(
                vi_name=result.vi_name,
                source=source,
                rule_checks=result_check["checks"],
                pseudo_excerpt=pseudo_text[:3000],
                ai_client=self._ai_client,
            )
        else:
            ai_check = {
                "passed": all(c.get("ok", False) for c in result_check["checks"]),
                "issues": [c["item"] for c in result_check["checks"] if not c.get("ok")],
                "source": "rules", "confidence": 0.0, "outcome": "disabled",
            }
        result.validation["ai_validation"] = ai_check
        # AI / soft rule issues must not flip topology "failed" when codegen succeeded.
        # Hard errors stay: extract abort, syntax, optional exec.
        if not ai_check["passed"] and ai_check.get("source") == "ai":
            msg = f"AI validation: {', '.join(ai_check.get('issues', [])[:3])}"
            result.warnings.append(msg)
            result.validation["degraded"] = True
        elif not result_check["result_ok"] and not result.errors:
            hard_items = {"no_ter_residual", "no_ctl_terminal_residual"}
            hard = [c["item"] for c in result_check["checks"] if not c["ok"] and c["item"] in hard_items]
            soft = [c["item"] for c in result_check["checks"] if not c["ok"] and c["item"] not in hard_items]
            if hard:
                result.errors.append(f"result validation failed: {', '.join(hard)}")
            if soft:
                result.warnings.append(f"result validation soft: {', '.join(soft)}")
                result.validation["degraded"] = True
        result.steps.append("1.11 result_validate")

        work.source = source
        work._generated_contents = [(path, source.encode('utf-8') if path == out_path else content)
                                    for path, content in work._generated_contents]

    def _record_single_result(self, work: _SingleConversionWork):
        from ..ir.source_ledger import check_result, SourceLedgerError
        for quality, generated, header, path, header_path in getattr(work, '_source_ledger_artifacts', ()):
            if path.read_bytes() != generated.encode('utf-8') or (
                    header_path is not None and header_path.read_bytes() != header.encode('utf-8')):
                raise SourceLedgerError('generated file bytes changed before final recording')
            check_result(work.module, quality, generated, header)
        if getattr(work, '_source_ledger_artifacts', ()):
            check_result(work.module, work.quality_report, work.source,
                         work.c_header if TargetLanguage.PYTHON not in work.targets else None)
        vi_path = work.vi_path
        source = work.source
        out_path = work.out_path
        module = work.module
        internal = work.internal
        semantic_doc = work.semantic_doc
        source_identity = work.source_identity
        extraction_file = work.extraction_file
        quality_report = work.quality_report
        lowering = work.lowering
        c_call_contract = work.c_call_contract
        pseudo_text = work.pseudo_text
        subvi_text = work.subvi_text
        result = work.result
        fn_name = vi_to_function_name(vi_path, TargetLanguage.PYTHON)
        # Persist connector order used by codegen so callers can align args.
        from ..ir.types import TerminalDirection
        from ..ir.type_codec import terminal_to_dict

        params = [
            terminal_to_dict(t)
            for t in module.terminals
            if t.direction != TerminalDirection.OUTPUT
        ]
        returns = [
            terminal_to_dict(t)
            for t in module.terminals
            if t.direction != TerminalDirection.INPUT
        ]
        if source_identity is not None:
            try:
                unchanged = SourceIdentity.capture(vi_path).to_dict() == source_identity
            except OSError:
                unchanged = False
            if not unchanged:
                result.errors.append("source_changed_during_generation")
                extraction_file = None
        target_abis = ({"python": "scalar-or-ordered-tuple-v1"}
                       if TargetLanguage.PYTHON in work.targets else {})
        c_artifact = result.validation["artifacts"].get("c", {})
        if c_artifact.get("abi") and c_artifact.get("lowering") == "SUCCESS":
            target_abis["c"] = c_artifact["abi"]
        if not result.errors and (module.interface_status != "declared" or
                                  (module.dataflow_status == "complete" and not (lowering and lowering.has_unlowered))):
            self._application.context.scope.epoch()
            if TargetLanguage.PYTHON in work.targets:
                self.sdk.add_converted_vi(
                    str(vi_path),
                    {
                        "vi_name": module.vi_name,
                        "function_name": fn_name,
                        "source_file": str(out_path),
                        "ops": result.ast_ops,
                        "params": params,
                        "returns": returns,
                        "interface_status": module.interface_status,
                        "interface_diagnostics": list(module.interface_diagnostics),
                        "output_slots": dict(module.output_slots),
                        "signature_schema": 2,
                        "target_abis": target_abis,
                        "c_source_file": c_artifact.get("source_file", ""),
                        "c_header_file": c_artifact.get("header_file", ""),
                        "c_call_contract": c_call_contract,
                    },
                    source,
                )
            else:
                self.sdk.add_converted_signature(str(vi_path), {
                    "params": params, "returns": returns,
                    "interface_status": module.interface_status,
                    "output_slots": dict(module.output_slots),
                    "target_abis": target_abis,
                })
            work._sdk_recorded = True
        result.validation["lowering_status"] = (quality_report or {}).get("lowering_status", "UNKNOWN")
        if "llm" in (quality_report or {}):
            # LLM codegen 观测：outcome=used|fallback + reason/meta，供批量统计命中率。
            result.validation["llm_codegen"] = quality_report["llm"]
        if lowering and lowering.has_unlowered:
            result.validation["unresolved_calls"] = [
                u.subvi_path for u in lowering.unsupported if u.kind == "UnresolvedCall"
            ]
            # 全量未降阶条目（含 LLM 路径的 LlmStub/LlmPlaceholder，规则路径的 ViArray 等）。
            result.validation["unlowered"] = [
                {"kind": u.kind, "detail": (u.detail or u.source_line or "")[:160]}
                for u in lowering.unsupported
            ]
        report_dir = self.output_dir / "reports" / "artifacts"
        report_dir.mkdir(parents=True, exist_ok=True)
        for target, artifact in result.validation["artifacts"].items():
            artifact = reduce_artifact(target, artifact)
            result.validation["artifacts"][target] = artifact
            report_file = report_dir / "{}.{}.json".format(internal_artifact_key(vi_path), target)
            artifact["report_file"] = str(report_file)
            atomic_write_text(report_file, json.dumps({
                "schema_version": 1, "vi_path": str(vi_path), "target": target,
                "artifact": artifact,
            }, ensure_ascii=False, indent=2))
        from ..graph.call_graph import parse_call_graph
        from ..registry.hashing import sha256_text
        dependency_keys = []
        unresolved = []
        dependencies = set(result.subvi_deps) | set(parse_call_graph(internal.subvi_info).callee_paths)
        for dependency in sorted(dependencies):
            path = Path(dependency)
            if path.is_absolute():
                dependency_keys.append(canonical_path_key(path))
            else:
                unresolved.append(dependency)
        result.registration_facts = {
            "vi_path": canonical_path_key(vi_path), "source_identity": source_identity,
            "ir_file": result.validation.get("ir_file", ""), "ir_hash": compute_ir_hash(module),
            "interface_hash": parse_interface(internal.subvi_info).interface_hash,
            "semantic_hash": semantic_doc.semantic_hash,
            "semantic_state": "contributed" if semantic_doc.bindings else "empty",
            "dependency_keys": sorted(set(dependency_keys)), "unresolved_dependencies": unresolved,
            "extraction_file": str(extraction_file) if extraction_file else "",
            "vi_mode": module.mode, "capability_strategy": module.capability_strategy,
            "artifacts": result.validation["artifacts"],
            # A single run cannot certify the project's current SCC or dependency exports.
            "graph_qualified": False,
        }
        ai_identity = ai_policy_identity(self._ai_runtime,
                                        quality_gate=getattr(work.quality_gate, 'policy', None))
        ai_identity["llm_codegen"] = bool(
            TargetLanguage.PYTHON in work.targets and self._use_llm_codegen and self._ai_runtime.effective)
        result.registration_facts["ai_identity"] = ai_identity
        result.registration_facts["member_facts"] = member_facts(
            source_identity=source_identity, pseudo_hash=sha256_text(pseudo_text),
            subvi_hash=sha256_text(subvi_text), ir_hash=compute_ir_hash(module),
            interface_hash=result.registration_facts["interface_hash"],
            semantic_hash=semantic_doc.semantic_hash,
            semantic_state=result.registration_facts["semantic_state"],
            capability_strategy=module.capability_strategy, vi_mode=module.mode,
            ai_identity=ai_identity,
        )



    def _step_extract(self, vi_path: Path, *, use_fixture: bool) -> tuple[str, str, str]:
        pre = check_before_extract(vi_path)
        if not pre.ok and pre.error is not None:
            return "", "", pre.error.message
        if use_fixture:
            fixture = self._load_fixture(vi_path)
            if fixture:
                if fixture.get("error"):
                    return "", fixture.get("subvi_info", ""), fixture["error"]
                guard = check_after_extract(vi_path, fixture["pseudo"])
                if not guard.ok and guard.error is not None:
                    return "", fixture.get("subvi_info", ""), guard.error.message
                return fixture["pseudo"], fixture.get("subvi_info", ""), ""
        task = ConversionTask(vi_path=vi_path, target=TargetLanguage.PYTHON, output_dir=self.output_dir)
        extract = self._application.owner_call(getattr(self.agent, 'client', None), lambda: self.agent.extract(task))
        if extract.pseudo_code:
            return extract.pseudo_code, extract.subvi_info, ""
        return "", extract.subvi_info, "; ".join(extract.errors) or "extraction failed"

    @staticmethod
    def _load_fixture(vi_path: Path) -> dict[str, str] | None:
        candidates = [
            vi_path.parent / "pseudo" / f"{vi_path.stem}.extract.json",
            Path(__file__).resolve().parents[2] / "output" / "run1" / ".lv_trans" / "pseudo" / f"{vi_path.stem}.extract.json",
        ]
        for p in candidates:
            if not p.is_file():
                continue
            data = json.loads(p.read_text(encoding="utf-8"))
            pseudo = data.get("pseudo", "")
            if data.get("extraction_source") == "failed" and not pseudo.strip():
                errors = data.get("errors") or ["cached extraction failed"]
                return {"pseudo": "", "subvi_info": data.get("subvi_info", ""), "error": "; ".join(errors)}
            return {"pseudo": pseudo, "subvi_info": data.get("subvi_info", "")}
        return None
