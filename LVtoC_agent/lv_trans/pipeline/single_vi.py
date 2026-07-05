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
from ..compat import normalize_advisor_output, parse_raw_output
from ..ir import subvis_from_sdk
from ..ir.serialize import module_to_dict
from ..output_layout import ensure_guide_output_tree, guide_ir_dir, vi_modules_dir
from ..pipeline.ir_stage import build_module_from_pseudo
from ..pipeline.validate import exec_python_file, validate_conversion_result, validate_python_file
from ..parser import PseudocodeParser
from ..sdk import SDKLibrary
from ..semantic import SemanticAnalyzer
from ..semantic.document import build_semantic_document
from ..semantic.merge import apply_semantic_to_ir
from ..ai.result_validate import ai_validate_conversion
from ..ai.semantic_adapter import make_ai_semantic_fn
from ..ai.service import resolve_ai_client
from ..bridge.extract_guard import check_after_extract, check_before_extract
from ..types.naming import normalize_filename, vi_to_function_name
from .fix_retry import try_auto_fix
from .subvi_cache import ensure_subvi_signatures, register_subvi_from_info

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
    ):
        self.output_dir = output_dir.resolve()
        self.sdk = sdk or SDKLibrary()
        self.agent = agent or LvTransAgent()
        self.parser = PseudocodeParser()
        self.semantic = SemanticAnalyzer()
        self._ai_client = resolve_ai_client(ai_client, use_ai=use_ai)
        self._ai_fn = make_ai_semantic_fn(self._ai_client) if self._ai_client.enabled else None

    def run(
        self,
        vi_path: Path,
        *,
        use_fixture: bool = True,
        pseudo: str | None = None,
        subvi_info: str | None = None,
        run_exec: bool = False,
        export_ir: bool = True,
    ) -> SingleVIResult:
        vi_path = vi_path.resolve()
        ensure_guide_output_tree(self.output_dir)
        result = SingleVIResult(vi_path=str(vi_path), vi_name=vi_path.stem)

        if pseudo is not None:
            pseudo_text, subvi_text, err = pseudo, subvi_info or "", ""
            if not err and pseudo_text:
                guard = check_after_extract(vi_path, pseudo_text)
                if not guard.ok and guard.error is not None:
                    err = guard.error.message
        else:
            pseudo_text, subvi_text, err = self._step_extract(vi_path, use_fixture=use_fixture)
        if err:
            result.errors.append(err)
            result.steps.append("1.1 extract_aborted")
            return result
        result.steps.append("1.1 extract")

        ast = self.parser.parse(vi_path, pseudo_text)
        result.ast_ops = len(ast.operations)
        result.subvi_deps = list(ast.subvi_dependencies)
        result.steps.append("1.2 parse")

        register_subvi_from_info(self.sdk, str(vi_path), subvi_text)
        fetch_fn = None
        if not use_fixture and pseudo is None:
            fetch_fn = lambda p: self.agent.client.get_subvi_info(p, need_pic=False)
        pending = ensure_subvi_signatures(ast, self.sdk, fetch_fn=fetch_fn)
        if pending:
            for dep in pending:
                result.steps.append(f"1.3 subvi pending: {Path(dep).name}")
        result.steps.append("1.3 subvi_cache")

        fixes, vreport = self.semantic.verify_params(ast, self.sdk)
        var_sem = self.semantic.trace_variables(ast, self.sdk)

        raw = parse_raw_output(vi_path, pseudo_text, subvi_text)
        internal = normalize_advisor_output(raw)
        semantic_doc = build_semantic_document(
            internal,
            ai_fn=self._ai_fn,
            use_ai_if_configured=self._ai_fn is None,
        )
        var_sem = self.semantic.apply_semantic_bindings(var_sem, semantic_doc.bindings)
        result.validation["semantic_sources"] = semantic_doc.sources
        result.validation["semantic_confidence"] = semantic_doc.confidence

        enriched = self.semantic.enrich(ast, fixes, var_sem, self.sdk, report=vreport)
        result.steps.append("1.4 verify_params")
        result.steps.append("1.5 trace_variables")
        result.steps.append("1.6 enum_cluster")
        result.steps.append("1.7 enrich")
        result.validation["connector_ok"] = enriched.validation.connector_ok
        result.validation["named_vars"] = len(var_sem)

        module = build_module_from_pseudo(
            vi_path, internal.pseudo, internal.subvi_info, self.sdk,
        )
        module = apply_semantic_to_ir(module, semantic_doc)
        result.steps.append("1.8 ir_ast")

        out_name = normalize_filename(vi_path.name)
        if export_ir:
            ir_path = guide_ir_dir(self.output_dir) / (Path(out_name).stem + ".json")
            ir_path.write_text(
                json.dumps(module_to_dict(module), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            result.validation["ir_file"] = str(ir_path)

        subvis = subvis_from_sdk(self.sdk)
        source, _, quality_report, lowering = generate_from_ir(module, subvis, TargetLanguage.PYTHON)
        py_dir = vi_modules_dir(self.output_dir)
        out_path = py_dir / out_name
        out_path.write_text(source, encoding="utf-8")
        result.source_file = str(out_path)
        result.steps.append("1.9 codegen")

        syntax = validate_python_file(out_path)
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
                out_path.write_text(source, encoding="utf-8")
                result.steps.append(f"1.10 exec_fix_attempt_{attempt}")
            result.validation["run_ok"] = bool(run_result and run_result.get("run_ok"))
            if run_result and not run_result.get("run_ok"):
                err = run_result.get("error") or (run_result.get("stderr") or "runtime failed")[:200]
                result.errors.append(err)
            result.steps.append("1.10 exec")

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
        ai_check = ai_validate_conversion(
            vi_name=result.vi_name,
            source=source,
            rule_checks=result_check["checks"],
            pseudo_excerpt=pseudo_text[:3000],
            ai_client=self._ai_client,
        )
        result.validation["ai_validation"] = ai_check
        if not ai_check["passed"] and ai_check.get("source") == "ai":
            result.errors.append(f"AI validation: {', '.join(ai_check.get('issues', [])[:3])}")
        elif not result_check["result_ok"] and not result.errors:
            failed = [c["item"] for c in result_check["checks"] if not c["ok"]]
            result.errors.append(f"result validation failed: {', '.join(failed)}")
        result.steps.append("1.11 result_validate")

        fn_name = vi_to_function_name(vi_path, TargetLanguage.PYTHON)
        self.sdk.add_converted_vi(
            str(vi_path),
            {
                "vi_name": module.vi_name,
                "function_name": fn_name,
                "source_file": str(out_path),
                "ops": result.ast_ops,
            },
            source,
        )
        result.validation["lowering_status"] = (quality_report or {}).get("lowering_status", "UNKNOWN")
        if lowering and lowering.has_unlowered:
            result.validation["unresolved_calls"] = [
                u.subvi_path for u in lowering.unsupported if u.kind == "UnresolvedCall"
            ]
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
