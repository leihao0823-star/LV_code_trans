"""IR → C generator / IR 到 C 代码生成器。

流水线：``fold_structures`` 把扁平 IR 收成 For/While/Case 树 → 按节点发射
``.h``/``.c`` → 表达式经 ``py_expr_to_c`` 做尽力映射。映射不到的片段保持原文
可见（注释或原样残留），避免静默产出错误运算符/假编译通过。

Pipeline: structure fold → emit header/source → best-effort ``py_expr_to_c``.
Unmapped expressions stay visible for coverage and review.
"""

from __future__ import annotations

import re
from dataclasses import replace as dc_replace
from pathlib import Path

from ..bridge.agent import TargetLanguage
from ..ir.control_flow_pass import shift_terminal_replacements
from ..ir.nodes import IrModule, IrNodeKind, walk_ir_nodes
from ..registry import ConvertedVI
from ..types.naming import vi_to_function_name
from ..types.type_system import _sanitize_name, resolve_type, terminal_to_c
from .base import BaseGenerator

# Python → C 表达式的整词替换（顺序无关）
_WORD_MAP = [
    (re.compile(r"\bTrue\b"), "true"),
    (re.compile(r"\bFalse\b"), "false"),
    (re.compile(r"\bNone\b"), "NULL"),
    (re.compile(r"\band\b"), "&&"),
    (re.compile(r"\bor\b"), "||"),
    (re.compile(r"\bnot\s+"), "!"),
]
# a ** b → pow(a, b)；操作数为标识符/数字/无嵌套括号组
_POW_RE = re.compile(
    r"([A-Za-z_]\w*(?:\.\w+)*|\d+(?:\.\d+)?|\([^()]*\))\s*\*\*\s*"
    r"([A-Za-z_]\w*(?:\.\w+)*|\d+(?:\.\d+)?|\([^()]*\))"
)
_RANGE_RE = re.compile(r"for\s+(\w+)\s+in\s+range\s*\(([^)]*)\)\s*:?\s*$")

# vimath/math 前缀函数 → C math.h 名称（真实转换产物大量出现 vimath.abs/sin 等）
_MATH_FN_MAP = {
    "abs": "fabs",
    "sin": "sin",
    "cos": "cos",
    "tan": "tan",
    "asin": "asin",
    "acos": "acos",
    "atan": "atan",
    "atan2": "atan2",
    "sqrt": "sqrt",
    "exp": "exp",
    "log": "log",
    "log10": "log10",
    "log2": "log2",
    "floor": "floor",
    "ceil": "ceil",
    "fmod": "fmod",
    "pow": "pow",
    "min": "fmin",
    "max": "fmax",
    "pi": "M_PI",
    "e": "M_E",
    "hypot": "hypot",
    "sinh": "sinh",
    "cosh": "cosh",
    "tanh": "tanh",
}
_MATH_ATTR_RE = re.compile(r"\b(?:vimath|math|np|numpy)\.(\w+)")
# vilogic.Select(cond, t, f) → C 三目；仅平凡参数（无嵌套括号/逗号），嵌套形式保留可见
_SELECT_RE = re.compile(r"vilogic\.Select\(([^,()]+),\s*([^,()]+),\s*([^,()]+)\)")
_BOOL01_RE = re.compile(r"vilogic\.BoolTo_0_1\(([^()]+)\)")
_COMPOUND_RE = re.compile(
    r"vilogic\.CompoundArithmetic\(\s*inputs\s*=\s*\((.*?)\)\s*,\s*"
    r"mode\s*=\s*['\"]([^'\"]+)['\"]\s*,\s*"
    r"invert_output\s*=\s*(True|False)\s*,?\s*\)",
    re.I | re.DOTALL,
)
# index_array(arr, i [, None...]) → arr[i]；索引为 None（未接线）或多维形式保留可见
_INDEX_RE = re.compile(
    r"viarray\.index_array\(([A-Za-z_]\w*(?:\.\w+)*)\s*,\s*([^,()]+?)\s*((?:,\s*None)*)\)"
)
_BUILD_ARRAY_RE = re.compile(r"^viarray\.build_array\((.*)\)$")
# t1,t2 = vicluster.NamedUnbundle(src, ["Field A","Field B"]) — 语料实测形态；常带 [0]
_NAMED_UNBUNDLE_RE = re.compile(
    r"^([\w.\s,]+?)\s*=\s*vicluster\.NamedUnbundle\(\s*([^,()\[\]]+?)\s*,\s*\[([^\]]*)\]\s*\)(?:\[[^\]]*\])?\s*$"
)
# tgt = vicluster.NamedBundle(base, {"A": v1, "B": v2})
_NAMED_BUNDLE_RE = re.compile(
    r"^([A-Za-z_]\w*)\s*=\s*vicluster\.NamedBundle\(\s*([^,(){}]+?)\s*,\s*\{([^{}]*)\}\s*\)\s*$"
)
_FIELD_PAIR_RE = re.compile(r'"([^"]+)"\s*:\s*([^,{}]+)')
# ter_X.connectTo(ctl_Y.t)：计算结果接到输出控件 → C 输出参数写
_CONNECT_RE = re.compile(r"^(\w+(?:\.\w+|\[\w+\])*)\.connectTo\((ctl_\w+)\.t\)\s*$")
# x.astype("double") → ((double)(x))；未知类型名保留可见（真实VI冒烟发现泄漏）
_ASTYPE_RE = re.compile(
    r"([A-Za-z_]\w*(?:\.\w+|\[[^\]]+\])*)\.astype\(['\"](\w+)['\"]\)"
)
_ASTYPE_MAP = {
    "double": "double", "float64": "double", "dbl": "double",
    "float": "double", "sgl": "float", "float32": "float",
    "int": "int32_t", "int32": "int32_t", "i32": "int32_t",
    "int64": "int64_t", "i64": "int64_t", "bool": "bool",
}


def _map_astype(m: re.Match) -> str:
    ctype = _ASTYPE_MAP.get(m.group(2).lower())
    if ctype is None:
        return m.group(0)
    return f"(({ctype})({m.group(1)}))"


# vistring.string_length(x) → strlen(x)（<string.h>；语料里唯一有干净C等价的vistring函数）。
# 其余 vistring（match_pattern/string_subset/byte_array 转换）裸C无安全一行等价，保持可见。
_STRLEN_RE = re.compile(r"vistring\.string_length\(([^()]*)\)")


def _norm_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _c_field(name: str) -> str:
    """cluster 字段名 → C 结构体成员标识符（与 SDK 导出的 struct 定义同规则）。"""
    return re.sub(r"\W", "_", name.strip())


def _map_index_array(m: re.Match) -> str:
    idx = m.group(2).strip()
    if idx == "None":
        return m.group(0)
    return f"{m.group(1)}[{idx}]"


def _map_math_attr(m: re.Match) -> str:
    name = m.group(1)
    # 已知函数映射到 math.h；未知的原样保留（可见、可grep，避免静默生成错误C）
    return _MATH_FN_MAP.get(name, m.group(0))


def _split_top_level_c_args(blob: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    for i, ch in enumerate(blob):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(blob[start:i].strip())
            start = i + 1
    tail = blob[start:].strip()
    if tail:
        parts.append(tail)
    return [part for part in parts if part]


def _map_compound_arithmetic(m: re.Match) -> str:
    inputs = _split_top_level_c_args(m.group(1))
    mode = m.group(2).strip().lower().replace(" ", "")
    invert = m.group(3).lower() == "true"
    operators = {"add": "+", "multiply": "*", "and": "&&", "or": "||", "xor": "^"}
    operator = operators.get(mode)
    if not inputs or operator is None or (invert and mode in {"add", "multiply"}):
        return m.group(0)
    expression = f" {operator} ".join(f"({item})" for item in inputs)
    return f"(!({expression}))" if invert else f"({expression})"


def py_expr_to_c(expr: str) -> str:
    """尽力把 Python 风格表达式翻成 C（True/and/**/vimath.*等）；翻不动的原样保留。

    Best-effort Python→C expr rewrite. Unmapped fragments stay visible so
    coverage/grep can find gaps — never invent a wrong C operator silently.
    """
    out = expr
    out = re.sub(
        r"\bvimath\.random\(\s*\)",
        "((double)rand() / (double)RAND_MAX)",
        out,
        flags=re.I,
    )
    out = _COMPOUND_RE.sub(_map_compound_arithmetic, out)
    prev = None
    while prev != out:
        prev = out
        out = _POW_RE.sub(r"pow(\1, \2)", out)
        out = _SELECT_RE.sub(r"((\1) ? (\2) : (\3))", out)
        out = _BOOL01_RE.sub(r"((\1) ? 1 : 0)", out)
        out = _INDEX_RE.sub(_map_index_array, out)
    out = _MATH_ATTR_RE.sub(_map_math_attr, out)
    out = re.sub(r"(?<!\w)abs\s*\(", "fabs(", out)
    out = _ASTYPE_RE.sub(_map_astype, out)
    out = _STRLEN_RE.sub(r"strlen(\1)", out)
    # ctl_X.t 是LabVIEW端子取值语法；C里参数即是值
    out = re.sub(r"\b(ctl_\w+)\.t\b", r"\1", out)
    for pattern, repl in _WORD_MAP:
        out = pattern.sub(repl, out)
    return out


class CGenerator(BaseGenerator):
    """C 后端：``.h`` + ``.c`` 成对输出；body 先结构折叠再按节点发射。

    C backend emitting paired header/source. Structure fold restores LV loops/
    cases; remaining flat IF/WHILE/FOR still rebuild braces from indent levels.
    """

    def generate(self, module: IrModule, subvis: list[ConvertedVI], *, facts_access=None) -> tuple[str, str]:
        """生成 ``(header, source)``；对象型 mode 带 ``*_t`` 与 ``self`` 参数。

        Returns ``(header, source)``. Object-like modes get a state struct so
        shift-register / feedback have a compile-time place to live.
        """
        from .readability_plan import prepare_codegen, measure_readability, format_source
        from ..lowering.report import LoweringReport, UnsupportedEntry

        prepared = getattr(self, "prepared_context", None) or prepare_codegen(module, subvis)
        module = prepared.module
        from ..ir.structured_program import PROFILE

        if module.capability_strategy == PROFILE:
            from .structured_c import ABI_VERSION, StructuredCEmitter
            emitter = StructuredCEmitter(prepared)
            header, source, self.last_lowering_report = emitter.generate()
            self.last_quality_report = self.last_lowering_report.merge_quality_report({
                "typed_dataflow": module.dataflow_status,
                "abi": ABI_VERSION,
                "runtime_delivery": "self-contained-header",
                "behavior": "not_verified",
                "external_calls": module.body[0].attrs.get("saved_graph", {}).get("external_calls", []),
            })
            return header, source
        from .c_runtime import ABI_VERSION, parameter_declarations, uses_typed_c
        from ..ir.source_ledger import validate_module, verify_generated
        ledger = validate_module(module)
        if ledger is not None or uses_typed_c(module):
            from .typed_c import TypedCEmitter
            emitter = TypedCEmitter(prepared)
            if facts_access is None:
                header, source, self.last_lowering_report = emitter.generate()
                receipt = getattr(emitter, "source_ledger_receipt", None)
            else:
                (header, source, self.last_lowering_report), receipt = facts_access.emit_typed(
                    prepared, "c", TypedCEmitter, with_receipt=True)
            source, formatting = format_source(source, "c")
            verify_generated(receipt, source, header)
            try:
                c_parameters = parameter_declarations(module.terminals)
            except ValueError:
                c_parameters = []  # No callable ABI is emitted for unproven types.
            contract = dc_replace(prepared.contract, mode="function", c_parameters=c_parameters,
                public_symbol=vi_to_function_name(Path(module.vi_path), TargetLanguage.C)).assess_execution(source, "c", module, header)
            self.last_quality_report = self.last_lowering_report.merge_quality_report({
                "typed_dataflow": module.dataflow_status,
                "abi": ABI_VERSION,
                "runtime_delivery": "self-contained-header",
                "operation_evidence": [node.attrs.get("disposition", {}) for node in walk_ir_nodes(module.body)],
                "readability": measure_readability(source, "c", prepared.name_plan,
                    prepared.pass_diagnostics + [formatting], contract),
            })
            if receipt is not None:
                self.last_quality_report["source_operation_ledger"] = receipt
            return header, source
        self.last_lowering_report = LoweringReport(module.vi_name, module.vi_path, status="NOT_VERIFIED")
        self.last_quality_report = None
        from ..registry.hashing import canonical_path_key
        self._scalar_c_headers = {canonical_path_key(rec.vi_path): Path(rec.header_file).name
                                  for rec in subvis if rec.header_file}
        self._scalar_call_types = {}
        self._scalar_call_serial = 0
        mapping = prepared.name_plan.mapping("c")
        self._scalar_call_reserved = set(mapping) | set(mapping.values())
        self._scalar_call_reserved.update(_sanitize_name(item.name) for item in module.terminals)
        for node in walk_ir_nodes(module.body):
            self._scalar_call_reserved.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*",
                str(node.attrs.get("target", "")) + " " + " ".join(node.attrs.get("targets") or [])))
        vi_path = Path(module.vi_path)
        fn_name = vi_to_function_name(vi_path, TargetLanguage.C)
        guard = f"{fn_name.upper()}_H"
        ret_type = self._return_type(module)
        # 输出/双向端子（签名中的指针参数）：connectTo 接线发射用
        self._out_params = {
            _norm_name(_sanitize_name(t.name)): _sanitize_name(t.name)
            for t in module.terminals
            if t.direction.name != "INPUT"
        }
        # 输入端子（值参数）：体内 ctl_X 引用映射为参数名；
        # 输出端子是指针，不能按值映射，保持 ctl_ 可见
        self._in_params = {
            _norm_name(_sanitize_name(t.name)): _sanitize_name(t.name)
            for t in module.terminals
            if t.direction.name == "INPUT"
        }

        params = ", ".join(terminal_to_c(t) for t in module.terminals) or "void"
        object_modes = ("object", "state_machine", "action_engine", "task", "stream")
        if module.mode in object_modes:
            params = f"{fn_name}_t* self" + (f", {params}" if module.terminals else "")

        forward_decls = []
        if module.scc_strategy == "forward_decl":
            for rec in subvis:
                forward_decls.append(f"void {rec.function_name}(void); /* forward */")

        header = [
            f"#ifndef {guard}",
            f"#define {guard}",
            "",
            "#include <math.h>",
            "#include <stdbool.h>",
            "#include <stdint.h>",
            "#include <stdlib.h>",
            "#include <string.h>",
            "",
            "#ifndef M_PI",
            "#define M_PI 3.14159265358979323846",
            "#endif",
            "#ifndef M_E",
            "#define M_E 2.71828182845904523536",
            "#endif",
        ]
        for rec in subvis:
            if rec.header_file:
                header.append(f'#include "{Path(rec.header_file).name}"')
        header.extend([
            "",
            "#ifdef __cplusplus",
            'extern "C" {',
            "#endif",
            "",
            f"/* VI: {module.vi_name} | mode: {module.mode} */",
        ])

        if module.mode in object_modes:
            header.extend([
                f"typedef struct {fn_name}_s {{",
                "    double _state[32]; /* shift_register / feedback */",
                f"}} {fn_name}_t;",
                "",
            ])
        if forward_decls:
            header.extend(forward_decls)
            header.append("")

        header.extend([
            f"{ret_type} {fn_name}({params});",
            "",
            "#ifdef __cplusplus",
            "}",
            "#endif",
            f"#endif /* {guard} */",
            "",
        ])

        source = [f'#include "{fn_name}.h"', ""]
        if self._uses_wait_ms(module.body):
            source.extend([
                "#ifdef _WIN32",
                "#include <windows.h>",
                "static void lv_wait_ms(unsigned long ms) { Sleep((DWORD)ms); }",
                "#else",
                "#include <time.h>",
                "static void lv_wait_ms(unsigned long ms)",
                "{",
                "    struct timespec req = {(time_t)(ms / 1000UL), (long)((ms % 1000UL) * 1000000UL)};",
                "    nanosleep(&req, NULL);",
                "}",
                "#endif",
                "",
            ])
        source.extend([f"{ret_type} {fn_name}({params})", "{"])
        body_lines = self._emit_body(module)
        if body_lines:
            source.extend(body_lines)
        else:
            source.append("    /* TODO: refine from IR */")

        source.extend(["}", ""])
        header_text = "\n".join(header)
        source_text, diagnostic = prepared.name_plan.emit("\n".join(source), "c")
        source_text, formatting = format_source(source_text, "c")
        # Header macros and ABI declarations stay byte-for-byte as emitted.
        for line in source_text.splitlines():
            if re.search(r"UNLOWERED|TODO|unresolved|feedback/delay", line, re.I):
                self.last_lowering_report.add(UnsupportedEntry("CUnsupported", source_line=line))
        from dataclasses import replace
        contract = replace(prepared.contract, public_symbol=fn_name).assess(source_text, "c", header_text)
        self.last_quality_report = self.last_lowering_report.merge_quality_report({
            "readability": measure_readability(source_text, "c", prepared.name_plan,
                                               prepared.pass_diagnostics + [diagnostic, formatting], contract),
        })
        from ..ir.type_codec import terminal_to_dict
        self.last_quality_report["c_call_contract"] = {
            "abi": "legacy-scalar-v1", "vi_path": str(module.vi_path), "symbol": fn_name,
            "mode": module.mode, "return_type": ret_type,
            "terminals": [terminal_to_dict(item) for item in module.terminals],
        }
        return header_text, source_text

    @classmethod
    def _uses_wait_ms(cls, nodes) -> bool:
        for node in nodes:
            text = str(node.attrs.get("text") or node.source_line or "")
            if re.search(r"\bvitime\.WaitMs\(", text, re.I):
                return True
            if node.children and cls._uses_wait_ms(node.children):
                return True
        return False

    # ------------------------------------------------------------------

    def _return_type(self, module: IrModule) -> str:
        """有带值 return 时推断返回类型，否则 void（旧版恒 void 但仍发射
        return x; 是非法 C）。"""
        for node in module.body:
            if node.kind != IrNodeKind.RETURN:
                continue
            if not str(node.attrs.get("value", "")).strip():
                continue
            if node.result_type is not None:
                try:
                    resolved = resolve_type(node.result_type).c
                    if resolved and resolved != "void":
                        return resolved
                except Exception:
                    pass
            return "double"
        return "void"

    def _emit_body(self, module: IrModule) -> list[str]:
        """折叠结构后按序发射；扁平段落仍按 indent 层级重建块结构。

        Why ``fold_structures`` first: pseudo IR is often a flat line list with
        structure markers; folding yields nested For/While/Case nodes that map
        cleanly to C braces. Flat leftovers still rebuild blocks from indent.
        """
        # declared 必须用与签名一致的 _sanitize_name（小写），否则体内
        # `NameValueArray` 与参数 `namevaluearray` 对不上（真实VI冒烟发现）
        declared = {_sanitize_name(t.name) for t in module.terminals}
        declared.update(_sanitize_name(p) for p in (module.pseudo_params or []))
        body = self._lower_shift_registers(module.body)
        return self._emit_seq(body, 1, declared)

    _SHIFT_INIT_RE = re.compile(
        r"^(reg_\w+)\s*=\s*\w+\.addShiftRegister\(\s*init\s*=\s*([^)]*?)\s*\)\s*$"
    )
    _SHIFT_TRI_ALIAS_RE = re.compile(r"^(\w+)\s*=\s*(reg_\w+)\.tri\s*$")
    _SHIFT_WRITE_RE = re.compile(r"^(.+?)\.connectTo\((\w+)\)\s*$")

    @classmethod
    def _lower_shift_registers(cls, nodes):
        """Lower canonical shift metadata recursively to scalar C assignments.

        Canonical structures declare the only terminals that may be rewritten.
        Raw Advisor aliases remain a compatibility fallback for older IR, but a
        ``.tri`` handle is never treated as a readable value.
        """

        def text_of(node) -> str:
            if node.kind == IrNodeKind.ASSIGN:
                return f"{node.attrs.get('target', '')}={node.attrs.get('value', '')}".strip()
            return str(node.attrs.get("text") or node.source_line or "").strip()

        aliases: dict[str, str] = {}
        replacements: dict[str, str] = {}
        for node in walk_ir_nodes(nodes):
            if node.attrs.get("role") == "structure":
                replacements.update(shift_terminal_replacements(node))
                for record in node.attrs.get("shift_registers") or []:
                    if not isinstance(record, dict):
                        continue
                    register = str(record.get("register", "")).strip()
                    for alias in record.get("write_aliases") or []:
                        if register and alias:
                            aliases[str(alias)] = register
            alias_m = cls._SHIFT_TRI_ALIAS_RE.match(text_of(node))
            if alias_m:
                aliases.setdefault(alias_m.group(1), alias_m.group(2))
            init_m = cls._SHIFT_INIT_RE.match(text_of(node))
            if init_m:
                register = init_m.group(1)
                replacements.setdefault(f"{register}.tli", register)
                replacements.setdefault(f"{register}.tro", register)

        def rewrite_text(text: str) -> str:
            out = str(text)
            for old, new in sorted(replacements.items(), key=lambda item: -len(item[0])):
                out = out.replace(old, new)
            return out

        def rewrite_value(value):
            if isinstance(value, str):
                return rewrite_text(value)
            if isinstance(value, list):
                return [rewrite_value(item) for item in value]
            if isinstance(value, tuple):
                return tuple(rewrite_value(item) for item in value)
            if isinstance(value, dict):
                return {key: rewrite_value(item) for key, item in value.items()}
            return value

        def lower_list(current_nodes):
            lowered = []
            for node in current_nodes:
                original = text_of(node)
                children = lower_list(node.children)

                init_m = cls._SHIFT_INIT_RE.match(original)
                if init_m:
                    register = init_m.group(1)
                    initial = rewrite_text(init_m.group(2).strip() or "0")
                    attrs = dict(node.attrs)
                    attrs.update({"target": register, "value": initial})
                    lowered.append(
                        dc_replace(
                            node,
                            kind=IrNodeKind.ASSIGN,
                            attrs=attrs,
                            children=children,
                            source_line=f"{register} = {initial}",
                        )
                    )
                    continue

                if node.attrs.get("control_flow_scaffold"):
                    continue

                if node.kind == IrNodeKind.SHIFT_REGISTER:
                    register = str(node.attrs.get("register", "")).strip()
                    value = rewrite_text(str(node.attrs.get("value", "")).strip())
                    if node.attrs.get("phase") == "writeback" and register and value:
                        attrs = dict(node.attrs)
                        attrs.update({"target": register, "value": value})
                        lowered.append(
                            dc_replace(
                                node,
                                kind=IrNodeKind.ASSIGN,
                                attrs=attrs,
                                children=children,
                                source_line=f"{register} = {value}",
                            )
                        )
                    else:
                        lowered.append(dc_replace(node, children=children))
                    continue

                alias_m = cls._SHIFT_TRI_ALIAS_RE.match(original)
                if alias_m:
                    continue

                write_m = cls._SHIFT_WRITE_RE.match(original)
                if write_m and write_m.group(2) in aliases:
                    source = rewrite_text(write_m.group(1).strip())
                    register = aliases[write_m.group(2)]
                    attrs = dict(node.attrs)
                    attrs.update({"target": register, "value": source})
                    lowered.append(
                        dc_replace(
                            node,
                            kind=IrNodeKind.ASSIGN,
                            attrs=attrs,
                            children=children,
                            source_line=f"{register} = {source}",
                        )
                    )
                    continue

                # A write-terminal alias has no readable value; cosmetic copies
                # and standalone terminal references must not become invalid C.
                if node.kind == IrNodeKind.ASSIGN and str(node.attrs.get("value", "")).strip() in aliases:
                    continue
                if original in replacements:
                    continue

                attrs = rewrite_value(node.attrs)
                source_line = rewrite_text(node.source_line) if node.source_line else None
                lowered.append(
                    dc_replace(node, attrs=attrs, children=children, source_line=source_line)
                )
            return lowered

        return lower_list(nodes)

    def _emit_seq(self, nodes, depth: int, declared: set[str]) -> list[str]:
        """按序发射节点序列，用 indent 差维护 ``{}`` 嵌套。"""
        lines: list[str] = []
        open_levels: list[int] = []  # 已开花括号的缩进层级
        base: int | None = None

        def pad() -> str:
            return "    " * (depth + len(open_levels))

        def close_to(level: int) -> None:
            while open_levels and level <= open_levels[-1]:
                open_levels.pop()
                lines.append(f"{pad()}}}")

        from .viscript import is_scaffold_line

        for node in nodes:
            if node.kind == IrNodeKind.FUNCTION:
                continue
            # 输出接线：ter_X.connectTo(ctl_Y.t) → *ctl_Y = ter_X;
            # 必须在脚手架过滤之前拦截（connectTo 属于脚手架规则）
            text = str(node.attrs.get("text") or node.source_line or "").strip()
            cm = _CONNECT_RE.match(text)
            if cm is not None:
                ind = int(node.attrs.get("indent", 1))
                if base is None:
                    base = ind
                close_to(max(0, ind - base))
                target = self._match_out_param(cm.group(2))
                src_c = self._expr(cm.group(1))
                if target:
                    lines.append(f"{pad()}*{target} = {src_c};")
                else:
                    # 连线板无对应输出端子（或模块未带端子信息）：保持可见
                    lines.append(f"{pad()}/* output wire: {cm.group(2)} <- {cm.group(1)} */")
                continue
            # UI脚手架（panel.addControl 等）不属于算法逻辑，
            # python 路径同样过滤（python_gen 走 is_scaffold_line）
            src = node.source_line or ""
            if node.attrs.get("role") != "structure" and src and is_scaffold_line(src):
                continue
            ind = int(node.attrs.get("indent", 1))
            if base is None:
                base = ind
            level = max(0, ind - base)
            close_to(level)
            if node.attrs.get("role") == "structure":
                lines.extend(
                    self._emit_structure_c(node, depth + len(open_levels), declared)
                )
                continue
            lines.extend(self._emit_node_c(node, pad(), declared))
            if node.kind in (IrNodeKind.IF, IrNodeKind.WHILE, IrNodeKind.FOR):
                open_levels.append(level)

        close_to(0)
        return lines

    # ---- 隧道降级（设计文档步骤2）：append→数组/标量写，tis读→提升变量 ----
    _TIS_RE = re.compile(r"Tunnel_(\w+)\.tis\[(\d+)\]")
    _APPEND_RE = re.compile(r"^Tunnel_(\w+)\.append\((.*)\)\s*$")

    def _lower_tunnels(
        self,
        nodes,
        hoists: dict[str, str],
        *,
        loop_var: str | None,
        array_size: str | None,
    ):
        """重写分支内隧道引用；返回新节点列表（不修改原节点）。

        - `Tunnel_X.append(v)`：循环内(count已解析) → `tunnel_X[loop_var] = v`
          并提升数组声明；Case 分支内 → `tunnel_X = v` 提升标量。
        - `Tunnel_X.tis[k]`：任意表达式内 → `tunnel_X_in_k`，提升
          `= 0 /* TODO: wire from outer scope */`（接线解析待后续）。
        嵌套结构节点原样保留，由其自身发射时处理（外层隧道穿透暂不支持）。
        """

        def _tis_sub(m: re.Match) -> str:
            name = f"tunnel_{m.group(1)}_in_{m.group(2)}"
            hoists.setdefault(name, f"double {name} = 0; /* TODO: wire from outer scope */")
            return name

        out = []
        for node in nodes:
            if node.attrs.get("role") == "structure":
                out.append(node)
                continue
            attrs = dict(node.attrs)
            if node.kind == IrNodeKind.RAW:
                text = str(attrs.get("text") or node.source_line or "").strip()
                m = self._APPEND_RE.match(text)
                if m is not None:
                    tid, expr = m.group(1), self._TIS_RE.sub(_tis_sub, m.group(2))
                    name = f"tunnel_{tid}"
                    if loop_var and array_size:
                        hoists.setdefault(name, f"double {name}[(int)({array_size})];")
                        out.append(dc_replace(node, kind=IrNodeKind.ASSIGN, attrs={
                            **attrs, "target": f"{name}[{loop_var}]", "value": expr,
                        }))
                        continue
                    if loop_var is None:
                        hoists.setdefault(name, f"double {name} = 0;")
                        out.append(dc_replace(node, kind=IrNodeKind.ASSIGN, attrs={
                            **attrs, "target": name, "value": expr,
                        }))
                        continue
                    # 循环次数未解析：保持可见注释，不生成尺寸未知的数组
                if "text" in attrs:
                    attrs["text"] = self._TIS_RE.sub(_tis_sub, str(attrs["text"]))
            if "value" in attrs:
                attrs["value"] = self._TIS_RE.sub(_tis_sub, str(attrs["value"]))
            if "args" in attrs:
                attrs["args"] = self._TIS_RE.sub(_tis_sub, str(attrs["args"]))
            out.append(dc_replace(node, attrs=attrs))
        return out

    def _emit_structure_c(self, node, depth: int, declared: set[str]) -> list[str]:
        """折叠后的 ForLoop/WhileLoop/CaseStructure 结构节点 → C 块。

        分支内声明使用 declared 的副本（C 块作用域）；隧道读写按
        _lower_tunnels 提升到结构前（跨结构数据流可见可编译）。
        """
        pad = "    " * depth
        struct_type = node.attrs.get("struct_type", "")
        struct_id = node.attrs.get("struct_id", "")
        hoists: dict[str, str] = {}

        if struct_type in ("ForLoop", "WhileLoop"):
            # 正常只有一个 diagram 分支；异常折叠出多个时全部保留（不静默丢语义）
            body_nodes = [n for b in node.children for n in b.children]
            count = str(node.attrs.get("count", "None")).strip()
            condition = str(node.attrs.get("condition", "")).strip()
            resolved = (
                (struct_type == "ForLoop" and bool(count) and count != "None")
                or (struct_type == "WhileLoop" and bool(condition))
            )
            var = f"i_{struct_id.lower()}"
            body_nodes = self._lower_tunnels(
                body_nodes, hoists,
                loop_var=var,
                array_size=self._expr(count) if resolved else None,
            )
            declared.update(hoists)
            inner = self._emit_seq(body_nodes, depth + 1, set(declared))
            if resolved:
                if struct_type == "ForLoop":
                    head = f"{pad}for (int {var} = 0; {var} < (int)({self._expr(count)}); {var}++) {{"
                else:
                    # LabVIEW While Loops are post-tested: body always runs once,
                    # then the conditional terminal is checked.  The canonical IR
                    # condition is "continue while true", so use while(1) with a
                    # break guard instead of a pre-tested while(condition).
                    head = f"{pad}while (1) {{"
                    inner = [
                        *inner,
                        f"{'    ' * (depth + 1)}if (!({self._expr(condition)})) break;",
                    ]
            elif struct_type == "ForLoop":
                head = f"{pad}{{ /* TODO: loop count unresolved (N=None): {struct_id} */"
            else:
                head = f"{pad}{{ /* TODO: while-loop stop condition unresolved: {struct_id} */"
            return [*(f"{pad}{d}" for d in hoists.values()), head, *inner, f"{pad}}}"]

        if struct_type == "CaseStructure":
            selector = self._expr(str(node.attrs.get("selector", "")).strip() or "0")
            frames = [str(f) for f in node.attrs.get("frames", [])]
            branches = sorted(node.children, key=lambda b: b.attrs.get("branch") or 0)
            lowered_frames = [f.lower() for f in frames]
            translatable = (
                (lowered_frames == ["false", "true"] and len(branches) == 2)
                or (bool(frames) and all(self._is_number(f) for f in frames))
            )
            # 只有可翻译的帧类型才做隧道降级；字符串帧整块注释化，
            # 提前降级会白白污染 declared 且提升行无处安放
            branch_nodes = (
                [
                    self._lower_tunnels(b.children, hoists, loop_var=None, array_size=None)
                    for b in branches
                ]
                if translatable
                else [b.children for b in branches]
            )
            declared.update(hoists)
            hoist_lines = [f"{pad}{d}" for d in hoists.values()]
            if lowered_frames == ["false", "true"] and len(branches) == 2:
                false_b = self._emit_seq(branch_nodes[0], depth + 1, set(declared))
                true_b = self._emit_seq(branch_nodes[1], depth + 1, set(declared))
                return [
                    *hoist_lines,
                    f"{pad}if ({selector}) {{",
                    *true_b,
                    f"{pad}}} else {{",
                    *false_b,
                    f"{pad}}}",
                ]
            # 数字/整数范围帧（含范围 "1..3"/"..-2"/"5.."、逗号多值列表、Default）→ 整数比较。
            # 此前范围帧落到字符串分支产出 strcmp(int, "1..3")（对 int 用 strcmp，不可编译）。
            int_ok = frames and all(
                self._is_default_frame(f) or self._int_case_condition(selector, f) is not None
                for f in frames
            )
            if int_ok and any(not self._is_default_frame(f) for f in frames):
                lines: list[str] = list(hoist_lines)
                emitted_if = False
                default_body = None
                for k, nodes_k in enumerate(branch_nodes):
                    frame = frames[k] if k < len(frames) else str(k)
                    if self._is_default_frame(frame):
                        default_body = self._emit_seq(nodes_k, depth + 1, set(declared))
                        continue
                    cond = self._int_case_condition(selector, frame)
                    kw = "if" if not emitted_if else "} else if"
                    lines.append(f"{pad}{kw} ({cond}) {{")
                    lines.extend(self._emit_seq(nodes_k, depth + 1, set(declared)))
                    emitted_if = True
                if default_body is not None and emitted_if:
                    lines.append(f"{pad}}} else {{")
                    lines.extend(default_body)
                lines.append(f"{pad}}}")
                return lines
            # 字符串帧：用 strcmp 生成合法 if-else-if 链（selector 为字符串枚举）；
            # "Default" 帧映射为 else，空帧 '' 作字面空串匹配 strcmp(sel,"")。
            # 门槛用 any（至少一个非空帧）而非 all，避免含空帧的整个 Case 落 TODO。
            if frames and any(f.strip() for f in frames):
                str_branch_nodes = [
                    self._lower_tunnels(b.children, hoists, loop_var=None, array_size=None)
                    for b in branches
                ]
                declared.update(hoists)
                lines = [f"{pad}{d}" for d in hoists.values()]
                emitted_if = False
                default_body = None
                for k, nodes_k in enumerate(str_branch_nodes):
                    frame = frames[k] if k < len(frames) else branches[k].attrs.get("frame") or ""
                    if str(frame).strip().lower() == "default":
                        default_body = self._emit_seq(nodes_k, depth + 1, set(declared))
                        continue
                    kw = "if" if not emitted_if else "} else if"
                    esc = str(frame).replace("\\", "\\\\").replace('"', '\\"')
                    lines.append(f'{pad}{kw} (strcmp({selector}, "{esc}") == 0) {{')
                    lines.extend(self._emit_seq(nodes_k, depth + 1, set(declared)))
                    emitted_if = True
                if default_body is not None and emitted_if:
                    lines.append(f"{pad}}} else {{")
                    lines.extend(default_body)
                    lines.append(f"{pad}}}")
                elif emitted_if:
                    lines.append(f"{pad}}}")
                elif default_body is not None:
                    # 只有 Default 分支：直接展开（无条件）
                    lines.extend(default_body)
                return lines
            # 极端：无有效帧名，整块注释保持可见，绝不顺序执行各分支
            lines = [f"{pad}/* TODO case on ({selector}), frames={frames}: {struct_id} */"]
            for branch in branches:
                lines.append(f"{pad}/* -- frame {branch.attrs.get('frame')}: -- */")
                for line in self._emit_seq(branch.children, depth, set(declared)):
                    stripped = line.strip()
                    body = stripped[2:-2].strip() if stripped.startswith("/*") else stripped
                    lines.append(f"{pad}/* {body} */")
            return lines

        return [f"{pad}/* {node.source_line or struct_type} */"]

    def _expr(self, expr: str) -> str:
        """py_expr_to_c + 实例级 ctl_X → 输入参数名映射（需端子信息）。"""
        out = py_expr_to_c(expr)
        params = getattr(self, "_in_params", {}) or {}
        if not params:
            return out
        return re.sub(
            r"\bctl_(\w+)\b",
            lambda m: params.get(_norm_name(m.group(1)), m.group(0)),
            out,
        )

    def _match_out_param(self, ctl_name: str) -> str | None:
        """pseudo 控件名（ctl_winding3）→ C 签名中的输出指针参数名。"""
        params = getattr(self, "_out_params", {}) or {}
        for candidate in (ctl_name, ctl_name[4:] if ctl_name.startswith("ctl_") else ctl_name):
            hit = params.get(_norm_name(candidate))
            if hit:
                return hit
        return None

    _RANGE_FRAME_RE = re.compile(r"^\s*(-?\d+)?\s*\.\.\s*(-?\d+)?\s*$")

    @classmethod
    def _int_atom_condition(cls, selector: str, atom: str) -> str | None:
        """单个整数值或范围（N / N..M / ..M / N..）→ C 条件；否则 None。"""
        f = str(atom).strip()
        if re.match(r"^-?\d+$", f):
            return f"{selector} == {f}"
        m = cls._RANGE_FRAME_RE.match(f)
        if m and (m.group(1) is not None or m.group(2) is not None):
            lo, hi = m.group(1), m.group(2)
            if lo is not None and hi is not None:
                return f"({selector} >= {lo} && {selector} <= {hi})"
            if lo is not None:
                return f"{selector} >= {lo}"
            return f"{selector} <= {hi}"
        return None

    @classmethod
    def _int_case_condition(cls, selector: str, frame: str) -> str | None:
        """整数 Case 帧 → C 条件。支持精确值、LabVIEW 范围，以及逗号分隔多值列表
        （如 " -1, 1, 3 " → OR；" 0, 2, 4..9 " → 值与范围混合）。非整数返回 None。"""
        f = str(frame).strip()
        if not f:
            return None
        atoms = [a for a in f.split(",") if a.strip()]
        conds = [cls._int_atom_condition(selector, a) for a in atoms]
        if not conds or any(c is None for c in conds):
            return None
        if len(conds) == 1:
            return conds[0]
        return "(" + " || ".join(conds) + ")"

    @staticmethod
    def _is_default_frame(frame: str) -> bool:
        return str(frame).strip().lower() == "default"

    @staticmethod
    def _is_number(text: str) -> bool:
        try:
            float(text)
        except (TypeError, ValueError):
            return False
        return True

    def _emit_scalar_subvi_call(self, node, pad, declared):
        from ..ir.type_codec import terminal_from_dict, type_to_dict
        from ..ir.types import LvType, LvTypeKind, TerminalDirection
        from ..registry.hashing import canonical_path_key

        try:
            call = node.attrs["call_expression"]
            contract = node.attrs["c_call_contract"]
            if not isinstance(call, dict) or not isinstance(contract, dict):
                raise ValueError("missing C call contract")
            path = node.attrs["subvi_path"]
            if not isinstance(path, str) or not Path(path).is_absolute():
                raise ValueError("C declaration requires an exact path")
            callee = vi_to_function_name(Path(path), TargetLanguage.C)
            if (call.get("c_abi") != "legacy-scalar-v1" or contract.get("abi") != "legacy-scalar-v1"
                    or contract.get("mode") != "function" or contract.get("return_type") != "void"
                    or canonical_path_key(contract["vi_path"]) != canonical_path_key(path)
                    or contract.get("symbol") != callee
                    or self._scalar_c_headers.get(canonical_path_key(path)) != callee + ".h"):
                raise ValueError("missing exact scalar C declaration")
            if not isinstance(contract.get("terminals"), list):
                raise ValueError("invalid C terminal declaration")
            scalar = (LvTypeKind.DBL, LvTypeKind.I32, LvTypeKind.BOOLEAN)
            known_types = [type_to_dict(LvType(kind)) for kind in scalar]
            if any(not isinstance(item, dict) or not isinstance(item.get("name"), str)
                   or not item["name"].strip() or item.get("type_details") not in known_types
                   for item in contract["terminals"]):
                raise ValueError("invalid C terminal type/name")
            terminals = [terminal_from_dict(item) for item in contract["terminals"]]
            if (len({_sanitize_name(item.name) for item in terminals}) != len(terminals)
                    or any(not item.name for item in terminals)):
                raise ValueError("ambiguous C terminal names")
            if any(item.lv_type.kind not in scalar or item.direction not in
                   (TerminalDirection.INPUT, TerminalDirection.OUTPUT) for item in terminals):
                raise ValueError("unsupported scalar C declaration")
            inputs = [item for item in terminals if item.direction == TerminalDirection.INPUT]
            outputs = [item for item in terminals if item.direction == TerminalDirection.OUTPUT]
            if not isinstance(call.get("args"), list) or any(not isinstance(arg, dict) for arg in call["args"]):
                raise ValueError("invalid C input expressions")
            args = _split_top_level_c_args(str(node.attrs.get("args", "")))
            if (type(call.get("return_arity")) is not int or call["return_arity"] != len(outputs)
                    or len(args) != len(inputs) or len(call["args"]) != len(inputs)
                    or [arg["type"] for arg in call["args"]] != [type_to_dict(item.lv_type) for item in inputs]
                    or [type_to_dict(item.lv_type) for item in outputs] != call["all_return_types"]):
                raise ValueError("C call arity/type mismatch")
            slot = call.get("generated_slot")
            if slot is not None and (type(slot) is not int or not 0 <= slot < len(outputs)):
                raise ValueError("invalid C output projection")
            selected = outputs if slot is None else [outputs[slot]]
            targets = node.attrs.get("targets", [])
            if (not isinstance(targets, list) or len(targets) != len(selected)
                    or call["types"] != [type_to_dict(item.lv_type) for item in selected]
                    or any(not isinstance(target, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", target)
                           for target in targets)):
                raise ValueError("invalid C result bindings")
            target_types = dict(self._scalar_call_types)
            for target, terminal in zip(targets, selected):
                typ = resolve_type(terminal.lv_type).c
                if ((target in declared and target_types.get(target) != typ)
                        or (target in target_types and target_types[target] != typ)):
                    raise ValueError("C result aliases an incompatible binding")
                target_types[target] = typ
        except (KeyError, TypeError, ValueError):
            return [f"{pad}/* UNLOWERED: SubVI lacks a compatible scalar C call contract */"]

        lines, results = [], []
        for terminal in outputs:
            self._scalar_call_serial += 1
            name = "lv_call_result_{}".format(self._scalar_call_serial)
            while name in self._scalar_call_reserved or name in declared:
                name += "_value"
            self._scalar_call_reserved.add(name)
            declared.add(name)
            results.append(name)
            lines.append(f"{pad}{resolve_type(terminal.lv_type).c} {name} = 0;")
        actual, input_index, output_index = [], 0, 0
        for terminal in terminals:
            if terminal.direction == TerminalDirection.INPUT:
                actual.append(self._expr(args[input_index]))
                input_index += 1
            else:
                actual.append("&" + results[output_index])
                output_index += 1
        lines.append(f"{pad}{callee}({', '.join(actual)});")
        selected_results = results if slot is None else [results[slot]]
        for target, terminal, result in zip(targets, selected, selected_results):
            prefix = "" if target in declared else resolve_type(terminal.lv_type).c + " "
            lines.append(f"{pad}{prefix}{target} = {result};")
            declared.add(target)
            self._scalar_call_types[target] = resolve_type(terminal.lv_type).c
        return lines

    def _emit_node_c(self, node, pad: str, declared: set[str]) -> list[str]:
        """单节点 → C 行；无可靠映射时注释保留原文（可见、可编译失败定位）。

        Prefer a ``/* ... */`` remnant over emitting invalid C that hides the
        original LabVIEW/pseudo expression from reviewers and coverage tools.
        """
        if node.kind == IrNodeKind.COMMENT:
            text = str(node.attrs.get("text") or node.source_line or "").replace("*/", "* /")
            return [f"{pad}/* {line} */" for line in text.splitlines()]
        if node.kind == IrNodeKind.ASSIGN:
            target = node.attrs.get("target", "")
            raw_value = str(node.attrs.get("value", "")).strip()
            m = _BUILD_ARRAY_RE.match(raw_value)
            if m is not None and target.isidentifier() and target not in declared:
                declared.add(target)
                return [f"{pad}double {target}[] = {{{self._expr(m.group(1))}}};"]
            value = self._expr(raw_value)
            if self._PY_ONLY_RE.search(value):
                emitted = self._emit_vicluster_c(f"{target}={raw_value}", pad, declared)
                if emitted:
                    return emitted
                # 无C等价物的表达式保持可见，不生成必然编译失败的语句
                return [f"{pad}/* UNLOWERED: {target} = {raw_value} */"]
            output = re.fullmatch(r"(ctl_\w+)\.t", target)
            if output:
                parameter = self._match_out_param(output.group(1))
                if parameter:
                    return [f"{pad}*{parameter} = {value};"]
            if target == value and target in declared:
                # ctl 映射后退化为自赋值（x = x）：无意义，跳过
                return []
            if target.isidentifier() and target not in declared:
                declared.add(target)
                return [f"{pad}{self._decl_type(node)} {target} = {value};"]
            return [f"{pad}{target} = {value};"]
        if node.kind == IrNodeKind.RETURN:
            value = str(node.attrs.get("value", "")).strip()
            if not value:
                return [f"{pad}return;"]
            return [f"{pad}return {self._expr(value)};"]
        if node.kind == IrNodeKind.IF:
            cond = self._header_expr(node, prefix="if")
            return [f"{pad}if ({self._expr(cond)}) {{"]
        if node.kind == IrNodeKind.WHILE:
            cond = self._header_expr(node, prefix="while")
            return [f"{pad}while ({self._expr(cond)}) {{"]
        if node.kind == IrNodeKind.FOR:
            return [f"{pad}{self._for_header(node)}"]
        if node.kind == IrNodeKind.SHIFT_REGISTER:
            register = str(node.attrs.get("register", "")).strip()
            value = str(node.attrs.get("value", "")).strip()
            if node.attrs.get("phase") == "writeback" and register and value:
                return [f"{pad}{register} = {self._expr(value)};"]
            return [f"{pad}/* UNLOWERED shift_register: {node.source_line or ''} */"]
        if node.kind == IrNodeKind.FEEDBACK:
            return [f"{pad}/* feedback/delay: {node.attrs.get('raw', '')} */"]
        if node.kind == IrNodeKind.CALL:
            if node.attrs.get("call_kind") == "subvi" and node.attrs.get("resolved"):
                return self._emit_scalar_subvi_call(node, pad, declared)
            args = self._expr(node.attrs.get("args", ""))
            callee = node.attrs.get("callee", "")
            if not callee and node.attrs.get("call_kind") == "subvi":
                # 与 python_gen 同规则：resolved 的子VI用 callee_fn，否则保持可见
                if node.attrs.get("resolved") and node.attrs.get("callee_fn"):
                    callee = node.attrs["callee_fn"]
                else:
                    name = Path(node.attrs.get("subvi_path", "")).stem or "subvi"
                    return [f"{pad}/* unresolved subvi call: {name}({node.attrs.get('args', '')}) */"]
            if not callee:
                return [f"{pad}/* {node.source_line or 'call'} */"]
            return [f"{pad}{callee}({args});"]
        if node.kind == IrNodeKind.UNSUPPORTED_INTRINSIC:
            kind = str(node.attrs.get("kind") or "UnsupportedIntrinsic")
            nodes = ", ".join(str(item) for item in (node.attrs.get("nodes") or []))
            suffix = f"; nodes: {nodes}" if nodes else ""
            return [f"{pad}/* UNLOWERED: {kind}{suffix} */"]
        if node.kind == IrNodeKind.CLUSTER_UNBUNDLE:
            emitted = self._emit_cluster_unbundle_c(node, pad, declared)
            if emitted:
                return emitted
        if node.kind == IrNodeKind.CLUSTER_BUILD:
            emitted = self._emit_cluster_build_c(node, pad, declared)
            if emitted:
                return emitted
        if node.kind in (IrNodeKind.ARRAY_BUILD, IrNodeKind.ARRAY_INDEX):
            emitted = self._emit_array_c(node, pad, declared)
            if emitted:
                return emitted
        if node.kind == IrNodeKind.RAW:
            emitted = self._emit_raw_c(node, pad, declared)
            if emitted:
                return emitted
        return [f"{pad}/* UNLOWERED: {node.source_line or node.kind.value} */"]

    # 翻译后仍残留这些前缀说明表达式没有C等价物，保持注释可见。
    # main_diagram/diagram_N 是提取不完整时（结构声明无with块）泄漏的图API引用
    # vistring.string_length 已在 py_expr_to_c 映射为 strlen；其余 vistring
    # （match_pattern/string_subset/byte_array 转换）无安全C等价，命中此处保持注释。
    # 无 C 等价物 → 保持注释。含 viscript 库、图对象、以及循环/移位寄存器对象引用：
    #   WhileLoop_N.addShiftRegister(init=...)（init= 是 Python 关键字参数，非法 C）、
    #   reg_N.tli/.tri/.tro（移位寄存器端子，对标量做成员访问非法）、vitime.*。
    _PY_ONLY_RE = re.compile(
        r"\b(?:vilogic|vimath|viarray|vicluster|vibridge|vistring|vitime|panel|np|numpy|math"
        r"|main_diagram|diagram_\d+"
        r"|(?:While|For)Loop_\d+|reg_\d+)\."
        r"|addShiftRegister\("
    )
    _RAW_ASSIGN_RE = re.compile(r"^([A-Za-z_]\w*(?:\.\w+)*)\s*=\s*([^=].*)$")

    def _emit_vicluster_c(self, text: str, pad: str, declared: set[str]) -> list[str] | None:
        """NamedUnbundle/NamedBundle → C 结构体字段读写（语料中频次最高的两个API）。"""
        m = _NAMED_UNBUNDLE_RE.match(text)
        if m is not None:
            targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
            source = m.group(2).strip()
            fields = re.findall(r'"([^"]+)"', m.group(3))
            if targets and len(targets) == len(fields):
                source_c = self._expr(source)
                lines = []
                for tgt, fld in zip(targets, fields):
                    member = f"{source_c}.{_c_field(fld)}"
                    if tgt.isidentifier() and tgt not in declared:
                        declared.add(tgt)
                        lines.append(f"{pad}double {tgt} = {member};")
                    else:
                        lines.append(f"{pad}{tgt} = {member};")
                return lines
            return None
        m = _NAMED_BUNDLE_RE.match(text)
        if m is not None:
            tgt, base = m.group(1), m.group(2).strip()
            pairs = _FIELD_PAIR_RE.findall(m.group(3))
            if not pairs:
                return None
            lines = []
            if tgt.isidentifier() and tgt not in declared:
                declared.add(tgt)
                lines.append(f"{pad}/* NOTE: declare struct type for {tgt} (cluster) */")
            lines.append(f"{pad}{tgt} = {self._expr(base)};")
            for fld, val in pairs:
                lines.append(f"{pad}{tgt}.{_c_field(fld)} = {self._expr(val.strip())};")
            return lines
        return None

    def _emit_raw_c(self, node, pad: str, declared: set[str]) -> list[str] | None:
        """RAW 节点尽力降级为 C 赋值（如 M1 ast_builder 产出的 vilogic.Select 行）。"""
        text = str(node.attrs.get("text") or node.source_line or "").strip()
        wait = re.match(r"^vitime\.WaitMs\(\s*(.*?)\s*\)\s*$", text, re.I | re.DOTALL)
        if wait and wait.group(1):
            return [f"{pad}lv_wait_ms((unsigned long)({self._expr(wait.group(1))}));"]
        emitted = self._emit_vicluster_c(text, pad, declared)
        if emitted:
            return emitted
        m = self._RAW_ASSIGN_RE.match(text)
        if not m:
            return None
        target, rhs = m.group(1), m.group(2).strip()
        value = self._expr(rhs)
        if self._PY_ONLY_RE.search(value):
            return None
        if target.isidentifier() and target not in declared:
            declared.add(target)
            return [f"{pad}double {target} = {value};"]
        return [f"{pad}{target} = {value};"]

    def _emit_cluster_unbundle_c(self, node, pad: str, declared: set[str]) -> list[str] | None:
        targets = node.attrs.get("targets") or []
        source = node.attrs.get("source", "")
        fields = node.attrs.get("fields") or []
        if not (targets and source and fields and len(targets) == len(fields)):
            return None
        source_c = self._expr(source)
        lines = []
        for tgt, fld in zip(targets, fields):
            if tgt.isidentifier() and tgt not in declared:
                declared.add(tgt)
                lines.append(f"{pad}double {tgt} = {source_c}.{fld};")
            else:
                lines.append(f"{pad}{tgt} = {source_c}.{fld};")
        return lines

    def _emit_cluster_build_c(self, node, pad: str, declared: set[str]) -> list[str] | None:
        targets = node.attrs.get("targets") or []
        base = node.attrs.get("base", "")
        fields = node.attrs.get("fields") or {}
        if not (len(targets) == 1 and isinstance(fields, dict) and fields):
            return None
        tgt = targets[0]
        lines = []
        if tgt.isidentifier() and tgt not in declared:
            declared.add(tgt)
            lines.append(f"{pad}/* NOTE: declare struct type for {tgt} (cluster) */")
        if base:
            lines.append(f"{pad}{tgt} = {base};")
        for k, v in fields.items():
            lines.append(f"{pad}{tgt}.{k} = {self._expr(str(v))};")
        return lines

    def _emit_array_c(self, node, pad: str, declared: set[str]) -> list[str] | None:
        target = node.attrs.get("target", "")
        value = str(node.attrs.get("value", "")).strip()
        if not (target and value):
            return None
        m = re.match(r"^\[(.*)\]$", value)
        if m is not None:
            if target.isidentifier() and target not in declared:
                declared.add(target)
                return [f"{pad}double {target}[] = {{{self._expr(m.group(1))}}};"]
            # C 数组不可整体重赋值
            return [f"{pad}/* TODO rebuild array: {target} = {value} */"]
        if target.isidentifier() and target not in declared:
            declared.add(target)
            return [f"{pad}double {target} = {self._expr(value)};"]
        return [f"{pad}{target} = {self._expr(value)};"]

    @staticmethod
    def _header_expr(node, *, prefix: str) -> str:
        header = str(node.attrs.get("header", "")).strip()
        expr = header[len(prefix):].strip() if header.startswith(prefix) else header
        return expr.rstrip(":").strip() or "true"

    def _for_header(self, node) -> str:
        header = str(node.attrs.get("header", "")).strip()
        m = _RANGE_RE.match(header)
        if m:
            var = m.group(1)
            bounds = [b.strip() for b in m.group(2).split(",") if b.strip()]
            if len(bounds) == 1:
                return f"for (int {var} = 0; {var} < {self._expr(bounds[0])}; {var}++) {{"
            if len(bounds) == 2:
                start, stop = (self._expr(b) for b in bounds)
                return f"for (int {var} = {start}; {var} < {stop}; {var}++) {{"
            if len(bounds) == 3:
                start, stop, step = (self._expr(b) for b in bounds)
                return f"for (int {var} = {start}; {var} < {stop}; {var} += {step}) {{"
        # 无法翻译的迭代形式：保留原文，块结构照常闭合
        return f"{{ /* TODO C for-loop: {header} */"

    @staticmethod
    def _decl_type(node) -> str:
        value = str(node.attrs.get("value", "")).strip()
        if value.startswith(('"', "'")):
            return "const char*"
        if value in ("True", "False", "true", "false"):
            return "bool"
        return "double"

    @staticmethod
    def _sanitize(name: str) -> str:
        return re.sub(r"\W", "_", name or "")
