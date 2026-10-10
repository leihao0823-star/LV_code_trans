"""Canonical recursive IR persistence and hashing."""

from __future__ import annotations

import copy
import json

from .nodes import IrModule, IrNodeKind, TypedIrNode
from .type_codec import terminal_from_dict, terminal_to_dict, type_from_dict, type_to_dict


def module_to_dict(module: IrModule) -> dict:
    """Behavioral facts participate in hashing; pseudo/debug overlays do not."""
    return {
        "ir_version": module.ir_version,
        "semantic_version": module.semantic_version,
        "vi_path": module.vi_path,
        "vi_name": module.vi_name,
        "mode": module.mode,
        "scc_strategy": module.scc_strategy,
        "capability_strategy": module.capability_strategy,
        "domain_terms": list(module.domain_terms),
        "semantic_confidence": module.semantic_confidence,
        "interface_status": module.interface_status,
        "interface_diagnostics": list(module.interface_diagnostics),
        "output_slots": dict(module.output_slots),
        "terminals": [terminal_to_dict(t) for t in module.terminals],
        "panel_terminals": [terminal_to_dict(t) for t in module.panel_terminals],
        "control_bindings": dict(module.control_bindings),
        "dataflow_status": module.dataflow_status,
        "dataflow_diagnostics": copy.deepcopy(module.dataflow_diagnostics),
        "execution_outputs": copy.deepcopy(module.execution_outputs),
        "panel_defaults": copy.deepcopy(module.panel_defaults),
        "callees": list(module.callees),
        "body": [_node_to_dict(n) for n in module.body],
    }


def _node_to_dict(node: TypedIrNode) -> dict:
    return {
        "kind": node.kind.value,
        "attrs": copy.deepcopy(node.attrs),
        "children": [_node_to_dict(child) for child in node.children],
        "source_line": node.source_line,
        "result_type": node.result_type.kind.value if node.result_type else None,
        "result_type_details": type_to_dict(node.result_type) if node.result_type else None,
        "operand_types": {k: v.kind.value for k, v in node.operand_types.items()},
        "operand_type_details": {k: type_to_dict(v) for k, v in node.operand_types.items()},
        "semantic_name": node.semantic_name,
        "description": node.description,
        "confidence": node.confidence,
        "algorithm": node.algorithm,
    }


def _node_from_dict(data: dict) -> TypedIrNode:
    result = data.get("result_type_details", data.get("result_type"))
    operands = data.get("operand_type_details", data.get("operand_types", {}))
    return TypedIrNode(
        kind=IrNodeKind(data["kind"]),
        attrs=copy.deepcopy(data.get("attrs", {})),
        children=[_node_from_dict(child) for child in data.get("children", [])],
        source_line=data.get("source_line"),
        result_type=type_from_dict(result) if result is not None else None,
        operand_types={name: type_from_dict(typ) for name, typ in operands.items()},
        semantic_name=data.get("semantic_name"), description=data.get("description"),
        confidence=data.get("confidence", 0.0), algorithm=data.get("algorithm"),
    )


def module_from_dict(data: dict) -> IrModule:
    """Read complete IR, including legacy kind-only records without inventing detail."""
    return IrModule(
        vi_path=data["vi_path"], vi_name=data["vi_name"], mode=data.get("mode", "function"),
        terminals=[terminal_from_dict(t) for t in data.get("terminals", [])],
        callees=list(data.get("callees", [])),
        body=[_node_from_dict(n) for n in data.get("body", [])],
        scc_strategy=data.get("scc_strategy", "none"),
        ir_version=data.get("ir_version", 2), semantic_version=data.get("semantic_version", 0),
        domain_terms=list(data.get("domain_terms", [])),
        semantic_confidence=data.get("semantic_confidence", 0.0),
        capability_strategy=data.get("capability_strategy", "standard"),
        interface_status=data.get("interface_status", "missing"),
        interface_diagnostics=list(data.get("interface_diagnostics", [])),
        output_slots=dict(data.get("output_slots", {})),
        panel_terminals=[terminal_from_dict(t) for t in data.get("panel_terminals", [])],
        control_bindings=dict(data.get("control_bindings", {})),
        dataflow_status=data.get("dataflow_status", "not_verified"),
        dataflow_diagnostics=copy.deepcopy(data.get("dataflow_diagnostics", [])),
        execution_outputs=copy.deepcopy(data.get("execution_outputs", {})),
        panel_defaults=copy.deepcopy(data.get("panel_defaults", {})),
    )


def compute_ir_hash(module: IrModule) -> str:
    from ..registry.hashing import sha256_text

    return sha256_text(json.dumps(module_to_dict(module), sort_keys=True, ensure_ascii=False, allow_nan=False))
