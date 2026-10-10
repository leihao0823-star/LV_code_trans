"""Deterministic local naming backed by typed operations, not Advisor text."""
from __future__ import annotations

from ..ir.nodes import IrNodeKind, walk_ir_nodes
from ..types.type_system import terminal_py_name


def operation_name(value):
    operation = value.get("op")
    operands = value.get("args", [])
    if operation == "symbol":
        if value.get("binding") == "parameter":
            return value["name"] + "_input"
        if value["name"].startswith("index_"):
            return "iteration_index"
        return {"Timestamp": "timestamp_value", "Array": "array_values", "Boolean": "condition_value"}.get(value.get("type", {}).get("kind"), "bound_value")
    if operation == "binary":
        array = value.get("type", {}).get("kind") == "Array"
        operator = value.get("operator")
        if array:
            return {"*": "scaled_values", "+": "shifted_values", "-": "difference_values", "/": "normalized_values"}.get(operator, "array_value")
        if operator == "*" and any(argument.get("op") == "literal" and argument.get("literal") == "6.28319" for argument in operands):
            return "angular_step"
        if operator == "*" and any(argument.get("op") == "symbol" and argument.get("name", "").startswith("index_") for argument in operands):
            return "phase"
        return {"+": "sum_value", "-": "difference", "*": "product", "/": "ratio"}.get(operator, "numeric_value")
    return {"literal": "constant_value", "compare": "condition", "unary": "signed_value",
            "array_literal": "array_values", "array_item": "array_element", "array_length": "array_length",
            "array_concat": "concatenated_array", "array_stack": "stacked_array", "sin": "sine_sample",
            "timestamp": "timestamp_value", "clock": "current_timestamp", "waveform": "waveform_value"}.get(operation, "computed_value")


def typed_name_hints(module):
    if module.dataflow_status != "complete":
        return {}
    hints = {}
    nodes = list(walk_ir_nodes(module.body))
    for node in nodes:
        attrs = node.attrs
        value = attrs.get("expression")
        target = attrs.get("target")
        if value and isinstance(target, str):
            if attrs.get("operation") == "collect":
                hints[target] = "indexed_values"
            elif attrs.get("operation") == "merge":
                hints[target] = "selected_timestamp" if value.get("type", {}).get("kind") == "Timestamp" else "selected_value"
            else:
                hints[target] = operation_name(value)
        if attrs.get("call_expression"):
            for target in attrs.get("targets", []):
                hints[target] = "subvi_result"
        if attrs.get("role") == "structure":
            for state in attrs.get("states", []):
                hints[state["target"]] = "state_value"
            if node.kind == IrNodeKind.FOR:
                for output in attrs.get("outputs", []):
                    hints[output["target"]] = "indexed_values"
            if node.kind == IrNodeKind.CASE:
                for target in attrs.get("append_targets", []):
                    hints[target] = "selected_value"
        if attrs.get("operation") == "next_state":
            hints[attrs["register"]] = "accumulator" if value and value.get("op") == "binary" and value.get("operator") == "+" else "state_value"
    terminals = module.terminals or module.panel_terminals
    for terminal in terminals:
        value = module.execution_outputs.get(terminal.name)
        if value and value.get("op") == "symbol" and value.get("binding") != "parameter":
            hints[value["name"]] = terminal_py_name(terminal) + "_result"
    return hints
