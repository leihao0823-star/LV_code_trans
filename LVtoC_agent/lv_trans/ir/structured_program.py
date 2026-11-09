"""Finite structured lowering profile shared by optional graph frontends.

The profile persists operations, never executable source strings or Python ASTs.
It records lowering provenance separately from VI/type/behavior qualification.
"""

from __future__ import annotations

import keyword
import math

from .nodes import IrNodeKind, walk_ir_nodes

PROFILE = "saved-graph-python-v1"
EXPRESSION_OPS = frozenset((
    "constant", "read", "member", "element", "slice", "tuple", "list", "map",
    "binary_value", "unary_value", "comparison", "boolean", "choose", "invoke",
    "comprehension", "flatten_i32_json",
))
BINARY_OPERATORS = frozenset(("+", "-", "*", "/", "//", "%", "**", "<<", ">>", "&", "|", "^"))
UNARY_OPERATORS = frozenset(("-", "+", "~", "not"))
COMPARISON_OPERATORS = frozenset(("==", "!=", "<", "<=", ">", ">=", "in", "not in", "is", "is not"))
STATEMENT_OPS = frozenset((
    "assign", "effect", "return", "if", "for", "while", "case", "branch", "break",
    "pass", "raise", "function",
))


def identifier(value):
    if not isinstance(value, str) or not value.isidentifier() or keyword.iskeyword(value):
        raise ValueError("Invalid structured identifier: " + repr(value))
    return value


def structured_metadata(module):
    if module.capability_strategy != PROFILE:
        return None
    headers = [n for n in module.body if n.attrs.get("structured_profile") == PROFILE]
    if len(headers) != 1 or headers[0].kind != IrNodeKind.COMMENT:
        raise ValueError("Structured graph IR requires one provenance header")
    return headers[0].attrs


def validate_expression(value):
    if not isinstance(value, dict) or value.get("op") not in EXPRESSION_OPS:
        raise ValueError("Unsupported structured expression")
    op = value["op"]
    args = value.get("args", [])
    arities = {"constant": 0, "read": 0, "member": 1, "element": 2,
               "slice": 3, "binary_value": 2, "unary_value": 1,
               "choose": 3, "comprehension": 1, "flatten_i32_json": 2}
    if not isinstance(args, list) or (op in arities and len(args) != arities[op]):
        raise ValueError("Invalid structured expression arity: " + op)
    if op == "map" and len(args) % 2:
        raise ValueError("Map requires key/value pairs")
    if op in ("invoke", "comparison", "boolean") and len(args) < (1 if op == "invoke" else 2):
        raise ValueError("Missing structured expression operands")
    if op == "comparison" and len(value.get("operators", [])) != len(args) - 1:
        raise ValueError("Comparison operand count mismatch")
    if op == "comprehension" and not value.get("generators"):
        raise ValueError("Comprehension requires a generator")
    if op != "slice" and any(argument is None for argument in args):
        raise ValueError("Missing structured operand")
    if op in ("read", "member"):
        identifier(value["name"])
    if op == "constant" and type(value.get("value")) not in (str, int, float, bool, type(None)):
        raise ValueError("Unsupported structured literal")
    if op == "constant" and isinstance(value.get("value"), float) and not math.isfinite(value["value"]):
        raise ValueError("Non-finite literals require an explicit numeric operation")
    if op == "binary_value" and value.get("operator") not in BINARY_OPERATORS:
        raise ValueError("Unsupported structured binary operator")
    if op == "unary_value" and value.get("operator") not in UNARY_OPERATORS:
        raise ValueError("Unsupported structured unary operator")
    if op == "comparison" and any(x not in COMPARISON_OPERATORS for x in value["operators"]):
        raise ValueError("Unsupported structured comparison")
    if op == "boolean" and value.get("operator") not in ("and", "or"):
        raise ValueError("Unsupported structured Boolean operator")
    for argument in value.get("args", []):
        if argument is not None:
            validate_expression(argument)
    for name, argument in value.get("keywords", []):
        identifier(name)
        validate_expression(argument)
    for generator in value.get("generators", []):
        validate_target(generator["target"])
        validate_expression(generator["iterable"])
        for condition in generator["conditions"]:
            validate_expression(condition)


def validate_target(value):
    validate_expression(value)
    if value["op"] not in ("read", "member", "element", "tuple", "list"):
        raise ValueError("Invalid structured assignment target")
    if value["op"] in ("tuple", "list"):
        for target in value["args"]:
            validate_target(target)


def validate_program(module):
    metadata = structured_metadata(module)
    if metadata is None:
        return None
    if module.interface_status != "declared" or module.dataflow_status != "complete":
        raise ValueError("Structured graph IR is not executable")
    identifier(metadata["entry"])
    identifier(metadata["result_name"])
    for field in metadata["result_fields"]:
        identifier(field)
    for record in metadata["imports"]:
        if type(record["level"]) is not int or record["level"] < 0:
            raise ValueError("Invalid dependency level")
        if record["module"]:
            for part in record["module"].split("."):
                identifier(part)
        for name, alias in record["names"]:
            identifier(name)
            if alias is not None:
                identifier(alias)
    entries = [n for n in module.body if n.kind == IrNodeKind.FUNCTION and n.attrs.get("name") == metadata["entry"]]
    if len(entries) != 1 or not entries[0].attrs.get("entry") or sum(
            bool(n.attrs.get("entry")) for n in module.body if n.kind == IrNodeKind.FUNCTION) != 1:
        raise ValueError("Structured graph entry is missing or ambiguous")
    for node in walk_ir_nodes(module.body):
        if node.kind == IrNodeKind.COMMENT:
            continue
        if node.kind == IrNodeKind.RAW or node.attrs.get("operation") not in STATEMENT_OPS:
            raise ValueError("Unsupported structured statement")
        op = node.attrs["operation"]
        if not node.attrs.get("structured"):
            raise ValueError("Mixed structured and legacy statements")
        if op == "function":
            identifier(node.attrs["name"])
        if op == "case":
            identifier(node.attrs["id"])
            if any(n.attrs.get("operation") != "branch" for n in node.children):
                raise ValueError("Case requires branch children")
        if op == "branch" and not node.attrs.get("default") and not node.attrs.get("matches"):
            raise ValueError("Case branch requires selector values")
        if op == "if" and not 0 <= node.attrs["then_count"] <= len(node.children):
            raise ValueError("Invalid If branch boundary")
        if op == "assign":
            if not node.attrs.get("targets"):
                raise ValueError("Assignment requires a target")
            for target in node.attrs["targets"]:
                validate_target(target)
        if op == "for":
            validate_target(node.attrs["target_expression"])
        for key in ("expression", "target_expression", "condition", "iterable", "selector"):
            if node.attrs.get(key) is not None:
                validate_expression(node.attrs[key])
        for key in ("targets", "values", "matches"):
            for value in node.attrs.get(key, []):
                validate_expression(value)
        for parameter in node.attrs.get("parameters", []):
            identifier(parameter["name"])
            if parameter.get("default") is not None:
                validate_expression(parameter["default"])
    return metadata
