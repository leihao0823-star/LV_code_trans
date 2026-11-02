"""Canonicalize Advisor structure wiring into shared typed IR metadata."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import replace as dc_replace
from typing import Any

from ..lowering.rules.subvi import split_top_level_args
from .nodes import IrModule, IrNodeKind, TypedIrNode
from .structure_pass import fold_structures

_ASSIGN_CALL_RE = re.compile(
    r"^(?P<target>\w+)\s*=\s*(?P<struct>\w+)\.(?P<method>addInput|addOutput|addShiftRegister)\(",
    re.I,
)
_SELECTOR_RE = re.compile(r"^(?P<tunnel>\w+)\s*=\s*(?P<struct>\w+)\.Selector\s*$", re.I)
_TRI_ALIAS_RE = re.compile(r"^(?P<alias>\w+)\s*=\s*(?P<register>reg_\w+)\.tri\s*$", re.I)
_CONNECT_TO_RE = re.compile(r"^(?P<source>.+?)\.connectTo\((?P<target>.+)\)\s*$", re.I | re.S)
_STOP_SETTING_RE = re.compile(r"^(?P<struct>\w+)\.(?:StopIfTrue|ConditionalTerminal)\s*=", re.I)
_APPEND_RE = re.compile(r"^(?P<target>\w+)\.append\((?P<value>.*)\)\s*$", re.I | re.S)
_SHIFT_TERMINAL_RE = re.compile(r"\b(?P<register>reg_\w+)\.(?P<terminal>tli|tri|tro)\b", re.I)


def _node_text(node: TypedIrNode) -> str:
    if node.kind == IrNodeKind.ASSIGN:
        target = str(node.attrs.get("target", "")).strip()
        value = str(node.attrs.get("value", "")).strip()
        if target:
            return f"{target}={value}"
    return str(node.attrs.get("text") or node.source_line or "").strip()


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


def _parse_assignment_call(text: str) -> dict[str, Any] | None:
    match = _ASSIGN_CALL_RE.match(text)
    if not match:
        return None
    open_index = text.find("(", match.start("method"))
    close_index = _matching_paren(text, open_index)
    if close_index is None or text[close_index + 1 :].strip() not in ("", ".to"):
        return None
    raw_args = text[open_index + 1 : close_index].strip()
    positional: list[str] = []
    keywords: dict[str, str] = {}
    for item in split_top_level_args(raw_args):
        key, separator, value = item.partition("=")
        if separator and re.fullmatch(r"[A-Za-z_]\w*", key.strip()):
            keywords[key.strip().lower()] = value.strip()
        else:
            positional.append(item.strip())
    return {
        "target": match.group("target"),
        "struct_id": match.group("struct"),
        "method": match.group("method").lower(),
        "positional": positional,
        "keywords": keywords,
        "suffix": text[close_index + 1 :].strip(),
    }


def _bool_value(value: str, *, default: bool = False) -> bool:
    raw = str(value or "").strip().lower()
    if raw == "true":
        return True
    if raw == "false":
        return False
    return default


def _collect_flat_wiring(body: list[TypedIrNode]) -> dict[str, Any]:
    inputs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    outputs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    selectors: dict[str, str] = {}
    shifts: dict[str, list[dict[str, Any]]] = defaultdict(list)
    register_owner: dict[str, str] = {}
    alias_register: dict[str, str] = {}

    for node in body:
        text = _node_text(node)
        call = _parse_assignment_call(text)
        if call:
            method = call["method"]
            positional = call["positional"]
            keywords = call["keywords"]
            if method == "addinput" and positional:
                inputs[call["struct_id"]].append(
                    {
                        "tunnel": call["target"],
                        "source": positional[0],
                        "indexed": _bool_value(keywords.get("index", "False")),
                        "source_line": node.source_line or text,
                    }
                )
            elif method == "addoutput" and positional:
                outputs[call["struct_id"]].append(
                    {
                        "target": call["target"],
                        "expression": positional[0],
                        "indexed": _bool_value(keywords.get("index", "False")),
                        "source_line": node.source_line or text,
                    }
                )
            elif method == "addshiftregister":
                register = call["target"]
                struct_id = call["struct_id"]
                initial = keywords.get("init") or (positional[0] if positional else "")
                record = {
                    "register": register,
                    "initial": initial,
                    "read_terminal": f"{register}.tli",
                    "output_terminal": f"{register}.tro",
                    "write_aliases": [],
                    "source_line": node.source_line or text,
                }
                shifts[struct_id].append(record)
                register_owner[register] = struct_id
            continue

        selector = _SELECTOR_RE.match(text)
        if selector:
            selectors[selector.group("struct")] = selector.group("tunnel")
            continue
        alias = _TRI_ALIAS_RE.match(text)
        if alias:
            alias_register[alias.group("alias")] = alias.group("register")

    for alias, register in alias_register.items():
        owner = register_owner.get(register)
        if not owner:
            continue
        for record in shifts.get(owner, []):
            if record["register"] == register:
                record["write_aliases"].append(alias)
                break

    return {
        "inputs": dict(inputs),
        "outputs": dict(outputs),
        "selectors": selectors,
        "shifts": dict(shifts),
        "register_owner": register_owner,
        "alias_register": alias_register,
    }


def _append_targets(nodes: list[TypedIrNode]) -> set[str]:
    targets: set[str] = set()
    for node in nodes:
        append = _APPEND_RE.match(_node_text(node))
        if append:
            targets.add(append.group("target"))
        targets.update(_append_targets(node.children))
    return targets


def _transform_node(
    node: TypedIrNode,
    wiring: dict[str, Any],
    active_structures: tuple[str, ...],
) -> TypedIrNode:
    attrs = dict(node.attrs)
    children = [
        _transform_node(child, wiring, active_structures)
        for child in node.children
    ]

    if attrs.get("role") == "structure":
        struct_id = str(attrs.get("struct_id", ""))
        attrs["inputs"] = list(wiring["inputs"].get(struct_id, []))
        attrs["outputs"] = list(wiring["outputs"].get(struct_id, []))
        attrs["selector_tunnel"] = wiring["selectors"].get(struct_id, "")
        attrs["shift_registers"] = list(wiring["shifts"].get(struct_id, []))
        attrs["canonical_control_flow"] = True
        children = [
            _transform_node(child, wiring, (*active_structures, struct_id))
            for child in node.children
        ]
        attrs["append_targets"] = sorted(_append_targets(children))
        return dc_replace(node, attrs=attrs, children=children)

    text = _node_text(node)
    call = _parse_assignment_call(text)
    if call and call["method"] == "addoutput":
        positional = call["positional"]
        if positional:
            output = {
                "struct_id": call["struct_id"],
                "expression": positional[0],
                "indexed": _bool_value(call["keywords"].get("index", "False")),
            }
            attrs.update({"target": call["target"], "value": positional[0], "structure_output": output})
            return dc_replace(node, kind=IrNodeKind.ASSIGN, attrs=attrs, children=children)
    if call and call["method"] in ("addinput", "addshiftregister"):
        attrs.update(
            {
                "control_flow_scaffold": True,
                "structure_id": call["struct_id"],
                "scaffold_kind": call["method"],
            }
        )
        return dc_replace(node, attrs=attrs, children=children)

    selector = _SELECTOR_RE.match(text)
    if selector:
        attrs.update(
            {
                "control_flow_scaffold": True,
                "structure_id": selector.group("struct"),
                "scaffold_kind": "selector_tunnel",
            }
        )
        return dc_replace(node, attrs=attrs, children=children)
    alias = _TRI_ALIAS_RE.match(text)
    if alias:
        attrs.update(
            {
                "control_flow_scaffold": True,
                "structure_id": wiring["register_owner"].get(alias.group("register"), ""),
                "scaffold_kind": "shift_write_alias",
                "register": alias.group("register"),
                "alias": alias.group("alias"),
            }
        )
        return dc_replace(node, attrs=attrs, children=children)
    stop_setting = _STOP_SETTING_RE.match(text)
    if stop_setting:
        attrs.update(
            {
                "control_flow_scaffold": True,
                "structure_id": stop_setting.group("struct"),
                "scaffold_kind": "while_setting",
            }
        )
        return dc_replace(node, attrs=attrs, children=children)
    if re.fullmatch(r"reg_\w+\.(?:tli|tro)", text, re.I):
        attrs.update({"control_flow_scaffold": True, "scaffold_kind": "shift_terminal_decoration"})
        return dc_replace(node, attrs=attrs, children=children)

    connect = _CONNECT_TO_RE.match(text)
    if connect:
        target = connect.group("target").strip()
        register = wiring["alias_register"].get(target)
        owner = wiring["register_owner"].get(register or "")
        if register and owner and owner in active_structures:
            attrs.update(
                {
                    "register": register,
                    "value": connect.group("source").strip(),
                    "write_terminal": target,
                    "structure_id": owner,
                    "phase": "writeback",
                }
            )
            return dc_replace(node, kind=IrNodeKind.SHIFT_REGISTER, attrs=attrs, children=children)

    if node.kind == IrNodeKind.ASSIGN and str(node.attrs.get("value", "")).strip() in wiring["alias_register"]:
        attrs.update({"control_flow_scaffold": True, "scaffold_kind": "shift_alias_copy"})

    return dc_replace(node, attrs=attrs, children=children)


def canonicalize_control_flow(body: list[TypedIrNode]) -> list[TypedIrNode]:
    """Fold and enrich Advisor structures; safe and idempotent for typed trees."""

    if not body:
        return []
    wiring = _collect_flat_wiring(body)
    folded = fold_structures(body)
    return [_transform_node(node, wiring, ()) for node in folded]


def canonicalize_module_control_flow(module: IrModule) -> IrModule:
    """Return ``module`` with canonical nested control-flow and IR version 4."""

    module.body = canonicalize_control_flow(module.body)
    module.ir_version = max(module.ir_version, 4)
    return module


def shift_terminal_replacements(node: TypedIrNode) -> dict[str, str]:
    """Return read/output terminal replacements declared by one structure node."""

    replacements: dict[str, str] = {}
    for record in node.attrs.get("shift_registers") or []:
        register = str(record.get("register", "")).strip()
        if not register:
            continue
        replacements[str(record.get("read_terminal") or f"{register}.tli")] = register
        replacements[str(record.get("output_terminal") or f"{register}.tro")] = register
    return replacements


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
