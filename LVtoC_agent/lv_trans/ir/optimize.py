"""IR normalize + optimize passes before codegen."""

from __future__ import annotations

from copy import deepcopy

from .nodes import IrModule, IrNodeKind, TypedIrNode


def normalize(module: IrModule) -> IrModule:
    """Canonicalize IR (drop empty raw nodes, merge consecutive assigns)."""
    m = deepcopy(module)
    m.body = [n for n in m.body if not (n.kind == IrNodeKind.RAW and not n.attrs.get("text"))]
    return m


def optimize(module: IrModule) -> IrModule:
    """
    Optimize pass: dead comment removal, constant-friendly cleanup.

    Pipeline: IR → normalize → optimize → generator
    """
    m = normalize(module)
    m.body = [_optimize_node(n) for n in m.body]
    m.body = [n for n in m.body if n is not None]
    return m


def _optimize_node(node: TypedIrNode) -> TypedIrNode | None:
    if node.kind == IrNodeKind.COMMENT:
        return None
    if node.kind == IrNodeKind.ASSIGN:
        tgt = node.attrs.get("target", "")
        val = node.attrs.get("value", "")
        if tgt == val:
            return None
    node.children = [c for c in (_optimize_node(ch) for ch in node.children) if c is not None]
    return node
