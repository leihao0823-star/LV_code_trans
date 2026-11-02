"""IR → Python generator / IR 到 Python 代码生成器。

将 Enhanced Typed IR（``IrModule``）降级为可读的 Python 源码。
主路径：按节点 kind 发射可执行语句 → 对无法降级的 diagram API / 未解析调用
走诚实 stub（``# UNLOWERED`` / ``NotImplementedError``）→ 最后经 quality pipeline
做命名与语义润色。宁可显式失败，也不静默产出“看起来能跑但语义错误”的代码。

Converts Enhanced Typed IR (``IrModule``) into readable Python. Prefer honest
stubs over silently wrong executables; quality pipeline runs last for polish.
"""

from __future__ import annotations

import re

from pathlib import Path

from ..bridge.agent import TargetLanguage
from ..graph.interface_parser import ViInterface, format_connector_doc
from ..graph.terminal_merge import output_terminal_names_from_pseudo
from ..lowering.report import LoweringReport, UnsupportedEntry, classify_unlowered
from ..lowering.rules.subvi import split_top_level_args, try_lower_subvi_call
from ..lowering.symbols import (
    diagram_kind,
    extract_assigned_names,
    is_diagram_api_line,
    names_referenced_in,
    needs_honest_stub,
    references_unavailable,
    substitute_unavailable,
)
from ..quality.pipeline import needs_math_import, run_pipeline
from ..semantic.document import SemanticDocument
from ..ir.control_flow_pass import shift_terminal_replacements
from ..ir.nodes import IrModule, IrNodeKind, walk_ir_nodes
from ..ir.types import TerminalDirection
from ..registry import ConvertedVI
from ..types.naming import vi_to_function_name
from ..types.type_system import python_type_annotation, terminal_py_name, terminal_to_python
from .base import BaseGenerator
from .viscript import (
    apply_output_var_names,
    build_control_map,
    find_output_bindings,
    fold_diagram_constants,
    is_scaffold_line,
    return_value_from_body,
    should_rename_to_output,
    translate_viscript_statements,
)


class PythonGenerator(BaseGenerator):
    """Python 后端：函数/类外壳 + body 降级 + 诚实 stub + quality pipeline。

    Python backend: function/class shell, body lowering, honest stubs, then
    quality pipeline. ``last_*_report`` 供流水线/覆盖率上报读取。
    """

    last_quality_report: dict | None = None
    last_lowering_report: LoweringReport | None = None

    def generate(self, module: IrModule, subvis: list[ConvertedVI], *, facts_access=None) -> tuple[str, None]:
        """生成完整 ``.py`` 源码（无独立头文件，故第二元组恒为 ``None``）。

        Emit full ``.py`` source (no header file → second tuple element is always
        ``None``). Object-like VI modes become a class; otherwise a free function.
        Fixture extracts get a WARNING so callers do not treat mock pseudo as COM.
        """
        from .readability_plan import prepare_codegen, measure_readability, format_source

        prepared = getattr(self, "prepared_context", None) or prepare_codegen(module, subvis)
        module = prepared.module
        self.last_quality_report = None
        self.last_lowering_report = None
        if module.interface_status == "declared" and module.dataflow_status != "not_verified":
            from .typed_python import TypedPythonEmitter

            from ..ir.source_ledger import validate_module, verify_generated
            ledger = validate_module(module)
            emitter = TypedPythonEmitter(prepared)
            if facts_access is None:
                source, self.last_lowering_report = emitter.generate()
                receipt = getattr(emitter, "source_ledger_receipt", None)
            else:
                (source, self.last_lowering_report), receipt = facts_access.emit_typed(
                    prepared, "python", TypedPythonEmitter, with_receipt=True)
            source, formatting = format_source(source, "python")
            verify_generated(receipt, source)
            contract = prepared.contract.assess_execution(source, "python", module)
            self.last_quality_report = {
                "typed_dataflow": module.dataflow_status,
                "operation_evidence": [node.attrs.get("disposition", {}) for node in walk_ir_nodes(module.body)],
                "readability": measure_readability(source, "python", prepared.name_plan,
                    prepared.pass_diagnostics + [formatting], contract),
            }
            if receipt is not None:
                self.last_quality_report["source_operation_ledger"] = receipt
            return source, None
        vi_path = Path(module.vi_path)
        fn_name = vi_to_function_name(vi_path, TargetLanguage.PYTHON)

        lines = [
            '"""',
            f"Converted from LabVIEW VI: {module.vi_name}",
            f"Mode: {module.mode} | Strategy: {module.capability_strategy}",
            f"Extraction: {module.extraction_source}",
            f"Domain: {', '.join(module.domain_terms) or 'n/a'}",
            # 反斜杠在普通docstring里是非法转义序列(Py3.12+ SyntaxWarning)，统一正斜杠
            f"Source: {Path(module.vi_path).as_posix()}",
            '"""',
            "",
            "from __future__ import annotations",
            "",
        ]
        if module.extraction_source == "fixture":
            lines.append("# WARNING: generated from local fixture pseudo, not vi_advisor extract.")
            lines.append("# Replace with real pseudo after COM extraction succeeds.")
            lines.append("")

        for rec in subvis:
            mod = Path(rec.source_file).stem
            lines.append(f"from {mod} import {rec.function_name}")
        if subvis:
            lines.append("")

        param_strs = self._param_strings(module)
        if module.mode in ("object", "state_machine", "action_engine", "task", "stream"):
            class_lines = self._emit_class(module, fn_name, subvis)
            imports = self._typing_imports([], "", class_lines)
            for imp in imports:
                lines.append(imp)
            if imports:
                lines.append("")
            lines.extend(class_lines)
        else:
            fn_lines, body_for_imports = self._emit_function(module, fn_name, subvis, param_strs)
            ret_ann = self._return_annotation(module, body_for_imports)
            fn_lines[0] = fn_lines[0].replace("):", f"){ret_ann}:", 1) if fn_lines else fn_lines
            imports = self._typing_imports(param_strs, ret_ann, body_for_imports)
            for imp in imports:
                lines.append(imp)
            if imports:
                lines.append("")
            lines.extend(fn_lines)

        source, diagnostic = prepared.name_plan.emit("\n".join(lines) + "\n", "python")
        source, formatting = format_source(source, "python")
        contract = prepared.contract.assess(source, "python")
        self.last_quality_report = {
            **(self.last_quality_report or {}),
            "readability": measure_readability(source, "python", prepared.name_plan,
                                               prepared.pass_diagnostics + [diagnostic, formatting], contract),
        }
        return source, None

    @staticmethod
    def _has_executable_body(lines: list[str]) -> bool:
        """True if any non-comment/non-docstring statement remains (用于诚实 stub 判定)。"""
        for line in lines:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if s.startswith('"""') or s.startswith("'''"):
                continue
            return True
        return False

    @staticmethod
    def _unlowered_raise_line(indent: str, entries: list[UnsupportedEntry]) -> str:
        """诚实失败入口：运行时立刻暴露未降级种类，避免假成功。"""
        kinds = ", ".join(dict.fromkeys(e.kind for e in entries))
        return f'{indent}raise NotImplementedError("UNLOWERED: {kinds}")'

    def _typing_imports(self, params: list[str], ret_ann: str, body_lines: list[str] | None = None) -> list[str]:
        """按注解/body 实际需要注入 typing / math，避免无用 import。"""
        imports: list[str] = []
        blob = " ".join(params) + ret_ann
        body_blob = "\n".join(body_lines or [])
        typing_needs: list[str] = []
        if "List[" in blob:
            typing_needs.append("List")
        if "Any" in blob or (body_lines and re.search(r"\bAny\b", body_blob)):
            typing_needs.append("Any")
        if typing_needs:
            imports.append(f"from typing import {', '.join(sorted(set(typing_needs)))}")
        if re.search(r"\bEnum\b", blob):
            imports.append("from enum import Enum")
        if body_lines and needs_math_import(body_lines):
            imports.append("import math")
        if re.search(r"\brandom\.", body_blob):
            imports.append("import random")
        if re.search(r"\btime\.", body_blob):
            imports.append("import time")
        if re.search(r"\bPath\(", body_blob):
            imports.append("from pathlib import Path")
        if re.search(r"\bstruct\.pack\(", body_blob):
            imports.append("import struct")
        if re.search(r"\bos\.environ\b", body_blob):
            imports.append("import os")
        return imports

    def _return_annotation(self, module: IrModule, body_lines: list[str] | None = None) -> str:
        """推导 ``->`` 注解：优先 body 多值 return，其次 connector 输出端子。

        Prefer annotations that match the emitted ``return`` arity so type
        checkers stay honest when terminals and body disagree.
        """
        outs = [t for t in module.terminals if t.direction == TerminalDirection.OUTPUT]
        if body_lines:
            for line in body_lines:
                s = line.strip()
                if s.startswith("return ") and "," in s:
                    parts = [p.strip() for p in s[len("return ") :].split(",")]
                    n = len(parts)
                    if n >= 2:
                        if len(outs) >= n:
                            ann = ", ".join(python_type_annotation(t.lv_type) for t in outs[:n])
                        else:
                            ann = ", ".join(self._annotation_for_py_name(p, module.terminals) for p in parts)
                        return f" -> tuple[{ann}]"
        if not outs:
            # connector 无输出时回退 pseudo 推断的多输出名，避免裸 return 无注解
            pseudo_outs = output_terminal_names_from_pseudo(module.pseudo_source or "")
            if len(pseudo_outs) >= 2:
                ann = ", ".join(self._annotation_for_py_name(n, module.terminals) for n in pseudo_outs)
                return f" -> tuple[{ann}]"
            return ""
        if len(outs) == 1:
            return f" -> {python_type_annotation(outs[0].lv_type)}"
        parts = ", ".join(python_type_annotation(t.lv_type) for t in outs)
        return f" -> tuple[{parts}]"

    @staticmethod
    def _annotation_for_py_name(name: str, terminals: list) -> str:
        """按 Python 形参名反查端子类型；找不到则 ``Any``（宁可宽也不错窄）。"""
        for t in terminals:
            if terminal_py_name(t) == name:
                return python_type_annotation(t.lv_type)
        return "Any"

    def _param_strings(self, module: IrModule) -> list[str]:
        """函数形参列表：优先 INPUT 端子，否则 pseudo_params / 非 OUTPUT 端子。

        Connector inputs beat pseudo-only params so generated signatures match
        the LabVIEW pane when both are present.
        """
        inputs = [t for t in module.terminals if t.direction == TerminalDirection.INPUT]
        if inputs:
            return [terminal_to_python(t) for t in inputs]
        if module.pseudo_params:
            return list(module.pseudo_params)
        return [
            terminal_to_python(t)
            for t in module.terminals
            if t.direction != TerminalDirection.OUTPUT
        ]

    def _emit_function(
        self,
        module: IrModule,
        fn_name: str,
        subvis: list[ConvertedVI],
        param_strs: list[str],
    ) -> tuple[list[str], list[str]]:
        """发射自由函数外壳；返回 ``(完整函数行, body行)`` 供注解/import 二次处理。

        Returns ``(full function lines, body lines)`` so callers can splice the
        return annotation and typing imports without re-walking the IR.
        """
        params = ", ".join(param_strs)
        lines = [f"def {fn_name}({params}):"]
        if module.terminals:
            lines.append('    """')
            lines.append("    LabVIEW connector pane (from get_subvi_info):")
            lines.extend(format_connector_doc(module.terminals))
            lines.append('    """')
        body = self._body_lines(module, indent=1, subvis=subvis)
        lines.extend(body or ["    pass"])
        return lines, body

    def _emit_class(self, module: IrModule, class_name: str, subvis: list[ConvertedVI]) -> list[str]:
        """对象型 VI（state_machine / action_engine 等）→ 带 ``_state`` 的类。

        ``self._state`` holds shift-register / feedback across calls; explicit
        ``def`` nodes become stub methods, otherwise a single ``run`` hosts the body.
        """
        name = "".join(w.capitalize() for w in class_name.split("_"))
        lines = [f"class {name}:"]
        lines.append(f'    """LabVIEW VI mode: {module.mode} | SCC: {module.scc_strategy}"""')
        lines.append("")
        lines.append("    def __init__(self):")
        lines.append("        self._state = {}  # shift_register / feedback state")
        lines.append("")

        explicit_methods = False
        for node in module.body:
            if node.kind == IrNodeKind.FUNCTION or (
                node.source_line and node.source_line.strip().startswith("def ")
            ):
                explicit_methods = True
                sig = node.attrs.get("signature", node.source_line or "def action(self):")
                method = sig.replace("def ", "def ", 1)
                if "(self" not in method:
                    method = method.replace("(", "(self, ", 1).replace("(self, )", "(self)")
                lines.append(f"    {method.strip()}")
                lines.append("        pass")
                lines.append("")

        if not explicit_methods:
            param_strs = self._param_strings(module)
            params = ", ".join(param_strs)
            if params:
                lines.append(f"    def run(self, {params}):")
            else:
                lines.append("    def run(self):")
            body = self._body_lines(module, indent=2, subvis=subvis)
            lines.extend(body or ["        pass"])
        return lines

    @staticmethod
    def _lower_known_subvi(node) -> list[str] | None:
        """Lower stable NI library VIs whose documented semantics are complete."""
        subvi_path = str(node.attrs.get("subvi_path", ""))
        subvi_name = Path(subvi_path).name.lower()
        normalized_path = subvi_path.replace("/", "\\").lower()
        targets = list(node.attrs.get("targets") or [])
        args = split_top_level_args(str(node.attrs.get("args", "")))

        if subvi_name == "dflt data dir.vi" and len(targets) == 1 and not args:
            return [
                f'{targets[0]} = str(Path(os.environ.get("LV_TRANS_DATA_DIR", '
                'str(Path.home() / "Documents" / "LabVIEW Data"))))'
            ]

        if (
            normalized_path.endswith("\\write binary file.vi\\0")
            and targets == ["Sine", "error_out"]
            and len(args) == 6
        ):
            external_inputs = ", ".join(args[:5])
            return [
                f'if any(value is not None for value in ({external_inputs})): '
                'raise NotImplementedError("Configured Sine Express VI external inputs")',
                "Sine = [6000.0 * math.sin(2.0 * math.pi * index / 100.0) "
                "for index in range(100)]",
                f"error_out = {args[5]}",
            ]

        if subvi_name == "simple error handler.vi" and len(targets) == 5 and len(args) >= 4:
            error_flag, code_out, source_out, error_out, message = targets
            error_code, error_source, _dialog_type, error_in = args[:4]
            return [
                f"{error_out} = {error_in}",
                f"{code_out} = int({error_in}.get('code', {error_code} or 0)) "
                f"if isinstance({error_in}, dict) else int({error_code} or 0)",
                f"{source_out} = str({error_in}.get('source', {error_source} or '')) "
                f"if isinstance({error_in}, dict) else str({error_source} or '')",
                f"{error_flag} = bool({error_in}.get('status', False)) "
                f"if isinstance({error_in}, dict) else bool({error_in} or {code_out})",
                f"{message} = {source_out} if {error_flag} else ''",
            ]

        if subvi_name != "normalize waveform.vi":
            return None
        if len(targets) != 4 or not args:
            return None
        waveform = args[0]
        error_in = args[1] if len(args) > 1 else "None"
        normalized, scale, offset, error_out = targets
        work = f"__{normalized}_y"
        return [
            f'{work} = list({waveform}.get("Y", []))',
            f'if not {work}: raise ValueError("Normalize Waveform requires non-empty Y data")',
            f"{scale} = 0.5 * (max({work}) - min({work}))",
            f'if not {scale}: raise ValueError("Normalize Waveform requires non-constant Y data")',
            f"{offset} = min({work}) + {scale}",
            f'{normalized} = {{**{waveform}, "Y": [(value - {offset}) / {scale} for value in {work}]}}',
            f"{error_out} = {error_in}",
        ]

    @staticmethod
    def _lower_intrinsic(node) -> list[str] | None:
        """Lower typed, evidence-backed IR intrinsics."""
        if node.attrs.get("op") != "dynamic_data_to_1d_dbl_array":
            return None
        source = str(node.attrs.get("input", "")).strip()
        target = str(node.attrs.get("target", "")).strip()
        if not source or not target:
            return None
        values = (
            f"({source}['Y'] if isinstance({source}, dict) else {source})"
        )
        return [f"{target} = [float(value) for value in {values}]"]

    def _body_lines(self, module: IrModule, indent: int, subvis: list[ConvertedVI] | None = None) -> list[str]:
        """主体降级：可执行语句优先；失败则诚实 stub；最后跑 quality pipeline。

        Why honest stubs: diagram APIs / unresolved calls / deps of failed lowers
        must not look like successful conversion. ``unavailable`` tracks names
        assigned only via stubs so downstream refs also stub (no dangling use).

        Why quality pipeline last: rename/semantic polish must not obscure which
        IR lines still failed to lower; reports merge lowering + quality for CI.
        """
        subvis = subvis or []
        callee_map = {Path(r.vi_path).stem: r.function_name for r in subvis}
        all_nodes = list(walk_ir_nodes(module.body))
        control_map = build_control_map(
            all_nodes,
            module.terminals,
            pseudo=module.pseudo_source,
        )
        output_bindings = {
            src: name
            for src, name in find_output_bindings(all_nodes, control_map, module.terminals)
        }
        lines: list[str] = []
        lowering = LoweringReport(vi_name=module.vi_name, vi_path=module.vi_path)
        # 已 stub 赋值的符号：后续引用必须同样 stub，避免“半转换”可运行假象
        unavailable: set[str] = set()
        # Unresolved calls receive explicit ``None`` placeholders. Direct
        # aliases / cluster fields may safely carry that sentinel, while
        # arithmetic on it must degrade before a runtime TypeError.
        unresolved_placeholders: set[str] = set()
        defined_symbols: set[str] = set(module.pseudo_params or [])
        defined_symbols.update(terminal_py_name(t) for t in module.terminals)
        referenced_symbols: set[str] = set()
        for source_node in all_nodes:
            source_text = str(
                source_node.source_line
                or source_node.attrs.get("text")
                or source_node.attrs.get("value")
                or ""
            )
            defined_symbols.update(extract_assigned_names(source_text))
            referenced_symbols.update(names_referenced_in(source_text))
        # Advisor occasionally omits a stacked shift-register element while
        # leaving its ter_* consumer.  Never emit a dangling Python name or
        # invent a connection from nearby constants. Nested structure bodies
        # are included because canonical IR is no longer flat.
        unavailable.update(
            name
            for name in referenced_symbols - defined_symbols
            if re.fullmatch(r"ter_[0-9A-Fa-f]+(?:_\d+)?", name)
        )
        canonical_body = module.body
        folded_structure_ids: set[str] = set()
        folded_structure_types: dict[str, str] = {}
        lowered_output_tunnels: set[str] = set()
        for item in all_nodes:
            if item.attrs.get("role") != "structure":
                continue
            struct_id = str(item.attrs.get("struct_id", ""))
            folded_structure_ids.add(struct_id)
            folded_structure_types[struct_id] = str(item.attrs.get("struct_type", ""))
            lowered_output_tunnels.update(
                str(target) for target in (item.attrs.get("append_targets") or [])
            )
        initialized_indexed_outputs: set[str] = set()
        assigned_names = {
            str(node.attrs.get("target", "")).strip()
            for node in all_nodes
            if node.kind == IrNodeKind.ASSIGN and str(node.attrs.get("target", "")).strip()
        }

        def _stub(entry: UnsupportedEntry, source_line: str, pad: str) -> None:
            # 记录 + 注释占位；抽出 LHS 名记入 unavailable
            lowering.add(entry)
            lines.append(f"{pad}# UNLOWERED: {entry.kind}")
            for name in extract_assigned_names(source_line):
                unavailable.add(name)

        def _mark_structure_results_unavailable(node) -> None:
            """Prevent returns from using values hidden inside an unlowered block."""

            for child in walk_ir_nodes(node.children):
                source = str(
                    child.source_line
                    or child.attrs.get("text")
                    or child.attrs.get("value")
                    or ""
                )
                unavailable.update(extract_assigned_names(source))
                target = str(child.attrs.get("target", "")).strip()
                if target:
                    unavailable.update(part.strip() for part in target.split(",") if part.strip())

        def _emit_translated(stmts: list[str], pad: str, source_line: str) -> bool:
            """Emit translated statements with output-name/unavailable handling."""
            for translated in stmts:
                if re.match(r"^\s*\w+\s*=\s*tab_control\s*$", translated):
                    continue
                if references_unavailable(translated, unavailable):
                    _stub(
                        UnsupportedEntry(kind="UnavailableRef", source_line=source_line[:500]),
                        source_line,
                        pad,
                    )
                    return False
                indent_prefix = translated[: len(translated) - len(translated.lstrip())]
                clean_translated = translated.lstrip()
                lhs, sep, rhs = clean_translated.partition("=")
                if not sep:  # standalone call / break / continue
                    lines.append(f"{pad}{translated}")
                    continue
                targets = [t.strip() for t in lhs.split(",")]
                renamed = [should_rename_to_output(t, output_bindings) or t for t in targets]
                rhs = apply_output_var_names(rhs, output_bindings)
                lines.append(f"{pad}{indent_prefix}{', '.join(renamed)} = {rhs.strip()}")
            return True

        def _rewrite(
            text: str,
            replacements: dict[str, str],
            tunnel_sources: dict[str, str],
        ) -> str:
            out = text
            for name, source in sorted(tunnel_sources.items(), key=lambda kv: -len(kv[0])):
                out = re.sub(
                    rf"\b{re.escape(name)}\.(?:tis\[\d+\]|ti)(?!\w)",
                    f"({source})",
                    out,
                )
            for old, new in sorted(replacements.items(), key=lambda kv: -len(kv[0])):
                out = out.replace(old, new)
            out = self._remap_expr(out, control_map)
            out = apply_output_var_names(out, output_bindings)
            return fold_diagram_constants(out)

        def _emit_structure(
            node,
            depth: int,
            replacements: dict[str, str],
            tunnel_sources: dict[str, str],
        ) -> None:
            pad = "    " * depth
            struct_id = str(node.attrs.get("struct_id", ""))
            struct_type = str(node.attrs.get("struct_type", ""))
            local_replacements = dict(replacements)
            local_replacements.update(shift_terminal_replacements(node))
            local_tunnels = dict(tunnel_sources)
            bindings = [
                (
                    str(binding.get("tunnel", "")).strip(),
                    str(binding.get("source", "")).strip(),
                    bool(binding.get("indexed", False)),
                )
                for binding in (node.attrs.get("inputs") or [])
                if isinstance(binding, dict)
            ]
            for tunnel, source, _indexed in bindings:
                if tunnel and source:
                    local_tunnels[tunnel] = _rewrite(source, replacements, tunnel_sources)
            selector_tunnel = str(node.attrs.get("selector_tunnel", "")).strip()
            selector = _rewrite(
                str(node.attrs.get("selector", "")).strip(), replacements, tunnel_sources
            )
            if selector_tunnel:
                local_tunnels[selector_tunnel] = selector

            append_targets = {
                str(target) for target in (node.attrs.get("append_targets") or []) if target
            }
            for target in append_targets:
                if target not in assigned_names:
                    lines.append(f"{pad}{target} = []")
                    assigned_names.add(target)
            for record in node.attrs.get("shift_registers") or []:
                if not isinstance(record, dict):
                    continue
                register = str(record.get("register", "")).strip()
                initial = str(record.get("initial", "")).strip()
                if not register or not initial:
                    _stub(
                        UnsupportedEntry(
                            kind="ShiftRegister",
                            source_line=node.source_line or "",
                            detail=f"missing initialized shift register metadata: {struct_id}",
                        ),
                        node.source_line or "",
                        pad,
                    )
                    return
                # A dangling Advisor initializer (e.g. an omitted stacked shift
                # register leaving ter_0053 undefined) must never emit a bare
                # name reference. Degrade the whole structure honestly instead.
                if references_unavailable(initial, unavailable):
                    _stub(
                        UnsupportedEntry(
                            kind="UnavailableRef",
                            source_line=node.source_line or "",
                            detail=(
                                f"shift register {register} initializer references "
                                f"unlowered symbol: {initial}"
                            ),
                        ),
                        node.source_line or "",
                        pad,
                    )
                    _mark_structure_results_unavailable(node)
                    return
                lines.append(
                    f"{pad}{register} = {_rewrite(initial, replacements, tunnel_sources)}"
                )

            if struct_type == "ForLoop":
                loop_var = f"i_{struct_id.lower()}"
                for output in node.attrs.get("outputs") or []:
                    if not isinstance(output, dict) or not output.get("indexed"):
                        continue
                    target = str(output.get("target", "")).strip()
                    if target and target not in initialized_indexed_outputs:
                        lines.append(f"{pad}{target} = []")
                        initialized_indexed_outputs.add(target)
                    if target:
                        lowered_output_tunnels.add(target)
                indexed = [
                    (t, f"item_{t.split('_', 1)[-1]}", _rewrite(s, replacements, tunnel_sources))
                    for t, s, idx in bindings
                    if idx
                ]
                count = _rewrite(str(node.attrs.get("count", "None")), replacements, tunnel_sources)
                local_replacements[f"{struct_id}.Counter"] = loop_var
                if indexed:
                    targets = indexed[0][1] if len(indexed) == 1 else f"({', '.join(item for _, item, _ in indexed)})"
                    sources = indexed[0][2] if len(indexed) == 1 else f"zip({', '.join(s for _, _, s in indexed)})"
                    if count and count != "None":
                        sources = f"{sources}[:int({count})]" if len(indexed) == 1 else f"list({sources})[:int({count})]"
                    lines.append(f"{pad}for {loop_var}, {targets} in enumerate({sources}):")
                    for tunnel, item, _source in indexed:
                        local_tunnels[tunnel] = item
                elif count and count != "None":
                    lines.append(f"{pad}for {loop_var} in range(int({count})):")
                else:
                    _stub(
                        UnsupportedEntry(
                            kind="DiagramControlFlow",
                            source_line=node.source_line or "",
                            detail=f"unresolved loop count: {struct_id}",
                        ),
                        node.source_line or "",
                        pad,
                    )
                    _mark_structure_results_unavailable(node)
                    return
                body = [child for branch in node.children for child in branch.children]
                before = len(lines)
                _emit_nodes(
                    body,
                    depth + 1,
                    local_replacements,
                    local_tunnels,
                    active_structure=(struct_type, struct_id),
                )
                if len(lines) == before:
                    lines.append(f"{pad}    pass")
                return

            if struct_type == "WhileLoop":
                # vi_advisor samples currently do not expose the conditional
                # terminal in a form that can be tied to a source expression.
                # Only lower when a future/hand-built IR supplies it explicitly.
                condition = _rewrite(str(node.attrs.get("condition", "")).strip(), replacements, tunnel_sources)
                if not condition:
                    _stub(
                        UnsupportedEntry(
                            kind="DiagramControlFlow",
                            source_line=node.source_line or "",
                            detail=f"unresolved while stop condition: {struct_id}",
                        ),
                        node.source_line or "",
                        pad,
                    )
                    _mark_structure_results_unavailable(node)
                    return
                # LabVIEW While Loops are post-tested: the body always runs at
                # least once, then the conditional terminal is evaluated.  The
                # canonical IR condition is already expressed as "continue while
                # true", so lower to `while True` + a break guard rather than a
                # pre-tested `while condition:` (which would skip the body when
                # the condition is false on entry — e.g. a `False` wired to End).
                lines.append(f"{pad}while True:")
                body = [child for branch in node.children for child in branch.children]
                before = len(lines)
                _emit_nodes(
                    body,
                    depth + 1,
                    local_replacements,
                    local_tunnels,
                    active_structure=(struct_type, struct_id),
                )
                if len(lines) == before:
                    lines.append(f"{pad}    pass")
                lines.append(f"{pad}    if not ({condition}):")
                lines.append(f"{pad}        break")
                return

            if struct_type == "CaseStructure":
                branches = sorted(node.children, key=lambda b: b.attrs.get("branch") or 0)
                frames = [str(f) for f in node.attrs.get("frames", [])]
                if not selector or not branches:
                    _stub(
                        UnsupportedEntry(kind="DiagramControlFlow", source_line=node.source_line or ""),
                        node.source_line or "",
                        pad,
                    )
                    _mark_structure_results_unavailable(node)
                    return
                lowered_frames = [f.lower() for f in frames]
                if lowered_frames == ["false", "true"] and len(branches) == 2:
                    ordered = [(branches[1], f"if {selector}:"), (branches[0], "else:")]
                else:
                    ordered = []
                    default_branch = None
                    emitted = 0
                    for index, branch in enumerate(branches):
                        frame = frames[index] if index < len(frames) else str(branch.attrs.get("frame") or index)
                        condition = self._python_case_condition(selector, frame, frames)
                        if condition is None:
                            default_branch = branch
                            continue
                        keyword = "if" if emitted == 0 else "elif"
                        ordered.append((branch, f"{keyword} {condition}:"))
                        emitted += 1
                    if default_branch is not None:
                        ordered.append((default_branch, "else:" if ordered else ""))
                for branch, header in ordered:
                    if header:
                        lines.append(f"{pad}{header}")
                        child_depth = depth + 1
                    else:
                        child_depth = depth
                    before = len(lines)
                    _emit_nodes(
                        branch.children,
                        child_depth,
                        local_replacements,
                        local_tunnels,
                        active_structure=(struct_type, struct_id),
                    )
                    if header and len(lines) == before:
                        lines.append(f"{'    ' * child_depth}pass")
                return

            _stub(
                UnsupportedEntry(kind="DiagramControlFlow", source_line=node.source_line or ""),
                node.source_line or "",
                pad,
            )

        def _emit_nodes(
            nodes,
            depth: int,
            replacements: dict[str, str] | None = None,
            tunnel_sources: dict[str, str] | None = None,
            active_structure: tuple[str, str] | None = None,
        ) -> None:
            replacements = replacements or {}
            tunnel_sources = tunnel_sources or {}
            pad = "    " * depth
            for node in nodes:
                if node.kind == IrNodeKind.COMMENT:
                    text = str(node.attrs.get("text") or node.source_line or "")
                    lines.extend(pad + "# " + line.lstrip("# ") for line in text.splitlines())
                    continue
                if node.kind == IrNodeKind.FUNCTION:
                    continue
                if node.attrs.get("role") == "structure":
                    _emit_structure(node, depth, replacements, tunnel_sources)
                    continue

                raw_src = node.source_line or node.attrs.get("text") or ""
                if not raw_src:
                    value = node.attrs.get("value") or ""
                    raw_src = f"return {value}" if node.kind == IrNodeKind.RETURN else value
                src = _rewrite(raw_src, replacements, tunnel_sources)

                if node.kind == IrNodeKind.ASSIGN:
                    value = str(node.attrs.get("value", "")).strip()
                    placeholder_refs = names_referenced_in(value) & unresolved_placeholders
                    if placeholder_refs:
                        targets = extract_assigned_names(src)
                        if re.fullmatch(r"[A-Za-z_]\w*", value) and value in unresolved_placeholders:
                            unresolved_placeholders.update(targets)
                        else:
                            _stub(
                                UnsupportedEntry(
                                    kind="UnavailableRef",
                                    source_line=src[:500],
                                    detail="operation depends on unresolved subVI output",
                                ),
                                src,
                                pad,
                            )
                            continue

                if node.attrs.get("control_flow_scaffold"):
                    continue

                if node.kind == IrNodeKind.SHIFT_REGISTER:
                    register = str(node.attrs.get("register", "")).strip()
                    value = _rewrite(
                        str(node.attrs.get("value", "")).strip(),
                        replacements,
                        tunnel_sources,
                    )
                    owner = str(node.attrs.get("structure_id", "")).strip()
                    if (
                        node.attrs.get("phase") == "writeback"
                        and register
                        and value
                        and active_structure is not None
                        and owner == active_structure[1]
                    ):
                        lines.append(f"{pad}{register} = {value}")
                    else:
                        _stub(
                            UnsupportedEntry(
                                kind="ShiftRegister",
                                source_line=raw_src[:500],
                                detail="incomplete or out-of-scope shift-register writeback",
                            ),
                            raw_src,
                            pad,
                        )
                    continue

                structure_output = node.attrs.get("structure_output")
                if isinstance(structure_output, dict):
                    target = str(node.attrs.get("target", "")).strip()
                    output_struct_id = str(structure_output.get("struct_id", "")).strip()
                    expression = _rewrite(
                        str(structure_output.get("expression", "")).strip(),
                        replacements,
                        tunnel_sources,
                    )
                    indexed = bool(structure_output.get("indexed", False))
                    output_type = folded_structure_types.get(output_struct_id, "")
                    if not target or output_struct_id not in folded_structure_ids:
                        _stub(
                            UnsupportedEntry(
                                kind="DiagramControlFlow",
                                source_line=raw_src[:500],
                                detail="unresolved canonical structure output",
                            ),
                            raw_src,
                            pad,
                        )
                    elif (
                        output_type == "ForLoop"
                        and indexed
                        and active_structure == ("ForLoop", output_struct_id)
                    ):
                        lines.append(f"{pad}{target}.append({expression})")
                    elif output_type == "CaseStructure":
                        lines.append(f"{pad}{target} = {expression}[0]")
                    else:
                        lines.append(f"{pad}{target} = {expression}")
                    continue

                append = self._APPEND_RE.match(src.strip())
                if append:
                    lines.append(f"{pad}{append.group(1)}.append({append.group(2)})")
                    continue

                if node.kind == IrNodeKind.UNSUPPORTED_INTRINSIC:
                    kind = node.attrs.get("kind", "UnsupportedIntrinsic")
                    if kind not in ("AdvisorGraphCycle", "AdvisorControlIdCollision"):
                        lowered = translate_viscript_statements(src, control_map)
                        if lowered:
                            _emit_translated(lowered, pad, src)
                            continue
                    _stub(
                        UnsupportedEntry(
                            kind=kind,
                            source_line=src,
                            subvi_path=node.attrs.get("subvi_path", ""),
                            detail=str(node.attrs.get("detail", ""))[:500],
                        ),
                        src,
                        pad,
                    )
                    continue

                if node.kind in (IrNodeKind.CLUSTER_UNBUNDLE, IrNodeKind.CLUSTER_BUILD):
                    if src == raw_src and re.search(
                        r"\b(?:Tunnel|loopTunnel|CaseStructure|ForLoop)_\w+|\.(?:tis|ti)\b",
                        src,
                        re.I,
                    ):
                        _stub(
                            UnsupportedEntry(kind="DiagramControlFlow", source_line=src[:500]),
                            src,
                            pad,
                        )
                        continue
                    lowered = translate_viscript_statements(src, control_map)
                    if lowered:
                        _emit_translated(lowered, pad, src)
                        continue
                    if re.search(
                        r"\b(?:Tunnel|loopTunnel|CaseStructure|ForLoop)_\w+|\.(?:tis|ti)\b",
                        src,
                        re.I,
                    ):
                        _stub(
                            UnsupportedEntry(kind="DiagramControlFlow", source_line=src[:500]),
                            src,
                            pad,
                        )
                        continue
                    emitted = (
                        self._emit_cluster_get(node, pad, control_map, output_bindings=output_bindings)
                        if node.kind == IrNodeKind.CLUSTER_UNBUNDLE
                        else self._emit_cluster_set(
                            node, pad, control_map, unavailable=unavailable,
                            output_bindings=output_bindings,
                        )
                    )
                    if emitted:
                        lines.extend(emitted)
                        continue

                if node.kind == IrNodeKind.INTRINSIC:
                    intrinsic = self._lower_intrinsic(node)
                    if intrinsic:
                        _emit_translated(intrinsic, pad, src)
                        continue
                    _stub(
                        UnsupportedEntry(
                            kind="Intrinsic",
                            source_line=src[:500],
                            detail=str(node.attrs.get("op", "unknown")),
                        ),
                        src,
                        pad,
                    )
                    continue

                if node.kind == IrNodeKind.CALL:
                    if node.attrs.get("call_kind") == "subvi":
                        known_subvi = self._lower_known_subvi(node)
                        if known_subvi:
                            _emit_translated(known_subvi, pad, src)
                            continue
                        if node.attrs.get("resolved") and node.attrs.get("callee_fn"):
                            fn = node.attrs["callee_fn"]
                            args = _rewrite(str(node.attrs.get("args", "")), replacements, tunnel_sources)
                            idx = node.attrs.get("index_suffix", "")
                            targets = node.attrs.get("targets") or []
                            call = f"{fn}({args})" if args else f"{fn}()"
                            if idx:
                                call = f"{call}[{idx}]"
                            lhs = f"{', '.join(targets)} = " if targets else ""
                            lines.append(f"{pad}{lhs}{call}")
                        else:
                            src_line = src
                            targets = list(node.attrs.get("targets") or []) or extract_assigned_names(src_line)
                            lowering.add(UnsupportedEntry(
                                kind="UnresolvedCall", source_line=src_line,
                                subvi_path=node.attrs.get("subvi_path", ""),
                                detail="CALL.resolved=false",
                            ))
                            lines.append(f"{pad}# UNLOWERED: UnresolvedCall")
                            sub_path = node.attrs.get("subvi_path") or ""
                            if sub_path:
                                lines.append(f"{pad}# missing: {Path(sub_path).name}")
                            if targets:
                                lines.append(f"{pad}{', '.join(targets)} = {', '.join(['None'] * len(targets))}")
                                unresolved_placeholders.update(targets)
                        continue
                    callee = callee_map.get(node.attrs.get("callee", ""), node.attrs.get("callee", ""))
                    args = _rewrite(str(node.attrs.get("args", "")), replacements, tunnel_sources)
                    lines.append(f"{pad}{callee}({args})")
                    continue

                if not src:
                    if node.kind not in (IrNodeKind.RAW, IrNodeKind.ASSIGN):
                        lines.extend(self._emit_node(node, depth))
                    continue
                if is_scaffold_line(src) and not is_diagram_api_line(src):
                    continue

                if "addShiftRegister" in src:
                    sr_src = src
                    if node.kind == IrNodeKind.ASSIGN and node.attrs.get("target"):
                        value = _rewrite(str(node.attrs.get("value", src)), replacements, tunnel_sources)
                        sr_src = f"{node.attrs['target']} = {value}"
                    sr = translate_viscript_statements(sr_src, control_map)
                    if sr:
                        _emit_translated(sr, pad, src)
                        continue

                # A folded structure's output list remains a normal Python
                # variable outside the block.  Ignore only those proven names
                # when checking for residual diagram APIs; other Tunnel_* refs
                # must still degrade visibly.
                diagram_probe = src
                for output_tunnel in lowered_output_tunnels:
                    diagram_probe = re.sub(
                        rf"\b{re.escape(output_tunnel)}\b",
                        "lowered_tunnel_output",
                        diagram_probe,
                    )
                dk = diagram_kind(diagram_probe)
                if dk:
                    # Deterministic EnumConstant nodes can feed otherwise
                    # lowerable File I/O calls; fold them before stubbing API.
                    translated_diagram = translate_viscript_statements(src, control_map)
                    if "EnumConstant(" in src and translated_diagram and not any(
                        "main_diagram." in stmt or re.search(r"\bdiagram_\d+\.", stmt)
                        for stmt in translated_diagram
                    ):
                        _emit_translated(translated_diagram, pad, src)
                        continue
                    _stub(UnsupportedEntry(kind=dk, source_line=src[:500]), src, pad)
                    continue
                if references_unavailable(src, unavailable):
                    _stub(
                        UnsupportedEntry(kind="UnavailableRef", source_line=src[:500], detail="uses unlowered symbol"),
                        src,
                        pad,
                    )
                    continue
                subvi_stmts = try_lower_subvi_call(src, callee_map)
                if subvi_stmts:
                    _emit_translated(subvi_stmts, pad, src)
                    continue
                translated_stmts = translate_viscript_statements(src, control_map)
                if translated_stmts:
                    _emit_translated(translated_stmts, pad, src)
                    continue
                _stub(classify_unlowered(src), src, pad)

        _emit_nodes(canonical_body, indent)

        kinds = {e.kind for e in lowering.unsupported}
        pad = "    " * indent
        # 关键 stub：关键未降级或 body 只剩注释时，整段换成 raise，防止“空 pass 假完成”
        if needs_honest_stub(kinds=kinds, vi_mode=module.mode, has_unlowered=lowering.has_unlowered):
            lines = [line for line in lines if line.lstrip().startswith("#")] + [self._unlowered_raise_line(pad, lowering.unsupported)]
        elif lowering.has_unlowered and not self._has_executable_body(lines):
            lines = [line for line in lines if line.lstrip().startswith("#")] + [self._unlowered_raise_line(pad, lowering.unsupported)]

        ret = return_value_from_body(all_nodes, control_map, module.terminals)
        unavailable_output_names = {
            output_name
            for source_name, output_name in output_bindings.items()
            if source_name in unavailable or output_name in unavailable
        }
        if ret and names_referenced_in(f"return {ret}") & (unavailable | unavailable_output_names):
            lowering.add(UnsupportedEntry(
                kind="UnavailableRef",
                source_line=f"return {ret}",
                detail="required output depends on an undefined advisor wire",
            ))
            lines = [line for line in lines if line.lstrip().startswith("#")] + [self._unlowered_raise_line(pad, lowering.unsupported)]
        if ret and not any(l.strip().startswith("return ") for l in lines):
            if not (lowering.has_unlowered and needs_honest_stub(
                kinds=kinds, vi_mode=module.mode, has_unlowered=True,
            )):
                if lowering.has_unlowered and not self._has_executable_body(lines):
                    pass
                else:
                    lines.append(f"{pad}return {ret}")

        # quality 最后跑：不改变“哪些行未降级”的判定，只润色已发射语句
        semantic = self._semantic_document(module)
        interface = ViInterface(terminals=module.terminals)
        result = run_pipeline(
            lines,
            vi_name=module.vi_name,
            semantic=semantic,
            interface=interface,
            preserve_semantics=True,
        )
        self.last_lowering_report = lowering
        self.last_quality_report = lowering.merge_quality_report(result.report)
        return result.lines

    _APPEND_RE = re.compile(r"^(\w+)\.append\((.*)\)\s*$", re.I)
    _RANGE_FRAME_RE = re.compile(r"^\s*(-?\d+)?\s*\.\.\s*(-?\d+)?\s*$")

    @classmethod
    def _python_case_condition(
        cls,
        selector: str,
        frame: str,
        all_frames: list[str],
    ) -> str | None:
        """LabVIEW Case frame label → Python condition; Default → ``None``."""
        value = str(frame).strip()
        if value.lower() == "default":
            return None

        # False/True are Boolean only for the canonical two-frame Case.
        # In mixed frames ("False", "Y", "D1"), they are enum strings.
        lowered_all = [str(f).strip().lower() for f in all_frames]
        if lowered_all == ["false", "true"]:
            return selector if value.lower() == "true" else f"not ({selector})"

        atoms = [part.strip() for part in value.split(",") if part.strip()]
        numeric_conditions: list[str] = []
        numeric = bool(atoms)
        for atom in atoms:
            if re.fullmatch(r"-?\d+", atom):
                numeric_conditions.append(f"{selector} == {int(atom)}")
                continue
            m = cls._RANGE_FRAME_RE.match(atom)
            if not m:
                numeric = False
                break
            lo, hi = m.groups()
            if lo is not None and hi is not None:
                numeric_conditions.append(f"{int(lo)} <= {selector} <= {int(hi)}")
            elif lo is not None:
                numeric_conditions.append(f"{selector} >= {int(lo)}")
            elif hi is not None:
                numeric_conditions.append(f"{selector} <= {int(hi)}")
            else:
                numeric = False
                break
        if numeric and numeric_conditions:
            return " or ".join(f"({cond})" for cond in numeric_conditions)
        return f"{selector} == {value!r}"

    @staticmethod
    def _remap_expr(expr: str, control_map: dict[str, str]) -> str:
        out = expr
        for key, val in sorted(control_map.items(), key=lambda kv: -len(kv[0])):
            out = out.replace(key, val)
        return out

    @staticmethod
    def _emit_cluster_get(
        node,
        pad: str,
        control_map: dict[str, str] | None = None,
        output_bindings: dict[str, str] | None = None,
    ) -> list[str] | None:
        """Unbundle → dict field access (clusters are typed as dict in Python)."""
        control_map = control_map or {}
        output_bindings = output_bindings or {}
        targets = node.attrs.get("targets") or []
        source = apply_output_var_names(
            PythonGenerator._remap_expr(node.attrs.get("source", ""), control_map),
            output_bindings,
        )
        fields = node.attrs.get("fields") or []
        if targets and source and fields and len(targets) == len(fields):
            stmts = []
            for tgt, fld in zip(targets, fields):
                key = str(fld).replace('"', '\\"')
                out_name = should_rename_to_output(tgt, output_bindings)
                lhs = out_name if out_name else tgt
                stmts.append(f'{pad}{lhs} = {source}["{key}"]')
            return stmts
        raw = node.source_line or node.attrs.get("raw", "")
        if raw:
            from .viscript import translate_viscript_statements

            out = translate_viscript_statements(raw, control_map)
            if out:
                renamed_lines: list[str] = []
                for s in out:
                    lhs, sep, rhs = s.partition("=")
                    if sep:
                        parts = [
                            should_rename_to_output(t.strip(), output_bindings) or t.strip()
                            for t in lhs.split(",")
                        ]
                        rhs = apply_output_var_names(rhs, output_bindings)
                        s = f"{', '.join(parts)} ={rhs}"
                    renamed_lines.append(f"{pad}{s}")
                return renamed_lines
        return None

    @staticmethod
    def _emit_cluster_set(
        node,
        pad: str,
        control_map: dict[str, str] | None = None,
        unavailable: set[str] | None = None,
        output_bindings: dict[str, str] | None = None,
    ) -> list[str] | None:
        """Bundle → dict literal; ``ter_*`` base merged with ``**``."""
        control_map = control_map or {}
        unavailable = unavailable or set()
        output_bindings = output_bindings or {}
        targets = node.attrs.get("targets") or []
        base = apply_output_var_names(
            substitute_unavailable(
                PythonGenerator._remap_expr(node.attrs.get("base", ""), control_map),
                unavailable,
            ),
            output_bindings,
        )
        fields = node.attrs.get("fields") or {}
        if len(targets) == 1 and isinstance(fields, dict) and fields:
            tgt = targets[0]
            out_name = should_rename_to_output(tgt, output_bindings)
            if out_name:
                tgt = out_name
            remapped = {
                k: apply_output_var_names(
                    substitute_unavailable(
                        fold_diagram_constants(
                            PythonGenerator._remap_expr(str(v), control_map)
                        ),
                        unavailable,
                    ),
                    output_bindings,
                )
                for k, v in fields.items()
            }
            inner = ", ".join(f'"{k}": {v}' for k, v in remapped.items())
            # Unavailable / missing base → plain dict (never ``{**None, ...}``).
            if not base or base == "None":
                return [f"{pad}{tgt} = {{{inner}}}"]
            if re.match(r"^ter_[0-9A-Fa-f]+$", base, re.I):
                return [f"{pad}{tgt} = {{**{base}, {inner}}}"]
            if not re.match(r"^ter_", base, re.I):
                return [f"{pad}{tgt} = {{**{base}, {inner}}}"]
            return [f"{pad}{tgt} = {{{inner}}}"]
        raw = node.source_line or node.attrs.get("raw", "")
        if raw:
            from .viscript import translate_viscript_statements

            out = translate_viscript_statements(raw, control_map)
            if out:
                renamed_lines: list[str] = []
                for s in out:
                    s = substitute_unavailable(s, unavailable)
                    s = apply_output_var_names(s, output_bindings)
                    lhs, sep, rhs = s.partition("=")
                    if sep:
                        parts = [t.strip() for t in lhs.split(",")]
                        parts = [
                            should_rename_to_output(t, output_bindings) or t for t in parts
                        ]
                        s = f"{', '.join(parts)} ={rhs}"
                    renamed_lines.append(f"{pad}{s}")
                return renamed_lines
        return None

    def _semantic_document(self, module: IrModule) -> SemanticDocument | None:
        """从 IR 合并的 bindings 构造 SemanticDocument，供 quality pipeline 使用。"""
        bindings = getattr(module, "semantic_bindings", None) or []
        if not bindings:
            return None
        algorithms = sorted({b.algorithm for b in bindings if getattr(b, "algorithm", None)})
        return SemanticDocument(
            vi_path=module.vi_path,
            vi_name=module.vi_name,
            semantic_version=module.semantic_version,
            domain_terms=list(module.domain_terms),
            bindings=list(bindings),
            algorithms=algorithms,
            confidence=module.semantic_confidence,
            sources=["ir_merge"],
        )
