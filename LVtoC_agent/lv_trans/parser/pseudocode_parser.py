"""Parse vi_advisor viscriptpy pseudo-code into VI_AST (指南 §4 步骤1.2)."""

from __future__ import annotations

import ast as py_ast
import re
from pathlib import Path

from ..ast.models import ControlNode, OpKind, OpNode, VI_AST
from ..compat.advisor_cycle import parse_advisor_graph_cycle
from ..common.polymorphic import resolve_selection
from ..ir.type_codec import panel_call_type, type_to_dict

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
_CONNECT_PANE_RE = re.compile(r"VI\.connectorPane\.connectControls\(\[([^\]]+)\]\)", re.I | re.S)
_CTL_NAME_RE = re.compile(
    r"(ctl_\w+)\s*=\s*panel\.add(?:NumericControl|Ring|Cluster|StringControl|BooleanControl|ArrayControl|WaveformData|TimeStamp|Array|Control)\(",
    re.I,
)
_IS_IND_RE = re.compile(r"is_indicator\s*=\s*(True|False)", re.I)
_LABEL_RE = re.compile(r'label\s*=\s*"([^"]*)"', re.I)
_DTYPE_RE = re.compile(r'dtype\s*=\s*"([^"]*)"', re.I)
_ASSIGN_RE = re.compile(r"^([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*=\s*(.+)$", re.S)
_ARITH_RE = re.compile(r"^[\w.\[\]]+\s*[\+\-\*/]\s*[\w.\[\]]+$")
_CMP_RE = re.compile(r"^[\w.\[\]]+\s*[<>=!]+\s*[\w.\[\]]+$")
_CONNECT_TO_RE = re.compile(r"^(.+?)\.connectTo\((.+)\)\s*$", re.I | re.S)
_TERMINAL_ASSIGN_RE = re.compile(
    r"^(?P<target>[A-Za-z_]\w*\.(?:t|ti|tis\[\d+\]|tri|End))\s*=\s*(?P<source>.+)$",
    re.I | re.S,
)
_STRUCT_DECL_RE = re.compile(
    r"^(?P<id>\w+)\s*=\s*[\w.]+\.add(?P<type>ForLoop|WhileLoop|CaseStructure)\((?P<args>.*)\)\s*$",
    re.I | re.S,
)
_NAMED_UNBUNDLE_RE = re.compile(
    r"^(?P<targets>[\w,\s]+)=\s*vicluster\.NamedUnbundle\(\s*(?P<source>[^,]+),\s*\[(?P<fields>.*)\]\s*\)(?:\[(?P<index>[^\]]*)\])?\s*$",
    re.I | re.S,
)
_NAMED_BUNDLE_RE = re.compile(
    r"^(?P<targets>[\w,\s]+)=\s*vicluster\.NamedBundle\(\s*(?P<base>[^,]+),\s*\{(?P<fields>.*)\}\s*\)\s*$",
    re.I | re.S,
)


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


def _balanced_statement(text: str) -> bool:
    """Return whether quotes/brackets are closed for one Advisor statement."""

    stack: list[str] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    in_string: str | None = None
    escaped = False
    in_comment = False
    for ch in text:
        if in_comment:
            if ch == "\n":
                in_comment = False
            continue
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_string:
                in_string = None
            continue
        if ch in ("'", '"'):
            in_string = ch
        elif ch == "#":
            # Ignore the remainder of this physical line. Brackets in Advisor
            # evidence comments must not force unrelated statements to merge.
            in_comment = True
        elif ch in "([{":
            stack.append(ch)
        elif ch in ")]}" and stack and stack[-1] == pairs[ch]:
            stack.pop()
    return in_string is None and not stack and not text.rstrip().endswith("\\")


def _iter_statements(body: str):
    """Yield ``(compact_source, indent)`` while preserving multiline calls."""

    pending: list[str] = []
    indent = 0
    for raw_line in body.splitlines():
        if not pending and (not raw_line.strip() or raw_line.lstrip().startswith("#")):
            continue
        if not pending:
            expanded = raw_line.expandtabs(4)
            indent = (len(expanded) - len(expanded.lstrip(" "))) // 4
        pending.append(raw_line.strip())
        joined = "\n".join(pending)
        if _balanced_statement(joined):
            yield " ".join(part.strip() for part in pending).strip(), indent
            pending = []
    if pending:
        yield " ".join(part.strip() for part in pending).strip(), indent


def _matching_paren(text: str, open_index: int) -> int | None:
    depth = 0
    in_string: str | None = None
    escaped = False
    for index in range(open_index, len(text)):
        ch = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_string:
                in_string = None
            continue
        if ch in ("'", '"'):
            in_string = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return index
    return None


def _split_args(args: str) -> list[str]:
    from ..lowering.rules.subvi import split_top_level_args

    return split_top_level_args(args)


def _parse_fields(fields_raw: str) -> list[str]:
    try:
        value = py_ast.literal_eval(f"[{fields_raw}]")
        return [str(item) for item in value]
    except (SyntaxError, ValueError):
        return [item.strip().strip("\"'") for item in _split_args(fields_raw) if item.strip()]


def _assigned_targets(line: str) -> list[str]:
    match = _ASSIGN_RE.match(line)
    if not match:
        return []
    return [item.strip() for item in match.group(1).split(",") if item.strip()]


def _call_args(line: str, marker: str) -> tuple[list[str], str]:
    start = line.find(marker)
    if start < 0:
        return [], ""
    open_index = line.find("(", start)
    close_index = _matching_paren(line, open_index)
    if open_index < 0 or close_index is None:
        return [], ""
    raw = line[open_index + 1 : close_index].strip()
    return _split_args(raw), line[close_index + 1 :].strip()


class PseudocodeParser:
    """Evidence-preserving Advisor parser with structured attrs for known syntax."""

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

        for source, indent in _iter_statements(body):
            if self._try_parse_control(source, ast):
                continue
            if self._try_parse_connector_pane(source, ast):
                continue
            op = self._parse_operation(source, base_path=base_path)
            if op is not None:
                op.attrs["indent"] = indent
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
        metadata = {}
        try:
            statement = py_ast.parse(line.strip()).body[0]
            if isinstance(statement, py_ast.Assign) and isinstance(statement.value, py_ast.Call):
                metadata["type_details"] = type_to_dict(panel_call_type(statement.value))
                for keyword in statement.value.keywords:
                    if keyword.arg == "data":
                        try:
                            metadata["default"] = py_ast.literal_eval(keyword.value)
                        except (ValueError, TypeError):
                            pass
        except (SyntaxError, ValueError):
            pass
        ctl = ControlNode(
            ctl_name=m.group(1),
            is_indicator=ind.group(1).lower() == "true",
            label=lab.group(1),
            control_type=ctl_type,
            dtype=dtype_m.group(1) if dtype_m else "",
            attrs=metadata,
        )
        (ast.output_controls if ctl.is_indicator else ast.input_controls).append(ctl)
        return True

    def _try_parse_connector_pane(self, line: str, ast: VI_AST) -> bool:
        m = _CONNECT_PANE_RE.search(line)
        if not m:
            return False
        ast.connector_pane_order = [
            item.strip().rstrip(",") for item in _split_args(m.group(1)) if item.strip()
        ]
        return True

    def _parse_operation(self, line: str, *, base_path: str = "") -> OpNode | None:
        if re.match(r"^def\s+[A-Za-z_]\w*\s*\(", line):
            return OpNode(op_kind=OpKind.SCAFFOLD, source_line=line)
        if line.startswith("from viscriptpy") or line.startswith("VI=") or line.startswith("VI."):
            return OpNode(op_kind=OpKind.SCAFFOLD, source_line=line)
        if "main_diagram=" in line or line.startswith("panel="):
            return OpNode(op_kind=OpKind.SCAFFOLD, source_line=line)

        terminal_assignment = _TERMINAL_ASSIGN_RE.match(line)
        if terminal_assignment:
            source = terminal_assignment.group("source").strip()
            target = terminal_assignment.group("target").strip()
            return OpNode(
                op_kind=OpKind.CONNECT_TO,
                source_line=line,
                result_vars=[source],
                inputs=[target],
                attrs={"source": source, "target": target, "connection_kind": "terminal_assign"},
            )

        m = _CONNECT_TO_RE.match(line)
        if m:
            source = m.group(1).strip()
            target = m.group(2).strip()
            return OpNode(
                op_kind=OpKind.CONNECT_TO,
                source_line=line,
                result_vars=[source],
                inputs=[target],
                attrs={"source": source, "target": target, "connection_kind": "connect_to"},
            )

        if "vibridge.subvi" in line.lower():
            lhs, separator, rhs = line.partition("=")
            targets = [item.strip() for item in lhs.split(",") if item.strip()] if separator else []
            m = _SUBVI_RE.search(line)
            callee_path = ""
            args = ""
            index_suffix = ""
            if m:
                callee_path = m.group("path")
                if m.group("base") and base_path:
                    separator_path = "\\" if re.match(r"^[A-Za-z]:", base_path) else "/"
                    callee_path = base_path.rstrip("\\/") + separator_path + callee_path.lstrip("\\/")
                open_index = line.rfind("(", 0, m.start("path"))
                close_index = _matching_paren(line, open_index)
                if close_index is not None:
                    args = line[m.end() : close_index].strip().lstrip(",").strip()
                    suffix = line[close_index + 1 :].strip()
                    if suffix.startswith("[") and suffix.endswith("]"):
                        index_suffix = suffix[1:-1].strip()
            inputs = _split_args(args)
            return OpNode(
                op_kind=OpKind.SUBVI_CALL,
                source_line=line,
                result_vars=targets,
                inputs=inputs,
                attrs={
                    "callee_path": callee_path,
                    "call_expr": rhs.strip(),
                    "args": args,
                    "index_suffix": index_suffix,
                },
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

        m = _NAMED_UNBUNDLE_RE.match(line)
        if m:
            targets = [item.strip() for item in m.group("targets").split(",") if item.strip()]
            source = m.group("source").strip()
            fields = _parse_fields(m.group("fields"))
            return OpNode(
                op_kind=OpKind.NAMED_UNBUNDLE,
                source_line=line,
                result_vars=targets,
                inputs=[source],
                attrs={"source": source, "fields": fields, "index_suffix": (m.group("index") or "").strip()},
            )

        m = _NAMED_BUNDLE_RE.match(line)
        if m:
            from ..ir.bundle_parse import parse_bundle_fields

            targets = [item.strip() for item in m.group("targets").split(",") if item.strip()]
            base = m.group("base").strip()
            fields = parse_bundle_fields(m.group("fields"))
            return OpNode(
                op_kind=OpKind.NAMED_BUNDLE,
                source_line=line,
                result_vars=targets,
                inputs=[base, *fields.values()],
                attrs={"base": base, "fields": fields},
            )

        structure = _STRUCT_DECL_RE.match(line)
        if structure:
            struct_type = structure.group("type").lower()
            kind = {
                "forloop": OpKind.FOR_LOOP,
                "whileloop": OpKind.WHILE_LOOP,
                "casestructure": OpKind.CASE,
            }[struct_type]
            target = structure.group("id")
            args = structure.group("args").strip()
            return OpNode(
                op_kind=kind,
                source_line=line,
                result_vars=[target],
                inputs=_split_args(args),
                attrs={
                    "structure_id": target,
                    "structure_type": structure.group("type"),
                    "args": args,
                    "expr": line.partition("=")[2].strip(),
                },
            )

        call_kinds = (
            ("viarray.index_array", OpKind.INDEX_ARRAY),
            ("viarray.build_array", OpKind.BUILD_ARRAY),
            ("viarray.stack_array", OpKind.BUILD_ARRAY),
            ("vilogic.Select", OpKind.SELECT),
        )
        for marker, kind in call_kinds:
            if marker in line:
                args, suffix = _call_args(line, marker)
                return OpNode(
                    op_kind=kind,
                    source_line=line,
                    result_vars=_assigned_targets(line),
                    inputs=args,
                    attrs={"args": args, "index_suffix": suffix.strip("[]")},
                )
        if ".astype(" in line:
            targets = _assigned_targets(line)
            expression = line.partition("=")[2].strip() if "=" in line else line
            return OpNode(
                op_kind=OpKind.TYPE_CAST,
                source_line=line,
                result_vars=targets,
                inputs=[expression.split(".astype(", 1)[0].strip()],
                attrs={"expr": expression},
            )
        if "Constant(" in line or "RingConstant(" in line:
            targets = _assigned_targets(line)
            return OpNode(
                op_kind=OpKind.CONSTANT,
                source_line=line,
                result_vars=targets,
                attrs={"expr": line.partition("=")[2].strip() if "=" in line else line},
            )

        m = _ASSIGN_RE.match(line)
        if m:
            targets = [item.strip() for item in m.group(1).split(",") if item.strip()]
            expr = m.group(2).strip()
            kind = OpKind.ASSIGN
            if _ARITH_RE.match(expr):
                kind = OpKind.ARITHMETIC
            elif _CMP_RE.match(expr):
                kind = OpKind.COMPARISON
            return OpNode(
                op_kind=kind,
                source_line=line,
                result_vars=targets,
                attrs={"expr": expr},
            )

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


# Native identities bound before consumers may replace their local aliases.
_PURE_PARSE_METHODS = tuple(vars(PseudocodeParser).items())
_PURE_PARSE_HELPERS = tuple((name, value) for name, value in list(globals().items())
                            if callable(value) or isinstance(value, type(_SUBVI_RE)))

_PURE_PARSE_CLASS = PseudocodeParser


from ..common.native_snapshot import capture_native_namespace as _capture_producer_records

_PRODUCER_RECORDS_NATIVE = _capture_producer_records({
    "__name__": __name__,
    "PseudocodeParser": PseudocodeParser,
})
_PRODUCER_RECORDS_NATIVE = (globals(),) + _PRODUCER_RECORDS_NATIVE[1:]

_PURE_FACT_NATIVE = _capture_producer_records(globals())
