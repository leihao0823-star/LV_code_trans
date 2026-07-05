"""Build Typed IR from VI_AST / EnrichedVI_AST (指南 §3.4, §4 步骤1.8)."""

from __future__ import annotations

import ast as py_ast
import re
from pathlib import Path

from ..ast.models import OpKind, OpNode
from ..bridge.agent import TargetLanguage
from ..graph.interface_parser import parse_interface
from ..graph.terminal_merge import merge_terminals
from ..sdk.library import SDKLibrary
from ..semantic.enrich import EnrichedVI_AST
from ..types.naming import normalize_key, vi_to_function_name
from ..types.type_system import infer_type_from_literal
from ..types.vi_mode import detect_vi_mode
from .nodes import IrModule, IrNodeKind, TypedIrNode
from .types import LvType, LvTypeKind, Terminal, TerminalDirection

_SUBVI_CALL_RE = re.compile(
    r"vibridge\.subvi\(\s*r?[\"']([^\"']+)[\"']\s*,?(.*)\)\s*(?:\[(.+)\])?\s*$",
    re.I | re.DOTALL,
)
_NAMED_UNBUNDLE_RE = re.compile(
    r"^([\w,\s]+)=\s*vicluster\.NamedUnbundle\(([^,]+),\[(.*)\]\)\s*$",
    re.I,
)
_NAMED_BUNDLE_RE = re.compile(
    r"^([\w,\s]+)=\s*vicluster\.NamedBundle\(([^,]+),\{(.+)\}\)\s*$",
    re.I | re.DOTALL,
)


def build_ir_from_enriched(
    enriched: EnrichedVI_AST,
    vi_path: Path,
    subvi_info: str,
    sdk: SDKLibrary,
    *,
    scc_strategy: str = "none",
    pseudo: str = "",
) -> IrModule:
    """VI_AST → IrModule with CALL.resolved for known subVI callees."""
    ast = enriched.ast
    vi_path = vi_path.resolve()
    iface = parse_interface(subvi_info)
    mode = detect_vi_mode(vi_path, pseudo, subvi_info)

    terminals = merge_terminals(iface.terminals, ast, pseudo=pseudo)
    if not terminals:
        terminals = _terminals_from_controls(ast)

    body: list[TypedIrNode] = []
    for op in ast.operations:
        node = _op_to_ir_node(op, enriched, sdk)
        if node is not None:
            body.append(node)

    return IrModule(
        vi_path=str(vi_path),
        vi_name=vi_path.stem,
        mode=mode.value,
        terminals=terminals,
        callees=list(ast.subvi_dependencies),
        body=body,
        scc_strategy=scc_strategy,
        ir_version=3,
        pseudo_source=pseudo or "",
    )


def resolve_subvi_fn(callee_path: str, sdk: SDKLibrary) -> tuple[str, bool]:
    """Return (function_name, resolved) for a subVI path."""
    if not callee_path:
        return "", False

    candidates: list[str] = [callee_path]
    p = Path(callee_path)
    if p.is_file():
        candidates.append(str(p.resolve()))

    for raw in candidates:
        key = str(Path(raw).resolve()).lower() if Path(raw).exists() else raw.lower()
        if key in sdk.converted_functions:
            ir = sdk.converted_functions[key]
            fn = ir.get("function_name") if isinstance(ir, dict) else None
            path = Path(raw) if Path(raw).exists() else Path(callee_path)
            return fn or vi_to_function_name(path, TargetLanguage.PYTHON), True

    stem_key = normalize_key(p.stem)
    for key, ir in sdk.converted_functions.items():
        if normalize_key(Path(key).stem) == stem_key:
            fn = ir.get("function_name") if isinstance(ir, dict) else None
            return fn or vi_to_function_name(Path(key), TargetLanguage.PYTHON), True

    return "", False


def subvis_from_sdk(sdk: SDKLibrary) -> list:
    """Build ConvertedVI list from SDK cache for codegen imports."""
    from ..registry import ConvertedVI

    out: list[ConvertedVI] = []
    seen: set[str] = set()
    for key, ir in sdk.converted_functions.items():
        stem = normalize_key(Path(key).stem)
        if stem in seen:
            continue
        seen.add(stem)
        fn = ir.get("function_name") if isinstance(ir, dict) else None
        fn = fn or vi_to_function_name(Path(key), TargetLanguage.PYTHON)
        out.append(
            ConvertedVI(
                vi_path=key,
                vi_name=Path(key).stem,
                function_name=fn,
                target="python",
                source_file=ir.get("source_file", "") if isinstance(ir, dict) else "",
            )
        )
    return out


def _terminals_from_controls(ast) -> list[Terminal]:
    terminals: list[Terminal] = []
    for ctl in ast.input_controls:
        terminals.append(
            Terminal(
                name=ctl.label or ctl.ctl_name,
                direction=TerminalDirection.INPUT,
                lv_type=_dtype_to_lv(ctl.dtype),
            )
        )
    for ctl in ast.output_controls:
        terminals.append(
            Terminal(
                name=ctl.label or ctl.ctl_name,
                direction=TerminalDirection.OUTPUT,
                lv_type=_dtype_to_lv(ctl.dtype),
            )
        )
    return terminals


def _dtype_to_lv(dtype: str) -> LvType:
    d = (dtype or "").lower()
    if d in ("double", "dbl", "f64"):
        return LvType(kind=LvTypeKind.DBL)
    if d in ("i32", "int"):
        return LvType(kind=LvTypeKind.I32)
    if d in ("string", "str"):
        return LvType(kind=LvTypeKind.STRING)
    if d in ("boolean", "bool"):
        return LvType(kind=LvTypeKind.BOOLEAN)
    if d in ("cluster",):
        return LvType(kind=LvTypeKind.CLUSTER)
    return LvType(kind=LvTypeKind.UNKNOWN)


def _op_to_ir_node(op: OpNode, enriched: EnrichedVI_AST, sdk: SDKLibrary) -> TypedIrNode | None:
    line = op.source_line
    sem = enriched.var_semantics

    if op.op_kind in (OpKind.SCAFFOLD,):
        return None

    if op.op_kind == OpKind.SUBVI_CALL:
        callee_path = op.attrs.get("callee_path", "")
        fn, resolved = resolve_subvi_fn(callee_path, sdk)
        targets = op.result_vars
        args, index_suffix = _parse_subvi_args(line)
        return TypedIrNode(
            kind=IrNodeKind.CALL,
            attrs={
                "call_kind": "subvi",
                "subvi_path": callee_path,
                "callee_fn": fn,
                "resolved": resolved,
                "args": args,
                "index_suffix": index_suffix,
                "targets": targets,
            },
            source_line=line,
        )

    if op.op_kind in (OpKind.ARITHMETIC, OpKind.COMPARISON, OpKind.ASSIGN):
        expr = op.attrs.get("expr", "")
        target = ", ".join(op.result_vars) if op.result_vars else ""
        sem_name = sem.get(op.result_vars[0]) if op.result_vars else None
        return TypedIrNode(
            kind=IrNodeKind.ASSIGN,
            attrs={"target": target, "value": expr},
            source_line=line,
            semantic_name=sem_name,
            result_type=infer_type_from_literal(expr),
        )

    if op.op_kind == OpKind.NAMED_UNBUNDLE:
        targets, source, fields = _parse_named_unbundle(line)
        sem_names = [sem.get(t, t) for t in targets] if targets else []
        return TypedIrNode(
            kind=IrNodeKind.CLUSTER_UNBUNDLE,
            attrs={
                "op": "cluster_get",
                "source": source,
                "fields": fields,
                "targets": targets,
                "raw": line,
            },
            source_line=line,
            semantic_name=sem_names[0] if len(sem_names) == 1 else None,
        )
    if op.op_kind == OpKind.NAMED_BUNDLE:
        targets, base, fields = _parse_named_bundle(line)
        return TypedIrNode(
            kind=IrNodeKind.CLUSTER_BUILD,
            attrs={
                "op": "cluster_set",
                "base": base,
                "fields": fields,
                "targets": targets,
                "raw": line,
            },
            source_line=line,
        )
    if op.op_kind in (OpKind.FOR_LOOP, OpKind.CASE):
        return TypedIrNode(
            kind=IrNodeKind.UNSUPPORTED_INTRINSIC,
            attrs={"kind": "DiagramControlFlow", "source_line": line},
            source_line=line,
        )

    if op.op_kind == OpKind.CONNECT_TO:
        return TypedIrNode(IrNodeKind.RAW, attrs={"text": line}, source_line=line)

    if line and any(k in line for k in ("main_diagram.", "addCaseStructure", "addForLoop")):
        kind = "DiagramControlFlow" if "addCase" in line or "addForLoop" in line else "DiagramAPI"
        return TypedIrNode(
            kind=IrNodeKind.UNSUPPORTED_INTRINSIC,
            attrs={"kind": kind, "source_line": line},
            source_line=line,
        )

    if line:
        return TypedIrNode(IrNodeKind.RAW, attrs={"text": line}, source_line=line)
    return None


def _parse_subvi_args(line: str) -> tuple[str, str]:
    m = _SUBVI_CALL_RE.search(line or "")
    if not m:
        return "", ""
    args = (m.group(2) or "").strip().rstrip(",")
    index_suffix = (m.group(3) or "").strip()
    return args, index_suffix


def _parse_named_unbundle(line: str) -> tuple[list[str], str, list[str]]:
    m = _NAMED_UNBUNDLE_RE.match((line or "").strip())
    if not m:
        return [], "", []
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    source = m.group(2).strip()
    fields_raw = m.group(3)
    try:
        fields = py_ast.literal_eval(f"[{fields_raw}]")
        fields = [str(f) for f in fields]
    except (SyntaxError, ValueError):
        fields = [f.strip().strip('"\'') for f in fields_raw.split(",") if f.strip()]
    return targets, source, fields


def _parse_named_bundle(line: str) -> tuple[list[str], str, dict[str, str]]:
    m = _NAMED_BUNDLE_RE.match((line or "").strip())
    if not m:
        return [], "", {}
    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    base = m.group(2).strip()
    dict_body = "{" + m.group(3) + "}"
    try:
        fields = py_ast.literal_eval(dict_body)
        if not isinstance(fields, dict):
            fields = {}
    except (SyntaxError, ValueError):
        fields = {}
    return targets, base, fields
