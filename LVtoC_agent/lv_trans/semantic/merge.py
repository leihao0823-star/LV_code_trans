"""Merge semantic document into Typed IR → Enhanced Typed IR."""

from __future__ import annotations

import re

from ..ir.nodes import IrModule, IrNodeKind, TypedIrNode
from .document import SemanticDocument
from .rule_frontend import SemanticBinding

SEMANTIC_ALGORITHM_KINDS = {
    "PID": IrNodeKind.CALL,
    "ParkClarke": IrNodeKind.CALL,
    "AngularFrequency": IrNodeKind.ASSIGN,
    "LookupTable": IrNodeKind.CALL,
    "StateTransition": IrNodeKind.CASE,
}


def apply_semantic_to_ir(module: IrModule, semantic: SemanticDocument) -> IrModule:
    """Enhanced Typed IR: attach semantic_name / description / confidence to nodes."""
    binding_map = {b.id: b for b in semantic.bindings}
    alias_map = {b.semantic_name: b for b in semantic.bindings if b.semantic_name}

    if semantic.vi_mode and semantic.confidence >= 0.7:
        module.mode = semantic.vi_mode

    module.semantic_version = semantic.semantic_version
    module.domain_terms = semantic.domain_terms
    module.semantic_confidence = semantic.confidence
    module.semantic_bindings = list(semantic.bindings)

    new_body: list[TypedIrNode] = []
    for node in module.body:
        enriched = _enrich_node(node, binding_map, alias_map)
        new_body.append(enriched)
    module.body = new_body
    return module


def _enrich_node(
    node: TypedIrNode,
    binding_map: dict[str, SemanticBinding],
    alias_map: dict[str, SemanticBinding],
) -> TypedIrNode:
    if node.kind == IrNodeKind.ASSIGN:
        tgt = node.attrs.get("target", "")
        val = node.attrs.get("value", "")
        for ter_id, binding in binding_map.items():
            if ter_id == tgt:
                node.semantic_name = binding.semantic_name
                node.description = binding.description
                node.confidence = binding.confidence
                if binding.algorithm:
                    node.algorithm = binding.algorithm
                break
        for lit_id, binding in binding_map.items():
            if lit_id == val and binding.constant_value:
                node.description = binding.description
                node.confidence = binding.confidence
                cv = binding.constant_value.replace(" ", "")
                if cv.replace(".", "").isidentifier():
                    node.attrs["semantic_constant"] = binding.constant_value
                else:
                    node.attrs["semantic_note"] = binding.constant_value
    else:
        line = node.source_line or ""
        for ter_id, binding in binding_map.items():
            if ter_id in line:
                node.semantic_name = binding.semantic_name
                node.description = binding.description
                node.confidence = binding.confidence
                if binding.algorithm:
                    node.algorithm = binding.algorithm
                break

    if node.kind == IrNodeKind.CALL:
        callee = node.attrs.get("callee", "")
        for name, binding in alias_map.items():
            if name.lower() in callee.lower():
                node.algorithm = binding.algorithm or binding.semantic_name
                node.semantic_name = binding.semantic_name
                node.confidence = binding.confidence

    node.children = [_enrich_node(c, binding_map, alias_map) for c in node.children]
    return node
