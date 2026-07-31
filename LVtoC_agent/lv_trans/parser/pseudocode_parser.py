"""Parse vi_advisor viscriptpy pseudo-code into VI_AST (指南 §4 步骤1.2)."""

from __future__ import annotations

import re
from pathlib import Path

from ..ast.models import ControlNode, OpKind, OpNode, VI_AST
from ..compat.advisor_cycle import parse_advisor_graph_cycle
from ..common.polymorphic import resolve_selection

_SUBVI_RE = re.compile(
    r"vibridge\.subvi\(\s*(?P<base>BASE_PATH\s*\+\s*)?r?[\"'](?P<path>[^\"']+)[\"']",
    re.I,
)
_POLY_SUBVI_RE = re.compile(
    r"vibridge\.polymorphicSubVI\(\s*(?P<base>BASE_PATH\s*\+\s*)?r?[\"'](?P<path>[^\"']+)[\"']"
    r"(?:[^)]*?selection\s*=\s*(?P<selection>\d+))?",
    re.I,
)
_BASE_PATH_RE = re.compile(r"#BASE_PATH:\s*([^\r\n]+)", re.I)
_CONNECT_PANE_RE = re.compile(r"VI\.connectorPane\.connectControls\(\[([^\]]+)\]\)", re.I)
_CTL_NAME_RE = re.compile(
    r"(ctl_\w+)=panel\.add(?:NumericControl|Ring|Cluster|StringControl|BooleanControl|ArrayControl|Array|Control)\(",
    re.I,
)
_IS_IND_RE = re.compile(r"is_indicator=(True|False)", re.I)
_LABEL_RE = re.compile(r'label="([^"]*)"', re.I)
_DTYPE_RE = re.compile(r'dtype="([^"]*)"', re.I)
_ASSIGN_RE = re.compile(r"^([\w,\s]+)\s*=\s*(.+)$")
_ARITH_RE = re.compile(r"^[\w.]+\s*[\+\-\*/]\s*[\w.]+$")
_CMP_RE = re.compile(r"^[\w.]+\s*[<>=!]+\s*[\w.]+$")
_CONNECT_TO_RE = re.compile(r"^(\w+)\.connectTo\(([\w.]+)\)$")


def strip_diagram_footer(pseudo: str) -> str:
    """Remove trailing diagram image metadata (指南 §2.2)."""
    lines = pseudo.splitlines()
    while lines:
        s = lines[-1].strip()
        if s.startswith("#diagram image path") or s.startswith("#image size"):
            lines.pop()
        else:
            break
    return "\n".join(lines)


class PseudocodeParser:
    """Regex-based Parser (Phase 1); lexer/parser deferred to Phase 4."""

    def parse(self, vi_path: str | Path, pseudo: str) -> VI_AST:
        vi_path = Path(vi_path)
        body = strip_diagram_footer(pseudo or "")
        base_match = _BASE_PATH_RE.search(body)
        base_path = base_match.group(1).strip() if base_match else ""
        ast = VI_AST(vi_path=str(vi_path.resolve()), vi_name=vi_path.stem)

        graph_cycle = parse_advisor_graph_cycle(body)
        if graph_cycle is not None:
            ast.operations.append(
                OpNode(
                    op_kind=OpKind.ADVISOR_GRAPH_CYCLE,
                    source_line=graph_cycle.raw,
                    attrs={
                        "nodes": list(graph_cycle.nodes),
                        "detail": graph_cycle.detail,
                    },
                )
            )
            return ast

        for line in body.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if self._try_parse_control(s, ast):
                continue
            if self._try_parse_connector_pane(s, ast):
                continue
            op = self._parse_operation(s, base_path=base_path)
            if op is not None:
                # 保留缩进层级（4空格=1级）：C 等花括号后端重建块结构必需，
                # 经 _op_to_ir_node 透传到 IR（builder.py 路径已有同规则）
                raw = line.expandtabs(4)
                op.attrs["indent"] = (len(raw) - len(raw.lstrip(" "))) // 4
                ast.operations.append(op)

        ast.subvi_dependencies = self._collect_subvi_deps(ast)
        return ast

    def _try_parse_control(self, line: str, ast: VI_AST) -> bool:
        m = _CTL_NAME_RE.search(line)
        if not m:
            return False
        ind = _IS_IND_RE.search(line)
        lab = _LABEL_RE.search(line)
        if not ind or not lab:
            return False
        ctl_type = "Numeric"
        if ".addRing(" in line:
            ctl_type = "Ring"
        elif ".addCluster(" in line:
            ctl_type = "Cluster"
        elif ".addStringControl(" in line or (
            ".addControl(" in line and "string" in line.lower()
        ):
            ctl_type = "String"
        elif ".addBooleanControl(" in line or (
            ".addControl(" in line and "boolean" in line.lower()
        ):
            ctl_type = "Boolean"
        elif ".addArrayControl(" in line or ".addArray(" in line:
            ctl_type = "Array"
        dtype_m = _DTYPE_RE.search(line)
        ctl = ControlNode(
            ctl_name=m.group(1),
            is_indicator=ind.group(1).lower() == "true",
            label=lab.group(1),
            control_type=ctl_type,
            dtype=dtype_m.group(1) if dtype_m else "",
        )
        (ast.output_controls if ctl.is_indicator else ast.input_controls).append(ctl)
        return True

    def _try_parse_connector_pane(self, line: str, ast: VI_AST) -> bool:
        m = _CONNECT_PANE_RE.search(line)
        if not m:
            return False
        ast.connector_pane_order = [
            x.strip().rstrip(",") for x in m.group(1).split(",") if x.strip()
        ]
        return True

    def _parse_operation(self, line: str, *, base_path: str = "") -> OpNode | None:
        if line.startswith("from viscriptpy") or line.startswith("VI=") or line.startswith("VI."):
            return OpNode(op_kind=OpKind.SCAFFOLD, source_line=line)
        if "main_diagram=" in line or line.startswith("panel="):
            return OpNode(op_kind=OpKind.SCAFFOLD, source_line=line)

        m = _CONNECT_TO_RE.match(line)
        if m:
            return OpNode(
                op_kind=OpKind.CONNECT_TO,
                source_line=line,
                result_vars=[m.group(1)],
                inputs=[m.group(2)],
            )

        if "vibridge.subvi" in line.lower():
            lhs, _, rhs = line.partition("=")
            targets = [t.strip() for t in lhs.split(",") if t.strip()] if "=" in line else []
            m = _SUBVI_RE.search(line)
            callee_path = ""
            if m:
                callee_path = m.group("path")
                if m.group("base") and base_path:
                    separator = "\\" if re.match(r"^[A-Za-z]:", base_path) else "/"
                    callee_path = base_path.rstrip("\\/") + separator + callee_path.lstrip("\\/")
            return OpNode(
                op_kind=OpKind.SUBVI_CALL,
                source_line=line,
                result_vars=targets,
                attrs={"callee_path": callee_path, "call_expr": rhs.strip()},
            )

        # Must precede _ASSIGN_RE: the line is a plain assignment syntactically,
        # and "vibridge.polymorphicsubvi" does not contain "vibridge.subvi".
        if "vibridge.polymorphicsubvi" in line.lower():
            lhs, _, rhs = line.partition("=")
            targets = [t.strip() for t in lhs.split(",") if t.strip()] if "=" in line else []
            m = _POLY_SUBVI_RE.search(line)
            callee_path = ""
            selection: int | None = None
            if m:
                callee_path = m.group("path")
                if m.group("base") and base_path:
                    separator = "\\" if re.match(r"^[A-Za-z]:", base_path) else "/"
                    callee_path = base_path.rstrip("\\/") + separator + callee_path.lstrip("\\/")
                raw_selection = m.group("selection")
                if raw_selection is not None:
                    selection = int(raw_selection)
            instance_path = resolve_selection(callee_path, selection) if callee_path else ""
            return OpNode(
                op_kind=OpKind.POLYMORPHIC_SUBVI_CALL,
                source_line=line,
                result_vars=targets,
                attrs={
                    "callee_path": callee_path,
                    "selection": selection,
                    "instance_path": instance_path,
                    "call_expr": rhs.strip(),
                },
            )

        if "vicluster.NamedUnbundle" in line:
            return OpNode(op_kind=OpKind.NAMED_UNBUNDLE, source_line=line)
        if "vicluster.NamedBundle" in line:
            return OpNode(op_kind=OpKind.NAMED_BUNDLE, source_line=line)
        if "viarray.index_array" in line:
            return OpNode(op_kind=OpKind.INDEX_ARRAY, source_line=line)
        if "viarray.build_array" in line or "viarray.stack_array" in line:
            return OpNode(op_kind=OpKind.BUILD_ARRAY, source_line=line)
        if "vilogic.Select" in line:
            return OpNode(op_kind=OpKind.SELECT, source_line=line)
        if ".astype(" in line:
            return OpNode(op_kind=OpKind.TYPE_CAST, source_line=line)
        if "Constant(" in line or "RingConstant(" in line:
            return OpNode(op_kind=OpKind.CONSTANT, source_line=line)
        if "addForLoop" in line:
            return OpNode(op_kind=OpKind.FOR_LOOP, source_line=line)
        if "addCaseStructure" in line:
            return OpNode(op_kind=OpKind.CASE, source_line=line)

        m = _ASSIGN_RE.match(line)
        if m:
            targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
            expr = m.group(2).strip()
            kind = OpKind.ASSIGN
            if _ARITH_RE.match(expr):
                kind = OpKind.ARITHMETIC
            elif _CMP_RE.match(expr):
                kind = OpKind.COMPARISON
            return OpNode(op_kind=kind, source_line=line, result_vars=targets, attrs={"expr": expr})

        return OpNode(op_kind=OpKind.RAW, source_line=line)

    @staticmethod
    def _collect_subvi_deps(ast: VI_AST) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []

        def add(path: str) -> None:
            if path and path not in seen:
                seen.add(path)
                out.append(path)

        for op in ast.operations:
            if op.op_kind == OpKind.SUBVI_CALL:
                add(str(op.attrs.get("callee_path", "")))
            elif op.op_kind == OpKind.POLYMORPHIC_SUBVI_CALL:
                # The wrapper has no diagram to translate; the real dependency is
                # the selected instance.  Keep the wrapper too when unresolved,
                # so the edge is never silently dropped.
                instance = str(op.attrs.get("instance_path", ""))
                add(instance or str(op.attrs.get("callee_path", "")))
        return out
