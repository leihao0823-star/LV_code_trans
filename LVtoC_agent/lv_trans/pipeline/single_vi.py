"""阶段1：单VI转换管线（指南 §4，11步骨架）。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..bridge.agent import ConversionTask, LvTransAgent, TargetLanguage
from ..codegen import generate_from_ir
from ..compat import normalize_advisor_output, parse_raw_output
from ..ir import subvis_from_sdk
from ..pipeline.ir_stage import build_module_from_pseudo
from ..pipeline.validate import validate_python_file
from ..parser import PseudocodeParser
from ..sdk import SDKLibrary
from ..semantic import SemanticAnalyzer
from ..types.naming import vi_to_function_name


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
    M1 管线：1.1 提取 → 1.2 Parser → 1.3 子VI签名 → 1.8 IR → 1.9 CodeGen。
    1.4–1.7 语义增强与 1.10–1.11 验证在后续迭代补齐。
    """

    def __init__(self, *, output_dir: Path, sdk: SDKLibrary | None = None, agent: LvTransAgent | None = None):
        self.output_dir = output_dir.resolve()
        self.sdk = sdk or SDKLibrary()
        self.agent = agent or LvTransAgent()
        self.parser = PseudocodeParser()
        self.semantic = SemanticAnalyzer()

    def run(self, vi_path: Path, *, use_fixture: bool = True) -> SingleVIResult:
        vi_path = vi_path.resolve()
        result = SingleVIResult(vi_path=str(vi_path), vi_name=vi_path.stem)

        pseudo, subvi_info, err = self._step_extract(vi_path, use_fixture=use_fixture)
        if err:
            result.errors.append(err)
            return result
        result.steps.append("1.1 extract")

        ast = self.parser.parse(vi_path, pseudo)
        result.ast_ops = len(ast.operations)
        result.subvi_deps = list(ast.subvi_dependencies)
        result.steps.append("1.2 parse")

        for dep in ast.subvi_dependencies:
            if self.sdk.get_subvi_signature(dep) is None:
                result.steps.append(f"1.3 subvi pending: {Path(dep).name}")
        result.steps.append("1.3 subvi_cache")

        fixes, vreport = self.semantic.verify_params(ast, self.sdk)
        var_sem = self.semantic.trace_variables(ast, self.sdk)
        enriched = self.semantic.enrich(ast, fixes, var_sem, self.sdk, report=vreport)
        result.steps.append("1.4 verify_params")
        result.steps.append("1.5 trace_variables")
        result.steps.append("1.6 enum_cluster")
        result.steps.append("1.7 enrich")
        result.validation["connector_ok"] = enriched.validation.connector_ok
        result.validation["named_vars"] = len(var_sem)

        raw = parse_raw_output(vi_path, pseudo, subvi_info)
        internal = normalize_advisor_output(raw)
        module = build_module_from_pseudo(
            vi_path, internal.pseudo, internal.subvi_info, self.sdk,
        )
        result.steps.append("1.8 ir_ast")

        subvis = subvis_from_sdk(self.sdk)
        source, _, quality_report, lowering = generate_from_ir(module, subvis, TargetLanguage.PYTHON)
        py_dir = self.output_dir / "python"
        py_dir.mkdir(parents=True, exist_ok=True)
        out_name = vi_path.stem.replace(" ", "_") + ".py"
        out_path = py_dir / out_name
        out_path.write_text(source, encoding="utf-8")
        result.source_file = str(out_path)
        result.steps.append("1.9 codegen")

        syntax = validate_python_file(out_path)
        result.validation["syntax_ok"] = syntax.get("syntax_ok", False)
        if not syntax.get("syntax_ok"):
            result.errors.append(syntax.get("error", "syntax check failed"))
        result.steps.append("1.10 validate_syntax")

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
        result.steps.append("1.11 validation_pending")
        return result

    def _step_extract(self, vi_path: Path, *, use_fixture: bool) -> tuple[str, str, str]:
        if use_fixture:
            fixture = self._load_fixture(vi_path)
            if fixture:
                return fixture["pseudo"], fixture.get("subvi_info", ""), ""
        task = ConversionTask(vi_path=vi_path, target=TargetLanguage.PYTHON, output_dir=self.output_dir)
        extract = self.agent.extract(task)
        if extract.pseudo_code:
            return extract.pseudo_code, extract.subvi_info, ""
        return "", "", "; ".join(extract.errors) or "extraction failed"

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
            return {"pseudo": data.get("pseudo", ""), "subvi_info": data.get("subvi_info", "")}
        return None
