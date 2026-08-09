"""IR serialization and hashing."""

from __future__ import annotations

import json

from .nodes import IrModule, TypedIrNode


def module_to_dict(module: IrModule) -> dict:
    """
    Canonical IR dict for persistence and hashing.

    刻意不含 pseudo_source / pseudo_params / extraction_source / semantic_bindings：
    这些是调试或旁路元数据，变动不应触发 ir_hash stale。结构节点的 children
    属于 canonical IR，必须递归序列化并参与 stale hash。
    """
    return {
        "ir_version": module.ir_version,
        "semantic_version": module.semantic_version,
        "vi_path": module.vi_path,
        "vi_name": module.vi_name,
        "mode": module.mode,
        "scc_strategy": module.scc_strategy,
        "capability_strategy": module.capability_strategy,
        "domain_terms": module.domain_terms,
        "semantic_confidence": module.semantic_confidence,
        "terminals": [
            {
                "name": t.name,
                "direction": t.direction.value,
                "type": t.lv_type.kind.value,
                "required": t.required,
                "default": t.default,
            }
            for t in module.terminals
        ],
        "callees": module.callees,
        "body": [_node_to_dict(n) for n in module.body],
    }


def _node_to_dict(node: TypedIrNode) -> dict:
    return {
        "kind": node.kind.value,
        "attrs": node.attrs,
        "children": [_node_to_dict(child) for child in node.children],
        "source_line": node.source_line,
        "result_type": node.result_type.kind.value if node.result_type else None,
        "operand_types": {k: v.kind.value for k, v in node.operand_types.items()},
        "semantic_name": node.semantic_name,
        "description": node.description,
        "confidence": node.confidence,
        "algorithm": node.algorithm,
    }


def compute_ir_hash(module: IrModule) -> str:
    """Stable hash of ``module_to_dict`` — registry stale key for IR content."""
    from ..registry.hashing import sha256_text

    payload = json.dumps(module_to_dict(module), sort_keys=True, ensure_ascii=False)
    return sha256_text(payload)
