"""Build Typed IR from VI_AST / EnrichedVI_AST (指南 §3.4, §4 步骤1.8).

``build_ir_from_enriched`` is the enriched path (Parser→Semantic→IR); the
lighter ``builder.build_ir`` path parses pseudo lines directly.
"""

from __future__ import annotations

import ast as py_ast
import re
from pathlib import Path

from ..ast.models import OpKind, OpNode
from ..contracts.targets import TargetLanguage
from ..graph.interface_parser import parse_interface
from ..graph.terminal_merge import find_control_id_collisions, merge_terminals
from ..lowering.rules.subvi import align_call_args_to_signature, split_top_level_args
from ..sdk.library import SDKLibrary
from ..semantic.enrich import EnrichedVI_AST
from ..types.naming import normalize_key, vi_to_function_name
from ..types.type_system import infer_type_from_literal
from ..types.vi_mode import detect_vi_mode
from .nodes import IrModule, IrNodeKind, TypedIrNode
from .types import LvType, LvTypeKind, Terminal, TerminalDirection
from .bundle_parse import fold_diagram_constants, parse_bundle_fields


_SUBVI_CALL_RE = re.compile(
    r"vibridge\.subvi\(\s*(?:BASE_PATH\s*\+\s*)?r?[\"']([^\"']+)[\"']\s*,?(.*)\)\s*(?:\[(.+)\])?\s*$",
    re.I | re.DOTALL,
)
# polymorphicSubVI wraps its wires in inputs=[...] instead of passing them
# positionally; unwrap so both call forms feed the same signature alignment.
_POLY_SUBVI_CALL_RE = re.compile(
    r"vibridge\.polymorphicSubVI\(.*?inputs\s*=\s*\[(.*)\]\s*\)\s*(?:\[(.+)\])?\s*$",
    re.I | re.DOTALL,
)
# Optional trailing [0] / [i] — common when unbundling a single field.
_NAMED_UNBUNDLE_RE = re.compile(
    r"^([\w,\s]+)=\s*vicluster\.NamedUnbundle\(([^,]+),\[(.*)\]\)(?:\[[^\]]*\])?\s*$",
    re.I,
)
_NAMED_BUNDLE_RE = re.compile(
    r"^([\w,\s]+)=\s*vicluster\.NamedBundle\(([^,]+),\{(.+)\}\)\s*$",
    re.I | re.DOTALL,
)
_BUNDLE_FIELD_PAIR_RE = re.compile(r'["\']([^"\']+)["\']\s*:\s*([^,{}]+)')


def build_ir_from_enriched(
    enriched: EnrichedVI_AST,
    vi_path: Path,
    subvi_info: str,
    sdk: SDKLibrary,
    *,
    scc_strategy: str = "none",
    pseudo: str = "",
) -> IrModule:
    """
    EnrichedVI_AST → IrModule：合并 interface/面板 terminals，并把 OpNode 降为 TypedIrNode。

    CALL.resolved 依赖 SDK 已缓存的 callee；deps 本身不在此计算。
    """
    ast = enriched.ast
    vi_path = vi_path.resolve()
    iface = parse_interface(subvi_info)
    mode = detect_vi_mode(vi_path, pseudo, subvi_info)

    panel_terminals = merge_terminals([], ast, pseudo=pseudo)
    authoritative = iface.declaration_status in ("declared", "failed")
    terminals = merge_terminals(iface.terminals, ast, pseudo=pseudo, authoritative=authoritative)
    if not terminals and not authoritative:
        terminals = _terminals_from_controls(ast)

    body: list[TypedIrNode] = []
    for op in ast.operations:
        node = _op_to_ir_node(op, enriched, sdk)
        if node is not None:
            # 透传缩进层级（parser 记录）：C 后端结构折叠依赖它重建块
            if "indent" in op.attrs:
                node.attrs.setdefault("indent", op.attrs["indent"])
            body.append(node)

    control_collisions = find_control_id_collisions(pseudo)
    if control_collisions:
        body.append(
            TypedIrNode(
                kind=IrNodeKind.UNSUPPORTED_INTRINSIC,
                attrs={
                    "kind": "AdvisorControlIdCollision",
                    "control_ids": sorted(control_collisions),
                    "definitions": control_collisions,
                    "detail": "distinct front-panel controls share one advisor ctl_* identifier",
                },
                source_line=", ".join(sorted(control_collisions)),
            )
        )

    return IrModule(
        vi_path=str(vi_path),
        vi_name=vi_path.stem,
        mode=mode.value,
        terminals=terminals,
        callees=list(ast.subvi_dependencies),
        body=body,
        scc_strategy=scc_strategy,
        ir_version=5,
        pseudo_params=_parse_pseudo_params(pseudo) if not authoritative else [],
        pseudo_source=pseudo or "",
        interface_status=iface.declaration_status,
        interface_diagnostics=list(iface.diagnostics),
        output_slots=dict(iface.output_slots),
        panel_terminals=panel_terminals,
        control_bindings={ctl.ctl_name: ctl.label or ctl.ctl_name for ctl in ast.all_controls()},
        panel_defaults={ctl.label or ctl.ctl_name: ctl.attrs["default"] for ctl in ast.all_controls() if "default" in ctl.attrs},
    )


def _parse_pseudo_params(pseudo: str) -> list[str]:
    """Recover Advisor ``def`` parameters for connector-less production extracts."""

    for line in (pseudo or "").splitlines():
        match = re.match(r"^\s*def\s+[A-Za-z_]\w*\s*\((.*)\)\s*:\s*$", line)
        if not match:
            continue
        params: list[str] = []
        for item in split_top_level_args(match.group(1)):
            name = item.partition("=")[0].partition(":")[0].strip().lstrip("*")
            if re.fullmatch(r"[A-Za-z_]\w*", name):
                params.append(name)
        return params
    return []


def resolve_subvi_fn(callee_path: str, sdk: SDKLibrary) -> tuple[str, bool]:
    """Return (function_name, resolved) for a subVI path."""
    if not callee_path:
        return "", False

    metadata = sdk.get_converted_function(callee_path)
    if metadata is None or metadata.get("interface_status") == "failed":
        return "", False
    return metadata.get("function_name") or vi_to_function_name(
        Path(callee_path), TargetLanguage.PYTHON,
    ), True


def subvis_from_sdk(
    sdk: SDKLibrary,
    callees: list[str] | None = None,
    *, target=None, output_dir=None,
) -> list:
    """Build ConvertedVI list from SDK cache for codegen imports.

    When ``callees`` is provided (module.callees / call-graph deps), only those
    entries are returned — never the entire SDK (avoids unused imports).
    """
    from ..registry import ConvertedVI

    selected = TargetLanguage.PYTHON if target is None else target
    if selected not in (TargetLanguage.PYTHON, TargetLanguage.C):
        raise ValueError("Unsupported SDK target")
    entries = list(sdk.converted_functions.items())
    if callees is not None:
        entries = [(callee, sdk.get_converted_function(callee)) for callee in callees if callee]

    out: list[ConvertedVI] = []
    seen: set[str] = set()
    for key, ir in entries:
        if ir is None or ir.get("interface_status") == "failed":
            continue
        if selected is TargetLanguage.C:
            source_path = ir.get("c_source_file", "")
            header_path = ir.get("c_header_file", "")
            if (not source_path or not header_path or not Path(source_path).is_file()
                    or not Path(header_path).is_file()):
                continue
            if output_dir is not None and any(
                    Path(path).parent.resolve() != Path(output_dir).resolve()
                    for path in (source_path, header_path)):
                continue
        identity = str(Path(key).resolve()).lower()
        if identity in seen:
            continue
        seen.add(identity)
        fn = ir.get("function_name") if isinstance(ir, dict) else None
        fn = fn or vi_to_function_name(Path(key), selected)
        out.append(
            ConvertedVI(
                vi_path=key,
                vi_name=Path(key).stem,
                function_name=fn,
                target=selected.value,
                source_file=(ir.get("c_source_file", "") if selected is TargetLanguage.C
                             else ir.get("source_file", "")) if isinstance(ir, dict) else "",
                header_file=ir.get("c_header_file") if isinstance(ir, dict) else None,
            )
        )
    return out


def _terminals_from_controls(ast) -> list[Terminal]:
    """Fallback when interface+merge yield no pins — panel controls only."""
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
    """Map panel dtype tokens to LvType; unknown stays UNKNOWN (no silent DBL)."""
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

    if op.op_kind == OpKind.ADVISOR_GRAPH_CYCLE:
        return TypedIrNode(
            kind=IrNodeKind.UNSUPPORTED_INTRINSIC,
            attrs={
                "kind": "AdvisorGraphCycle",
                "nodes": list(op.attrs.get("nodes") or []),
                "detail": str(op.attrs.get("detail") or ""),
            },
            source_line=line,
        )

    if op.op_kind == OpKind.SUBVI_CALL:
        callee_path = op.attrs.get("callee_path", "")
        fn, resolved = resolve_subvi_fn(callee_path, sdk)
        targets = op.result_vars
        args = str(op.attrs.get("args", ""))
        index_suffix = str(op.attrs.get("index_suffix", ""))
        if not args and not index_suffix:
            args, index_suffix = _parse_subvi_args(line)
        if _is_dynamic_data_to_1d_dbl_array(
            callee_path,
            targets,
            args,
            index_suffix,
        ):
            return TypedIrNode(
                kind=IrNodeKind.INTRINSIC,
                attrs={
                    "op": "dynamic_data_to_1d_dbl_array",
                    "input": args.strip(),
                    "target": targets[0],
                    "evidence": "synthetic_subvi_numeric_suffix+Dynamic_Data_Type->Array[0]",
                },
                source_line=line,
                result_type=LvType(
                    kind=LvTypeKind.ARRAY,
                    element_type=LvType(kind=LvTypeKind.DBL),
                ),
            )
        # vibridge wire order ≠ Python def order — align when signature known.
        sig = sdk.get_subvi_signature(callee_path)
        if sig and sig.params:
            args = align_call_args_to_signature(args, sig.params)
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

    if op.op_kind == OpKind.POLYMORPHIC_SUBVI_CALL:
        # selection= is fixed at extraction time, so the dispatch is static:
        # emit a direct call on the selected instance, not a runtime dispatcher.
        wrapper = str(op.attrs.get("callee_path", ""))
        instance = str(op.attrs.get("instance_path", "")) or wrapper
        fn, resolved = resolve_subvi_fn(instance, sdk)
        args, index_suffix = _parse_poly_subvi_args(line)
        sig = sdk.get_subvi_signature(instance)
        if sig and sig.params:
            args = align_call_args_to_signature(args, sig.params)
        return TypedIrNode(
            kind=IrNodeKind.CALL,
            attrs={
                "call_kind": "subvi",
                "subvi_path": instance,
                "polymorphic_wrapper": wrapper,
                "polymorphic_selection": op.attrs.get("selection"),
                "callee_fn": fn,
                "resolved": resolved,
                "args": args,
                "index_suffix": index_suffix,
                "targets": op.result_vars,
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
        targets = list(op.result_vars)
        source = str(op.attrs.get("source", ""))
        fields = list(op.attrs.get("fields") or [])
        if not targets or not source or not fields:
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
        targets = list(op.result_vars)
        base = str(op.attrs.get("base", ""))
        fields = dict(op.attrs.get("fields") or {})
        if not targets or not base or not fields:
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
    if op.op_kind == OpKind.CONSTANT:
        # Prefer literal value= over DiagramAPI stub for Ring/Numeric constants.
        from ..codegen.viscript import translate_viscript_statements

        lowered = translate_viscript_statements(line, {})
        if lowered and len(lowered) == 1 and "=" in lowered[0]:
            lhs, _, rhs = lowered[0].partition("=")
            tgt = lhs.strip()
            val = rhs.strip()
            return TypedIrNode(
                kind=IrNodeKind.ASSIGN,
                attrs={"target": tgt, "value": val},
                source_line=f"{tgt} = {val}",
                result_type=infer_type_from_literal(val),
            )

    if op.op_kind in (OpKind.FOR_LOOP, OpKind.WHILE_LOOP, OpKind.CASE):
        return TypedIrNode(
            kind=IrNodeKind.UNSUPPORTED_INTRINSIC,
            attrs={
                "kind": "DiagramControlFlow",
                "source_line": line,
                "structure_id": op.attrs.get("structure_id", ""),
                "structure_type": op.attrs.get("structure_type", ""),
                "args": op.attrs.get("args", ""),
            },
            source_line=line,
        )

    if op.op_kind == OpKind.CONNECT_TO:
        return TypedIrNode(IrNodeKind.RAW, attrs={"text": line}, source_line=line)

    # RingConstant with value= is lowerable — do not mark DiagramAPI.
    if line and ("RingConstant(" in line or "NumericConstant(" in line):
        from ..codegen.viscript import translate_viscript_statements

        lowered = translate_viscript_statements(line, {})
        if lowered and len(lowered) == 1 and "=" in lowered[0]:
            lhs, _, rhs = lowered[0].partition("=")
            tgt = lhs.strip()
            val = rhs.strip()
            return TypedIrNode(
                kind=IrNodeKind.ASSIGN,
                attrs={"target": tgt, "value": val},
                source_line=f"{tgt} = {val}",
                result_type=infer_type_from_literal(val),
            )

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


def _parse_poly_subvi_args(line: str) -> tuple[str, str]:
    """Args of a polymorphicSubVI call — ``inputs=[...]`` minus path/selection."""

    m = _POLY_SUBVI_CALL_RE.search(line or "")
    if not m:
        return "", ""
    return (m.group(1) or "").strip().rstrip(","), (m.group(2) or "").strip()


def _parse_subvi_args(line: str) -> tuple[str, str]:
    m = _SUBVI_CALL_RE.search(line or "")
    if not m:
        return "", ""
    args = (m.group(2) or "").strip().rstrip(",")
    index_suffix = (m.group(3) or "").strip()
    return args, index_suffix


def _is_dynamic_data_to_1d_dbl_array(
    callee_path: str,
    targets: list[str],
    args: str,
    index_suffix: str,
) -> bool:
    """Recognize Advisor's synthetic Convert-from-Dynamic-Data node.

    Numeric ``caller.vi\\N`` paths alone are not enough: require the exact
    advisor wire names and one indexed Array output observed in both the NI
    Write Binary File and Express VI Collector examples.
    """
    return (
        bool(re.search(r"\.vi[\\/]\d+$", callee_path or "", re.I))
        and targets == ["Array"]
        and args.strip() == "Dynamic_Data_Type"
        and index_suffix.strip() == "0"
    )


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
    inner = m.group(3)
    fields = _parse_named_bundle_fields(inner)
    return targets, base, fields


def _parse_named_bundle_fields(inner: str) -> dict[str, str]:
    """Parse NamedBundle field map; values may be ter_* or nested RingConstant(...)."""
    try:
        parsed = py_ast.literal_eval("{" + inner + "}")
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items()}
    except (SyntaxError, ValueError):
        pass
    return _parse_dict_fields_balanced(inner)


def _parse_dict_fields_balanced(inner: str) -> dict[str, str]:
    """Split ``"k": v, "k2": f(a,b)`` without breaking on commas inside calls/lists."""
    fields: dict[str, str] = {}
    s = inner or ""
    i = 0
    n = len(s)
    while i < n:
        while i < n and s[i] in " \t\r\n,":
            i += 1
        if i >= n:
            break
        km = re.match(r"""["']([^"']+)["']\s*:\s*""", s[i:])
        if not km:
            break
        key = km.group(1)
        i += km.end()
        start = i
        depth_paren = depth_brack = depth_brace = 0
        in_str: str | None = None
        while i < n:
            ch = s[i]
            if in_str:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == in_str:
                    in_str = None
                i += 1
                continue
            if ch in ("'", '"'):
                in_str = ch
                i += 1
                continue
            if ch == "(":
                depth_paren += 1
            elif ch == ")":
                depth_paren = max(0, depth_paren - 1)
            elif ch == "[":
                depth_brack += 1
            elif ch == "]":
                depth_brack = max(0, depth_brack - 1)
            elif ch == "{":
                depth_brace += 1
            elif ch == "}":
                depth_brace = max(0, depth_brace - 1)
            elif (
                ch == ","
                and depth_paren == 0
                and depth_brack == 0
                and depth_brace == 0
            ):
                break
            i += 1
        fields[key] = s[start:i].strip()
    return fields


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
