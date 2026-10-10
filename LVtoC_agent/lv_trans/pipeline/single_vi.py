"""阶段1：单VI转换管线（指南 §4，11步）。

数据流：VI → 伪代码 → VI_AST → EnrichedVI_AST → IR → vi_modules/*.py → 验证 → SDK。
AI 只参与语义命名与结果校验；最终代码由 IR 模板生成。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..bridge.agent import ConversionTask, LvTransAgent, TargetLanguage
from ..codegen import generate_from_ir
from ..codegen.readability_plan import measure_readability
from ..compat.advisor_cycle import parse_advisor_graph_cycle
from ..ir import subvis_from_sdk
from ..ir.serialize import module_to_dict, compute_ir_hash
from ..artifacts import reduce_artifact, claim_artifact_paths
from ..batch.freshness import SourceIdentity, make_extraction_record, load_extraction_record, ai_policy_identity, member_facts
from ..common.atomic import atomic_write_text
from ..registry.hashing import canonical_path_key
from ..graph.interface_parser import parse_interface
from ..output_layout import ensure_guide_output_tree, guide_ir_dir, vi_modules_dir, internal_artifact_key, extract_record_path
from ..pipeline.code_quality_gate import run_code_quality_gate
from ..pipeline.ir_stage import build_module_from_enriched
from ..pipeline.validate import exec_python_file, validate_conversion_result, validate_python_file
from ..parser import PseudocodeParser
from ..sdk import SDKLibrary
from ..semantic import SemanticAnalyzer
from ..semantic.merge import apply_semantic_to_ir
from ..ai.result_validate import ai_validate_conversion
from ..ai.semantic_adapter import make_ai_semantic_fn
from ..ai.service import AiRuntime, resolve_ai_runtime
from ..bridge.extract_guard import check_after_extract, check_before_extract
from ..types.naming import bounded_path_component, normalize_filename, vi_to_function_name
from .fix_retry import try_auto_fix
from .prepare_vi import prepare_vi

# Guide §7.4 — syntax/runtime auto-fix cap before recording failure.
_MAX_EXEC_RETRIES = 3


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


class SingleVIPipeline:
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
    ):
        self.output_dir = output_dir.resolve()
        self.sdk = sdk or SDKLibrary()
        self.agent = agent or LvTransAgent()
        self.parser = PseudocodeParser()
        self.semantic = SemanticAnalyzer()
        self._ai_runtime = ai_runtime if ai_runtime is not None else resolve_ai_runtime(ai_client, use_ai=use_ai)
        self._ai_client = self._ai_runtime.client
        self._ai_fn = make_ai_semantic_fn(self._ai_client) if self._ai_runtime.effective else None
        self._use_llm_codegen = use_llm_codegen

    def run(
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
    ) -> SingleVIResult:
        vi_path = vi_path.resolve()
        ensure_guide_output_tree(self.output_dir)
        result = SingleVIResult(vi_path=str(vi_path), vi_name=vi_path.stem)
        # Fixture-only inputs may have no real VI; these remain non-registerable.
        try:
            source_identity = SourceIdentity.capture(vi_path).to_dict() if vi_path.is_file() else None
        except OSError as exc:
            result.errors.append("source_unavailable: " + str(exc))
            return result
        bound_record = None
        if extraction_record is not None:
            bound_record, freshness = load_extraction_record(extraction_record, vi_path)
            if not freshness.eligible:
                result.errors.extend(freshness.reasons)
                return result
            if ((pseudo is not None and pseudo != bound_record["pseudo_code"])
                    or (subvi_info is not None and subvi_info != bound_record["subvi_info"])):
                result.errors.append("extraction_material_mismatch")
                return result
            pseudo, subvi_info = bound_record["pseudo_code"], bound_record["subvi_info"]
        public_paths = [vi_modules_dir(self.output_dir) / normalize_filename(vi_path.name)]
        if emit_c:
            c_name = vi_to_function_name(vi_path, TargetLanguage.C)
            public_paths.extend(self.output_dir / "c" / (c_name + suffix) for suffix in (".c", ".h"))
        try:
            claim_artifact_paths(self.output_dir, vi_path, public_paths)
        except (OSError, ValueError) as exc:
            result.errors.append(str(exc))
            return result

        if pseudo is not None:
            pseudo_text, subvi_text, err = pseudo, subvi_info or "", ""
            if not err and pseudo_text:
                guard = check_after_extract(vi_path, pseudo_text)
                if not guard.ok and guard.error is not None:
                    err = guard.error.message
        else:
            pseudo_text, subvi_text, err = self._step_extract(vi_path, use_fixture=use_fixture)
        try:
            if source_identity is not None and SourceIdentity.capture(vi_path).to_dict() != source_identity:
                err = "source_changed_during_extraction"
        except OSError:
            err = "source_unavailable"
        if err:
            result.errors.append(err)
            result.steps.append("1.1 extract_aborted")
            return result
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

        # Signature fetching remains opt-in to the non-fixture extraction path.
        fetch_fn = None
        if not use_fixture:
            fetch_fn = lambda p: self.agent.client.get_subvi_info(p, need_pic=False)
        prepared = prepare_vi(
            vi_path, pseudo_text, subvi_text, self.sdk,
            parser=self.parser, semantic=self.semantic, fetch_fn=fetch_fn,
            ai_fn=self._ai_fn if self._ai_runtime.effective else None,
        )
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
            prepared.enriched, vi_path, internal.subvi_info, self.sdk, pseudo=internal.pseudo,
        )
        module = apply_semantic_to_ir(module, semantic_doc)
        result.steps.append("1.8 ir_ast")

        out_name = normalize_filename(vi_path.name)
        if export_ir:
            ir_path = guide_ir_dir(self.output_dir) / (internal_artifact_key(vi_path) + ".json")
            atomic_write_text(ir_path, json.dumps(module_to_dict(module), ensure_ascii=False, indent=2))
            result.validation["ir_file"] = str(ir_path)

        subvis = subvis_from_sdk(self.sdk, callees=list(module.callees))
        source, _, quality_report, lowering = generate_from_ir(
            module, subvis, TargetLanguage.PYTHON,
            use_llm=self._use_llm_codegen and self._ai_runtime.effective,
            ai_client=self._ai_client, sdk=self.sdk,
        )
        preliminary = validate_conversion_result(
            source=source,
            vi_name=result.vi_name,
            input_control_count=len(ast.input_controls),
            output_control_count=len(ast.output_controls),
            subvi_checks=vreport.subvi_checks,
            run_result=None,
        )
        interface_summary = {
            "terminals": [
                {
                    "name": terminal.name,
                    "direction": terminal.direction.value,
                    "type": terminal.lv_type.kind.value,
                }
                for terminal in module.terminals
            ]
        }
        quality_gate = run_code_quality_gate(
            vi_name=result.vi_name,
            vi_path=vi_path,
            target="python",
            source=source,
            output_dir=self.output_dir,
            interface=interface_summary,
            rule_checks=preliminary["checks"],
            quality_report=quality_report or {},
            lowering_report=lowering,
            ai_client=self._ai_client,
            ai_runtime=self._ai_runtime,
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
        atomic_write_text(out_path, source)
        result.source_file = str(out_path)
        result.steps.append("1.9 codegen")
        result.steps.append("1.9 optimize_review")

        result.validation["artifacts"] = {
            "python": {"generated": True, "source_file": str(out_path),
                       "readability": quality_gate.readability,
                       "contract": quality_gate.readability.get("contract", {}),
                       "lowering": lowering.status if lowering else "not_verified",
                       "compile": "not_run", "runtime": "not_run", "behavior": "not_verified"},
        }
        if emit_c:
            # Shared assessment, independent C status; Python remains the primary artifact.
            from ..types.naming import vi_to_function_name as _fn_name

            c_source, header_content, c_quality, c_lowering = generate_from_ir(
                module, subvis, TargetLanguage.C, use_llm=False, ai_client=self._ai_client, sdk=self.sdk,
            )
            c_dir = self.output_dir / "c"
            c_dir.mkdir(parents=True, exist_ok=True)
            c_fn = _fn_name(vi_path, TargetLanguage.C)
            atomic_write_text(c_dir / f"{c_fn}.h", header_content or "")
            atomic_write_text(c_dir / f"{c_fn}.c", c_source)
            result.validation["c_files"] = [str(c_dir / f"{c_fn}.h"), str(c_dir / f"{c_fn}.c")]
            result.validation["artifacts"]["c"] = {
                "generated": True, "source_file": str(c_dir / f"{c_fn}.c"),
                "header_file": str(c_dir / f"{c_fn}.h"), "files": result.validation["c_files"],
                "syntax": "not_run",
                "abi": (c_quality or {}).get("abi", "legacy-scalar-v1"),
                "runtime_delivery": (c_quality or {}).get("runtime_delivery", "legacy"),
                "readability": (c_quality or {}).get("readability", {}),
                "contract": (c_quality or {}).get("readability", {}).get("contract", {}),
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

        syntax = validate_python_file(out_path)
        result.validation["artifacts"]["python"]["syntax"] = "passed" if syntax.get("syntax_ok") else "failed"
        result.validation["syntax_ok"] = syntax.get("syntax_ok", False)
        if not syntax.get("syntax_ok"):
            result.errors.append(syntax.get("error", "syntax check failed"))
        result.steps.append("1.10 validate_syntax")

        run_result = None
        if run_exec:
            for attempt in range(1, _MAX_EXEC_RETRIES + 1):
                run_result = exec_python_file(out_path, working_directory=self.output_dir)
                if run_result.get("run_ok"):
                    break
                fixed = try_auto_fix(source, run_result)
                if not fixed or fixed == source:
                    break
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
            artifact.update(readability=measured, contract=contract, post_gate_repair=True)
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
        target_abis = {"python": "scalar-or-ordered-tuple-v1"}
        c_artifact = result.validation["artifacts"].get("c", {})
        if c_artifact.get("abi") and c_artifact.get("lowering") == "SUCCESS":
            target_abis["c"] = c_artifact["abi"]
        if not result.errors and (module.interface_status != "declared" or
                                  (module.dataflow_status == "complete" and not (lowering and lowering.has_unlowered))):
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
                },
                source,
            )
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
        ai_identity = ai_policy_identity(self._ai_runtime)
        ai_identity["llm_codegen"] = bool(self._use_llm_codegen and self._ai_runtime.effective)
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
        return result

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
        extract = self.agent.extract(task)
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
