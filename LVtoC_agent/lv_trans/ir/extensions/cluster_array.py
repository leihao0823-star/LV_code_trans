"""Cluster / Array type hints for IR and codegen (P1)."""

from __future__ import annotations

import re

from ..nodes import IrModule, IrNodeKind, TypedIrNode
from ..types import LvType, LvTypeKind


def enrich_cluster_array_nodes(module: IrModule) -> IrModule:
    """Tag IR nodes that look like cluster/array operations."""
    for node in module.body:
        _tag_node(node)
    for term in module.terminals:
        if term.lv_type.kind == LvTypeKind.CLUSTER:
            term.lv_type.fields = term.lv_type.fields or []
        if term.lv_type.kind == LvTypeKind.ARRAY and not term.lv_type.element_type:
            term.lv_type.element_type = LvType(kind=LvTypeKind.UNKNOWN)
    return module


def _tag_node(node: TypedIrNode) -> None:
    line = node.source_line or ""
    # Match viscript cluster APIs only — bare identifier ``cluster=...`` is NOT a bundle.
    if re.search(r"vicluster\.NamedBundle\b|NamedBundle\s*\(", line, re.I):
        node.kind = IrNodeKind.CLUSTER_BUILD
        node.attrs["codegen_hint"] = "dataclass"  # python / struct in C
    elif re.search(r"vicluster\.NamedUnbundle\b|NamedUnbundle\s*\(", line, re.I):
        node.kind = IrNodeKind.CLUSTER_UNBUNDLE
    elif re.search(r"viarray\.build_array\b|build\s*array\b|array\s*constant", line, re.I):
        node.kind = IrNodeKind.ARRAY_BUILD
        node.attrs["codegen_hint"] = "list"  # vector in C
    elif re.search(r"viarray\.index_array\b|index\s*array\b|array\s*subset|auto\s*index", line, re.I):
        node.kind = IrNodeKind.ARRAY_INDEX


from ...common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
