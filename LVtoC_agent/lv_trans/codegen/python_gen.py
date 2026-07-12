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
from ..lowering.rules.subvi import try_lower_subvi_call
from ..lowering.symbols import (
    diagram_kind,
    extract_assigned_names,
    is_diagram_api_line,
    needs_honest_stub,
    references_unavailable,
    substitute_unavailable,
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

    def generate(self, module: IrModule, subvis: list[ConvertedVI]) -> tuple[str, None]:
        """生成完整 ``.py`` 源码（无独立头文件，故第二元组恒为 ``None``）。

        Emit full ``.py`` source (no header file → second tuple element is always
        ``None``). Object-like VI modes become a class; otherwise a free function.
        Fixture extracts get a WARNING so callers do not treat mock pseudo as COM.
        """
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
            # 反斜杠在普通docstring里是非法转义序列(Py3.12+ SyntaxWarning)，统一正斜杠
            f"Source: {Path(module.vi_path).as_posix()}",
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
        typing_needs: list[str] = []
        if "List[" in blob:
            typing_needs.append("List")
        if "Any" in blob:
            typing_needs.append("Any")
        if typing_needs:
            imports.append(f"from typing import {', '.join(sorted(set(typing_needs)))}")
        if re.search(r"\bEnum\b", blob):
            imports.append("from enum import Enum")
        if body_lines and needs_math_import(body_lines):
            imports.append("import math")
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
        control_map = build_control_map(
            module.body,
            module.terminals,
            pseudo=module.pseudo_source,
        )
        output_bindings = {src: name for src, name in find_output_bindings(module.body, control_map, module.terminals)}
        pad = "    " * indent
        lines: list[str] = []
        lowering = LoweringReport(vi_name=module.vi_name, vi_path=module.vi_path)
        # 已 stub 赋值的符号：后续引用必须同样 stub，避免“半转换”可运行假象
        unavailable: set[str] = set()

        def _stub(entry: UnsupportedEntry, source_line: str) -> None:
            # 记录 + 注释占位；抽出 LHS 名记入 unavailable
            lowering.add(entry)
            lines.append(f"{pad}# UNLOWERED: {entry.kind}")
            for name in extract_assigned_names(source_line):
                unavailable.add(name)

        for node in module.body:
            if node.kind == IrNodeKind.FUNCTION:
                continue
            if node.kind == IrNodeKind.UNSUPPORTED_INTRINSIC:
                src = node.source_line or node.attrs.get("source_line", "")
                # RingConstant/NumericConstant with value= can still lower.
                lowered = translate_viscript_statements(src, control_map)
                if lowered:
                    for translated in lowered:
                        lhs, _, rhs = translated.partition("=")
                        targets = [t.strip() for t in lhs.split(",")]
                        renamed = [
                            should_rename_to_output(t, output_bindings) or t for t in targets
                        ]
                        rhs = apply_output_var_names(rhs, output_bindings)
                        lines.append(f"{pad}{', '.join(renamed)} ={rhs}")
                    continue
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
                src_line = node.source_line or node.attrs.get("raw") or ""
                # Tunnel/case accessors cannot lower; RingConstant inside bundles can fold.
                if re.search(
                    r"\b(?:Tunnel|loopTunnel|CaseStructure|ForLoop)_\w+|\.(?:tis|ti)\b",
                    src_line,
                    re.I,
                ):
                    _stub(
                        UnsupportedEntry(
                            kind="DiagramControlFlow",
                            source_line=src_line[:500],
                        ),
                        src_line,
                    )
                    continue
                emitted = self._emit_cluster_get(
                    node, pad, control_map, output_bindings=output_bindings
                )
                if emitted:
                    lines.extend(emitted)
                    continue
            if node.kind == IrNodeKind.CLUSTER_BUILD:
                src_line = node.source_line or node.attrs.get("raw") or ""
                if re.search(
                    r"\b(?:Tunnel|loopTunnel|CaseStructure|ForLoop)_\w+|\.(?:tis|ti)\b",
                    src_line,
                    re.I,
                ):
                    _stub(
                        UnsupportedEntry(
                            kind="DiagramControlFlow",
                            source_line=src_line[:500],
                        ),
                        src_line,
                    )
                    continue
                emitted = self._emit_cluster_set(
                    node,
                    pad,
                    control_map,
                    unavailable=unavailable,
                    output_bindings=output_bindings,
                )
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
                        # 未解析子 VI：保留 LHS 占位赋值，避免下游整链 UnavailableRef。
                        src_line = node.source_line or ""
                        targets = list(node.attrs.get("targets") or [])
                        if not targets:
                            targets = extract_assigned_names(src_line)
                        lowering.add(
                            UnsupportedEntry(
                                kind="UnresolvedCall",
                                source_line=src_line,
                                subvi_path=node.attrs.get("subvi_path", ""),
                                detail="CALL.resolved=false",
                            )
                        )
                        lines.append(f"{pad}# UNLOWERED: UnresolvedCall")
                        sub_path = node.attrs.get("subvi_path") or ""
                        if sub_path:
                            lines.append(f"{pad}# missing: {Path(sub_path).name}")
                        if targets:
                            none_rhs = ", ".join(["None"] * len(targets))
                            lines.append(f"{pad}{', '.join(targets)} = {none_rhs}")
                        else:
                            for name in extract_assigned_names(src_line):
                                unavailable.add(name)
                    continue
                callee = callee_map.get(node.attrs.get("callee", ""), node.attrs.get("callee", ""))
                lines.append(f"{pad}{callee}({node.attrs.get('args', '')})")
                continue

            src = node.source_line or node.attrs.get("text") or node.attrs.get("value") or ""
            if not src:
                if node.kind not in (IrNodeKind.RAW, IrNodeKind.ASSIGN):
                    lines.extend(self._emit_node(node, indent))
                continue

            # UI 脚手架非算法；diagram API 例外需走后续 diagram_kind stub
            if is_scaffold_line(src) and not is_diagram_api_line(src):
                continue

            # 移位寄存器 init（reg_N = <Loop>.addShiftRegister(init=X)）须在 diagram stub
            # 之前处理：否则 WhileLoop 被判 DiagramAPI 而 stub，reg_N 进 unavailable、
            # 后续 .tli/.tro 全被 stub（NI Shift Registers 语料 → 见移位寄存器状态建模设计.md）。
            if "addShiftRegister" in src:
                # src 可能只是 value（缺 target=）；ASSIGN 节点重建完整行
                sr_src = src
                if node.kind == IrNodeKind.ASSIGN and node.attrs.get("target"):
                    sr_src = f"{node.attrs['target']} = {node.attrs.get('value', src)}"
                sr = translate_viscript_statements(sr_src, control_map)
                if sr:
                    for stmt in sr:
                        lines.append(f"{pad}{stmt}")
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
                    # 裸容器赋值（tmp_XXXX = tab_control）是中途合成的死代码，
                    # tab_control 未定义、tmp 未使用 → 丢弃（NI Tab 控件 VI 普遍出现）。
                    if re.match(r"^\s*\w+\s*=\s*tab_control\s*$", translated):
                        continue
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

            # 无法分类的残余：仍 stub，便于覆盖率统计具体 kind
            entry = classify_unlowered(src)
            _stub(entry, src)

        kinds = {e.kind for e in lowering.unsupported}
        # 关键 stub：关键未降级或 body 只剩注释时，整段换成 raise，防止“空 pass 假完成”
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

        # quality 最后跑：不改变“哪些行未降级”的判定，只润色已发射语句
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
