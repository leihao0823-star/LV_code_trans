"""IR → Python generator."""

from __future__ import annotations

import re

from pathlib import Path

from ..bridge.agent import TargetLanguage
from ..graph.interface_parser import ViInterface, format_connector_doc
from ..graph.terminal_merge import output_terminal_names_from_pseudo
from ..lowering.report import LoweringReport, UnsupportedEntry, classify_unlowered
from ..lowering.rules.subvi import try_lower_subvi_call
from ..lowering.symbols import (
    diagram_kind,
    extract_assigned_names,
    is_diagram_api_line,
    needs_honest_stub,
    references_unavailable,
)
from ..quality.pipeline import needs_math_import, run_pipeline
from ..semantic.document import SemanticDocument
from ..ir.nodes import IrModule, IrNodeKind
from ..ir.types import TerminalDirection
from ..registry import ConvertedVI
from ..types.naming import vi_to_function_name
from ..types.type_system import python_type_annotation, terminal_py_name, terminal_to_python
from .base import BaseGenerator
from .viscript import (
    apply_output_var_names,
    build_control_map,
    find_output_bindings,
    is_scaffold_line,
    return_value_from_body,
    should_rename_to_output,
    translate_viscript_statements,
)


class PythonGenerator(BaseGenerator):
    last_quality_report: dict | None = None
    last_lowering_report: LoweringReport | None = None

    def generate(self, module: IrModule, subvis: list[ConvertedVI]) -> tuple[str, None]:
        self.last_quality_report = None
        self.last_lowering_report = None
        vi_path = Path(module.vi_path)
        fn_name = vi_to_function_name(vi_path, TargetLanguage.PYTHON)

        lines = [
            '"""',
            f"Converted from LabVIEW VI: {module.vi_name}",
            f"Mode: {module.mode} | Strategy: {module.capability_strategy}",
            f"Extraction: {module.extraction_source}",
            f"Domain: {', '.join(module.domain_terms) or 'n/a'}",
            f"Source: {module.vi_path}",
            '"""',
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
            lines.extend(self._emit_class(module, fn_name, subvis))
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

        return "\n".join(lines) + "\n", None

    @staticmethod
    def _has_executable_body(lines: list[str]) -> bool:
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
        kinds = ", ".join(dict.fromkeys(e.kind for e in entries))
        return f'{indent}raise NotImplementedError("UNLOWERED: {kinds}")'

    def _typing_imports(self, params: list[str], ret_ann: str, body_lines: list[str] | None = None) -> list[str]:
        imports: list[str] = []
        blob = " ".join(params) + ret_ann
        typing_needs: list[str] = []
        if "List[" in blob:
            typing_needs.append("List")
        if "Any" in blob:
            typing_needs.append("Any")
        if typing_needs:
            imports.append(f"from typing import {', '.join(sorted(set(typing_needs)))}")
        if body_lines and needs_math_import(body_lines):
            imports.append("import math")
        return imports

    def _return_annotation(self, module: IrModule, body_lines: list[str] | None = None) -> str:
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
        for t in terminals:
            if terminal_py_name(t) == name:
                return python_type_annotation(t.lv_type)
        return "Any"

    def _param_strings(self, module: IrModule) -> list[str]:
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

    def _body_lines(self, module: IrModule, indent: int, subvis: list[ConvertedVI] | None = None) -> list[str]:
        subvis = subvis or []
        callee_map = {Path(r.vi_path).stem: r.function_name for r in subvis}
        control_map = build_control_map(
            module.body,
            module.terminals,
            pseudo=module.pseudo_source,
        )
        output_bindings = {src: name for src, name in find_output_bindings(module.body, control_map, module.terminals)}
        pad = "    " * indent
        lines: list[str] = []
        lowering = LoweringReport(vi_name=module.vi_name, vi_path=module.vi_path)
        unavailable: set[str] = set()

        def _stub(entry: UnsupportedEntry, source_line: str) -> None:
            lowering.add(entry)
            lines.append(f"{pad}# UNLOWERED: {entry.kind}")
            for name in extract_assigned_names(source_line):
                unavailable.add(name)

        for node in module.body:
            if node.kind == IrNodeKind.FUNCTION:
                continue
            if node.kind == IrNodeKind.UNSUPPORTED_INTRINSIC:
                src = node.source_line or node.attrs.get("source_line", "")
                _stub(
                    UnsupportedEntry(
                        kind=node.attrs.get("kind", "UnsupportedIntrinsic"),
                        source_line=src,
                        subvi_path=node.attrs.get("subvi_path", ""),
                    ),
                    src,
                )
                continue
            if node.kind == IrNodeKind.CLUSTER_UNBUNDLE:
                emitted = self._emit_cluster_get(node, pad)
                if emitted:
                    lines.extend(emitted)
                    continue
            if node.kind == IrNodeKind.CLUSTER_BUILD:
                emitted = self._emit_cluster_set(node, pad)
                if emitted:
                    lines.extend(emitted)
                    continue

            if node.kind == IrNodeKind.CALL:
                if node.attrs.get("call_kind") == "subvi":
                    if node.attrs.get("resolved") and node.attrs.get("callee_fn"):
                        fn = node.attrs["callee_fn"]
                        args = node.attrs.get("args", "")
                        idx = node.attrs.get("index_suffix", "")
                        targets = node.attrs.get("targets") or []
                        call = f"{fn}({args})" if args else f"{fn}()"
                        if idx:
                            call = f"{call}[{idx}]"
                        if len(targets) == 1:
                            lines.append(f"{pad}{targets[0]} = {call}")
                        elif targets:
                            lines.append(f"{pad}{', '.join(targets)} = {call}")
                        else:
                            lines.append(f"{pad}{call}")
                    else:
                        _stub(
                            UnsupportedEntry(
                                kind="UnresolvedCall",
                                source_line=node.source_line or "",
                                subvi_path=node.attrs.get("subvi_path", ""),
                                detail="CALL.resolved=false",
                            ),
                            node.source_line or "",
                        )
                    continue
                callee = callee_map.get(node.attrs.get("callee", ""), node.attrs.get("callee", ""))
                lines.append(f"{pad}{callee}({node.attrs.get('args', '')})")
                continue

            src = node.source_line or node.attrs.get("text") or node.attrs.get("value") or ""
            if not src:
                if node.kind not in (IrNodeKind.RAW, IrNodeKind.ASSIGN):
                    lines.extend(self._emit_node(node, indent))
                continue

            if is_scaffold_line(src) and not is_diagram_api_line(src):
                continue

            dk = diagram_kind(src)
            if dk:
                _stub(UnsupportedEntry(kind=dk, source_line=src[:500]), src)
                continue

            if references_unavailable(src, unavailable):
                _stub(
                    UnsupportedEntry(kind="UnavailableRef", source_line=src[:500], detail="uses unlowered symbol"),
                    src,
                )
                continue

            subvi_stmts = try_lower_subvi_call(src, callee_map)
            if subvi_stmts:
                for translated in subvi_stmts:
                    lines.append(f"{pad}{translated}")
                continue

            translated_stmts = translate_viscript_statements(src, control_map)
            if translated_stmts:
                for translated in translated_stmts:
                    if references_unavailable(translated, unavailable):
                        _stub(
                            UnsupportedEntry(kind="UnavailableRef", source_line=src[:500]),
                            src,
                        )
                        break
                    lhs, _, rhs = translated.partition("=")
                    targets = [t.strip() for t in lhs.split(",")]
                    renamed: list[str] = []
                    for tgt in targets:
                        out_name = should_rename_to_output(tgt, output_bindings)
                        renamed.append(out_name if out_name else tgt)
                    rhs = apply_output_var_names(rhs, output_bindings)
                    lines.append(f"{pad}{', '.join(renamed)} ={rhs}")
                else:
                    continue
                continue

            entry = classify_unlowered(src)
            _stub(entry, src)

        kinds = {e.kind for e in lowering.unsupported}
        if needs_honest_stub(kinds=kinds, vi_mode=module.mode, has_unlowered=lowering.has_unlowered):
            lines = [self._unlowered_raise_line(pad, lowering.unsupported)]
        elif lowering.has_unlowered and not self._has_executable_body(lines):
            lines = [self._unlowered_raise_line(pad, lowering.unsupported)]

        ret = return_value_from_body(module.body, control_map, module.terminals)
        if ret and not any(l.strip().startswith("return ") for l in lines):
            if not (lowering.has_unlowered and needs_honest_stub(
                kinds=kinds, vi_mode=module.mode, has_unlowered=True,
            )):
                if lowering.has_unlowered and not self._has_executable_body(lines):
                    pass
                else:
                    lines.append(f"{pad}return {ret}")

        semantic = self._semantic_document(module)
        interface = ViInterface(terminals=module.terminals)
        result = run_pipeline(
            lines,
            vi_name=module.vi_name,
            semantic=semantic,
            interface=interface,
        )
        self.last_lowering_report = lowering
        self.last_quality_report = lowering.merge_quality_report(result.report)
        return result.lines

    @staticmethod
    def _emit_cluster_get(node, pad: str) -> list[str] | None:
        targets = node.attrs.get("targets") or []
        source = node.attrs.get("source", "")
        fields = node.attrs.get("fields") or []
        if targets and source and fields:
            if len(targets) == len(fields):
                stmts = [f"{tgt} = {source}.{fld}" for tgt, fld in zip(targets, fields)]
                return [f"{pad}{s}" for s in stmts]
            indices = ", ".join(f"{source}[{i}]" for i in range(len(targets)))
            return [f"{pad}{', '.join(targets)} = {indices}"]
        raw = node.source_line or node.attrs.get("raw", "")
        if raw:
            from .viscript import translate_viscript_statements

            out = translate_viscript_statements(raw, {})
            if out:
                return [f"{pad}{s}" for s in out]
        return None

    @staticmethod
    def _emit_cluster_set(node, pad: str) -> list[str] | None:
        targets = node.attrs.get("targets") or []
        base = node.attrs.get("base", "")
        fields = node.attrs.get("fields") or {}
        if len(targets) == 1 and isinstance(fields, dict) and fields:
            tgt = targets[0]
            inner = ", ".join(f'"{k}": {v}' for k, v in fields.items())
            if base and re.match(r"^ter_[0-9A-Fa-f]+$", base, re.I):
                return [f"{pad}{tgt} = {{**{base}, {inner}}}"]
            return [f"{pad}{tgt} = {{{inner}}}"]
        raw = node.source_line or node.attrs.get("raw", "")
        if raw:
            from .viscript import translate_viscript_statements

            out = translate_viscript_statements(raw, {})
            if out:
                return [f"{pad}{s}" for s in out]
        return None

    def _semantic_document(self, module: IrModule) -> SemanticDocument | None:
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
