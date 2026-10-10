"""Build Typed LV IR from pseudo-code."""

from __future__ import annotations

import re
from pathlib import Path

from ..graph.interface_parser import parse_interface
from ..types.type_system import infer_type_from_literal
from ..types.vi_mode import detect_vi_mode
from .control_flow_pass import canonicalize_module_control_flow
from .nodes import IrModule, IrNodeKind, TypedIrNode
from .types import LvType, LvTypeKind, Terminal, TerminalDirection


def build_ir(
    vi_path: Path,
    pseudo: str,
    subvi_info: str,
    *,
    scc_strategy: str = "none",
) -> IrModule:
    """Pseudo + interface → Typed IrModule. Dependencies come from call_graph, not here."""
    iface = parse_interface(subvi_info)
    mode = detect_vi_mode(vi_path, pseudo, subvi_info)

    body, pseudo_params = _parse_body(pseudo)
  # Prefer connector pane from subvi_info; pseudo def params drive codegen signature.
    terminals = iface.terminals
    if not terminals and pseudo_params and iface.declaration_status not in ("declared", "failed"):
        terminals = [
            Terminal(name=p, direction=TerminalDirection.INPUT, lv_type=LvType(kind=LvTypeKind.UNKNOWN))
            for p in pseudo_params
        ]

    module = IrModule(
        vi_path=str(vi_path.resolve()),
        vi_name=vi_path.stem,
        mode=mode.value,
        terminals=terminals,
        callees=[],
        body=body,
        pseudo_params=pseudo_params if iface.declaration_status not in ("declared", "failed") else [],
        scc_strategy=scc_strategy,
        ir_version=5,
        interface_status=iface.declaration_status,
        interface_diagnostics=list(iface.diagnostics),
        output_slots=dict(iface.output_slots),
    )
    return canonicalize_module_control_flow(module)


def _parse_body(pseudo: str) -> tuple[list[TypedIrNode], list[str]]:
    """Line-scan pseudo into IR nodes + def() param names (opaque / no AST)."""
    nodes: list[TypedIrNode] = []
    pseudo_params: list[str] = []
    if not pseudo:
        return nodes, pseudo_params
    for line in pseudo.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if not pseudo_params:
            m = re.match(r"def\s+\w+\s*\(([^)]*)\)", s)
            if m:
                pseudo_params = [
                    p.strip().split("=")[0].strip()
                    for p in m.group(1).split(",")
                    if p.strip()
                ]
                continue
        node = _line_to_node(s)
        if node:
            # 保留缩进层级（4空格=1级），C等花括号语言重建块结构时必需
            raw = line.expandtabs(4)
            node.attrs["indent"] = (len(raw) - len(raw.lstrip(" "))) // 4
            nodes.append(node)
    return nodes, pseudo_params


def _line_to_node(line: str) -> TypedIrNode | None:
    """Heuristic classify one pseudo line; unknown → RAW (opaque until a pass lowers it)."""
    if re.match(r"def\s+", line):
        return TypedIrNode(IrNodeKind.FUNCTION, attrs={"signature": line}, source_line=line)

    if line.startswith("return "):
        val = line[7:].strip()
        return TypedIrNode(
            IrNodeKind.RETURN,
            attrs={"value": val},
            source_line=line,
            result_type=infer_type_from_literal(val),
        )

    if re.match(r"(if|while|for)\s+", line):
        kind = IrNodeKind.IF if line.startswith("if") else IrNodeKind.WHILE if line.startswith("while") else IrNodeKind.FOR
        return TypedIrNode(kind, attrs={"header": line}, source_line=line)

    if "shift" in line.lower() and "register" in line.lower():
        return TypedIrNode(
            IrNodeKind.SHIFT_REGISTER,
            attrs={"raw": line, "state_key": "sr"},
            source_line=line,
            result_type=LvType(kind=infer_type_from_literal("0").kind),
        )

    if "feedback" in line.lower() or "delay" in line.lower():
        kind = IrNodeKind.FEEDBACK if "feedback" in line.lower() else IrNodeKind.DELAY
        return TypedIrNode(kind, attrs={"raw": line, "state_key": "fb"}, source_line=line)

    m = re.match(r"([A-Za-z_][\w\s]*)\s*\((.*)\)\s*$", line)
    if m and "=" not in line.split("(")[0]:
        return TypedIrNode(
            IrNodeKind.CALL,
            attrs={"callee": m.group(1).strip(), "args": m.group(2).strip()},
            source_line=line,
        )

    if "=" in line and not any(op in line for op in ("==", "!=", "<=", ">=")):
        lhs, rhs = line.split("=", 1)
        lhs, rhs = lhs.strip(), rhs.strip()
        return TypedIrNode(
            IrNodeKind.ASSIGN,
            attrs={"target": lhs, "value": rhs},
            source_line=line,
            result_type=infer_type_from_literal(rhs),
            operand_types={"rhs": infer_type_from_literal(rhs)},
        )

    return TypedIrNode(IrNodeKind.RAW, attrs={"text": line}, source_line=line)
