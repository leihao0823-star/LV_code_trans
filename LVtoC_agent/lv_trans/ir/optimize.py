"""Conservative, copy-on-write IR normalization before codegen."""
from __future__ import annotations

from copy import deepcopy
import re

from .nodes import IrModule, IrNodeKind


def _normalize_nodes(nodes):
    result = []
    defined = set()
    for node in nodes:
        if node.kind == IrNodeKind.RAW and not str(node.attrs.get("text") or node.source_line or "").strip():
            continue
        if node.kind == IrNodeKind.ASSIGN:
            target = str(node.attrs.get("target", ""))
            value = str(node.attrs.get("value", ""))
            # Only a previously defined simple local read is known to be harmless.
            if target == value and target in defined and re.fullmatch(r"[A-Za-z_]\w*", target):
                continue
            if re.fullmatch(r"[A-Za-z_]\w*", target):
                defined.add(target)
        elif node.kind not in (IrNodeKind.COMMENT,):
            # Opaque operations might delete/mutate locals. Do not infer across them.
            defined.clear()
        node.children = _normalize_nodes(node.children)
        result.append(node)
    return result


def normalize(module: IrModule) -> IrModule:
    m = deepcopy(module)
    m.body = _normalize_nodes(m.body)
    return m


def optimize(module: IrModule) -> IrModule:
    """Preserve ordinary comments, unsupported evidence and uncertain self-reads."""
    return normalize(module)
