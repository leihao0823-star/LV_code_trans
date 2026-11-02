"""结构折叠 pass：扁平 IR body → 带 children 的 FOR/WHILE/CASE 节点。

依据《docs/C后端结构降低设计.md》步骤1。纯新增、可选调用：
现有 python/C 代码生成路径不受影响，直到显式接入。

折叠依赖节点 attrs["indent"]（builder._parse_body 记录）；
缺失 indent 的节点区域安全跳过（原样保留），绝不猜测嵌套。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .nodes import IrNodeKind, TypedIrNode

_DECL_RE = re.compile(
    r"^(\w+)\s*=\s*[\w.]+\.add(ForLoop|WhileLoop|CaseStructure)\((.*)\)\s*$"
)
_WITH_RE = re.compile(r"^with\s+(\w+)\.diagrams?(?:\[(\d+)\])?\s+as\s+\w+\s*:\s*$")
_N_KW_RE = re.compile(r"\bN\s*=\s*([^,)]+)")
_CONDITION_KW_RE = re.compile(r"\b(?:condition|continue_while)\s*=\s*([^,)]+)", re.I)
_STOP_IF_TRUE_RE = re.compile(r"^(\w+)\.StopIfTrue\s*=\s*(True|False)\s*$", re.I)
_END_CONNECT_RE = re.compile(r"^(.+?)\.connectTo\((\w+)\.End\)\s*$", re.I)
_SELECTOR_RE = re.compile(r"selector\s*=\s*([^,)]+)")
_FRAMES_RE = re.compile(r"FrameNames\s*=\s*\[([^\]]*)\]")

_KIND_MAP = {
    "ForLoop": IrNodeKind.FOR,
    "WhileLoop": IrNodeKind.WHILE,
    "CaseStructure": IrNodeKind.CASE,
}


@dataclass
class _Decl:
    struct_id: str
    struct_type: str  # ForLoop | WhileLoop | CaseStructure
    args: str
    node_index: int
    used: bool = False
    branches: list[TypedIrNode] = field(default_factory=list)
    stop_if_true: bool | None = None
    end_source: str = ""


def _node_text(node: TypedIrNode) -> str:
    return str(node.attrs.get("text") or node.source_line or "").strip()


def _decl_of(node: TypedIrNode) -> _Decl | None:
    """声明行可能是 ASSIGN（builder路径）或 unsupported_intrinsic（ast_builder路径）。"""
    if node.kind == IrNodeKind.ASSIGN:
        text = f"{node.attrs.get('target', '')}={node.attrs.get('value', '')}"
    else:
        text = _node_text(node)
    m = _DECL_RE.match(text)
    if m is None:
        return None
    return _Decl(struct_id=m.group(1), struct_type=m.group(2), args=m.group(3), node_index=-1)


def _indent(node: TypedIrNode) -> int | None:
    v = node.attrs.get("indent")
    return int(v) if isinstance(v, (int, float)) else None


def fold_structures(body: list[TypedIrNode]) -> list[TypedIrNode]:
    """折叠一层（递归处理子块）。无结构或缺 indent 时返回等价列表。"""
    decls: dict[str, _Decl] = {}
    for i, node in enumerate(body):
        d = _decl_of(node)
        if d is not None:
            d.node_index = i
            decls[d.struct_id] = d

    for node in body:
        stop_mode = _STOP_IF_TRUE_RE.match(_node_text(node))
        if stop_mode and stop_mode.group(1) in decls:
            decls[stop_mode.group(1)].stop_if_true = stop_mode.group(2).lower() == "true"

    if not decls:
        return list(body)

    out: list[TypedIrNode] = []
    consumed: set[int] = set()
    i = 0
    while i < len(body):
        if i in consumed:
            i += 1
            continue
        node = body[i]
        m = _WITH_RE.match(_node_text(node)) if node.kind == IrNodeKind.RAW else None
        decl = decls.get(m.group(1)) if m else None
        opener_indent = _indent(node)
        if m is None or decl is None or opener_indent is None:
            out.append(node)
            i += 1
            continue

        # 收集 with 块的子节点（indent 更深的连续区段）
        j = i + 1
        children: list[TypedIrNode] = []
        valid = True
        while j < len(body):
            child_indent = _indent(body[j])
            if child_indent is None:
                valid = False  # 嵌套信息缺失，放弃折叠该块
                break
            if child_indent <= opener_indent:
                break
            children.append(body[j])
            j += 1
        if not valid:
            out.append(node)
            i += 1
            continue

        if decl.struct_type == "WhileLoop":
            body_children: list[TypedIrNode] = []
            for child in children:
                end_connect = _END_CONNECT_RE.match(_node_text(child))
                if end_connect and end_connect.group(2) == decl.struct_id:
                    decl.end_source = end_connect.group(1).strip()
                    continue
                body_children.append(child)
            children = body_children

        folded_children = fold_structures(children)
        branch_idx = int(m.group(2)) if m.group(2) is not None else None
        frames = _parse_frames(decl.args)
        frame_name = (
            frames[branch_idx] if branch_idx is not None and branch_idx < len(frames) else None
        )
        branch = TypedIrNode(
            _KIND_MAP[decl.struct_type],
            attrs={
                "role": "branch",
                "struct_id": decl.struct_id,
                "branch": branch_idx,
                "frame": frame_name,
                "indent": opener_indent,
            },
            children=folded_children,
            source_line=node.source_line or node.attrs.get("text"),
        )
        first_branch = not decl.used
        decl.branches.append(branch)
        decl.used = True
        if first_branch:
            # Keep the structure at the first ``with`` location, after wiring
            # declarations such as addInput / shift-register init / output-list
            # initialization.  Replacing the declaration in place put the loop
            # before those prerequisites (use-before-init in both backends).
            out.append(TypedIrNode(
                IrNodeKind.COMMENT,
                attrs={"role": "structure_marker", "struct_id": decl.struct_id},
                source_line=node.source_line or node.attrs.get("text"),
            ))
        consumed.update(range(i, j))
        i = j

    # 第二遍：声明节点替换为折叠后的结构节点（分支挂在 children）
    result: list[TypedIrNode] = []
    for node in out:
        d = _decl_of(node)
        if d is not None and decls.get(d.struct_id, d).used:
            # Declaration is replaced by the marker at the first with-block,
            # so intervening structure wiring remains before the executable block.
            continue
        if node.attrs.get("role") == "structure_marker":
            decl = decls[str(node.attrs.get("struct_id", ""))]
            attrs: dict = {
                "role": "structure",
                "struct_id": decl.struct_id,
                "struct_type": decl.struct_type,
                "indent": _indent(node) or 0,
            }
            if decl.struct_type in ("ForLoop", "WhileLoop"):
                nm = _N_KW_RE.search(decl.args)
                attrs["count"] = (nm.group(1).strip() if nm else "None")
                if decl.struct_type == "WhileLoop":
                    condition = _CONDITION_KW_RE.search(decl.args)
                    if condition:
                        attrs["condition"] = condition.group(1).strip()
                        attrs["condition_source"] = "declaration"
                    elif decl.end_source:
                        # LabVIEW defaults to Stop if True, while Python/C loop
                        # conditions mean Continue while True.
                        stop_if_true = decl.stop_if_true is not False
                        attrs["condition"] = (
                            f"not ({decl.end_source})" if stop_if_true else decl.end_source
                        )
                        attrs["condition_source"] = "end_terminal"
                        attrs["stop_if_true"] = stop_if_true
                    else:
                        attrs["condition"] = ""
            else:
                sm = _SELECTOR_RE.search(decl.args)
                attrs["selector"] = sm.group(1).strip() if sm else ""
                attrs["frames"] = _parse_frames(decl.args)
            result.append(TypedIrNode(
                _KIND_MAP[decl.struct_type],
                attrs=attrs,
                children=list(decl.branches),
                source_line=body[decl.node_index].source_line,
            ))
        else:
            result.append(node)
    return result


def _parse_frames(args: str) -> list[str]:
    m = _FRAMES_RE.search(args)
    if m is None:
        return []
    # 引号感知切分：只在引号外的逗号处分帧，保留引号内的多值列表
    # （如 " -1, 1, 3 " 是一个帧，而非三个）。此前按所有逗号切会打散多值帧。
    content = m.group(1)
    frames: list[str] = []
    buf: list[str] = []
    in_quote = False
    for ch in content:
        if ch == '"':
            in_quote = not in_quote
            buf.append(ch)
        elif ch == "," and not in_quote:
            frames.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        frames.append("".join(buf))
    return [f.strip().strip("\"'") for f in frames if f.strip()]


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
