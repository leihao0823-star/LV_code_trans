"""Validate LVGraph JSON without adding a runtime JSON-Schema dependency."""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any, Iterable, Mapping

from .models import (
    GraphValidationIssue,
    GraphValidationResult,
    LVGRAPH_SCHEMA,
    LVGraphValidationError,
    SUPPORTED_LVGRAPH_SCHEMA_MAJOR,
)


_REQUIRED_TOP_LEVEL = (
    "schema",
    "schema_version",
    "producer",
    "request",
    "ok",
    "vi",
    "connector_pane",
    "controls",
    "diagrams",
    "nodes",
    "terminals",
    "wires",
    "structures",
    "frames",
    "tunnels",
    "shift_registers",
    "subvis",
    "types",
    "assets",
    "capabilities",
    "warnings",
    "errors",
    "stats",
)
_ARRAY_FIELDS = (
    "connector_pane",
    "controls",
    "diagrams",
    "nodes",
    "terminals",
    "wires",
    "structures",
    "frames",
    "tunnels",
    "shift_registers",
    "subvis",
    "types",
    "warnings",
    "errors",
)
_ENTITY_FIELDS = (
    "controls",
    "diagrams",
    "nodes",
    "terminals",
    "wires",
    "structures",
    "frames",
    "tunnels",
    "shift_registers",
    "subvis",
    "types",
)
_OBJECT_FIELDS = ("producer", "request", "vi", "assets", "capabilities", "stats")
_ISSUE_REQUIRED = ("code", "message", "stage", "fatal", "retryable")
_VERSION_RE = re.compile(r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)$")
_DIRECTIONS = {"input", "output", "input_output"}


def _issue(code: str, path: str, message: str) -> GraphValidationIssue:
    return GraphValidationIssue(code=code, path=path, message=message)


def _is_mapping(value: object) -> bool:
    return isinstance(value, Mapping)


def _items(document: Mapping[str, Any], field: str) -> list[Mapping[str, Any]]:
    value = document.get(field)
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def _require_fields(
    item: Mapping[str, Any],
    fields: Iterable[str],
    *,
    path: str,
    result: GraphValidationResult,
) -> None:
    for field in fields:
        if field not in item:
            result.errors.append(
                _issue("LVGRAPH_MISSING_FIELD", f"{path}.{field}", "required field is missing")
            )


def _validate_issue_records(
    document: Mapping[str, Any],
    field: str,
    result: GraphValidationResult,
) -> None:
    for index, item in enumerate(_items(document, field)):
        path = f"$.{field}[{index}]"
        _require_fields(item, _ISSUE_REQUIRED, path=path, result=result)
        for key in ("code", "message", "stage"):
            if key in item and not isinstance(item[key], str):
                result.errors.append(
                    _issue("LVGRAPH_INVALID_TYPE", f"{path}.{key}", "must be a string")
                )
        for key in ("code", "stage"):
            if isinstance(item.get(key), str) and not item[key].strip():
                result.errors.append(
                    _issue("LVGRAPH_INVALID_VALUE", f"{path}.{key}", "must not be empty")
                )
        for key in ("fatal", "retryable"):
            if key in item and not isinstance(item[key], bool):
                result.errors.append(
                    _issue("LVGRAPH_INVALID_TYPE", f"{path}.{key}", "must be a boolean")
                )


def _validate_record_shapes(
    document: Mapping[str, Any],
    result: GraphValidationResult,
) -> None:
    record_requirements = {
        "controls": ("label", "is_indicator", "terminal_ids"),
        "diagrams": ("kind",),
        "nodes": ("diagram_id", "kind", "terminal_ids"),
        "terminals": ("owner_id", "index", "direction", "wire_ids"),
        "wires": (
            "diagram_id",
            "source_terminal_id",
            "sink_terminal_ids",
            "endpoint_complete",
        ),
        "structures": ("diagram_id", "frame_ids", "tunnel_ids", "shift_register_ids"),
        "frames": ("structure_id", "diagram_id"),
        "tunnels": ("structure_id", "terminal_ids"),
        "shift_registers": ("structure_id", "terminal_ids"),
        "subvis": ("node_id",),
        "types": ("kind",),
    }
    list_fields = {
        "terminal_ids",
        "wire_ids",
        "sink_terminal_ids",
        "frame_ids",
        "tunnel_ids",
        "shift_register_ids",
    }
    for field, required in record_requirements.items():
        for index, item in enumerate(_items(document, field)):
            path = f"$.{field}[{index}]"
            _require_fields(item, ("id", *required), path=path, result=result)
            if "id" in item and (not isinstance(item["id"], str) or not item["id"].strip()):
                result.errors.append(
                    _issue("LVGRAPH_INVALID_ID", f"{path}.id", "must be a non-empty string")
                )
            for key in list_fields:
                if key in item and not isinstance(item[key], list):
                    result.errors.append(
                        _issue("LVGRAPH_INVALID_TYPE", f"{path}.{key}", "must be an array")
                    )
            if field == "controls":
                if "label" in item and not isinstance(item["label"], str):
                    result.errors.append(
                        _issue("LVGRAPH_INVALID_TYPE", f"{path}.label", "must be a string")
                    )
                if "is_indicator" in item and not isinstance(item["is_indicator"], bool):
                    result.errors.append(
                        _issue("LVGRAPH_INVALID_TYPE", f"{path}.is_indicator", "must be a boolean")
                    )
            if field in {"diagrams", "nodes", "types"}:
                kind = item.get("kind")
                if not isinstance(kind, str) or not kind.strip():
                    result.errors.append(
                        _issue("LVGRAPH_INVALID_TYPE", f"{path}.kind", "must be a non-empty string")
                    )
            if field == "terminals":
                if (
                    "index" in item
                    and (not isinstance(item["index"], int) or item["index"] < 0)
                ):
                    result.errors.append(
                        _issue("LVGRAPH_INVALID_TYPE", f"{path}.index", "must be a non-negative integer")
                    )
                direction = item.get("direction")
                if direction not in _DIRECTIONS:
                    result.errors.append(
                        _issue(
                            "LVGRAPH_INVALID_DIRECTION",
                            f"{path}.direction",
                            f"must be one of {sorted(_DIRECTIONS)}",
                        )
                    )
            if field == "wires" and "endpoint_complete" in item and not isinstance(item["endpoint_complete"], bool):
                result.errors.append(
                    _issue("LVGRAPH_INVALID_TYPE", f"{path}.endpoint_complete", "must be a boolean")
                )


def _collect_ids(
    document: Mapping[str, Any],
    result: GraphValidationResult,
) -> tuple[dict[str, tuple[str, Mapping[str, Any]]], Counter]:
    found: dict[str, tuple[str, Mapping[str, Any]]] = {}
    counts: Counter = Counter()
    vi = document.get("vi")
    records: list[tuple[str, Mapping[str, Any]]] = []
    if isinstance(vi, Mapping):
        records.append(("$.vi", vi))
    for field in _ENTITY_FIELDS:
        records.extend(
            (f"$.{field}[{index}]", item)
            for index, item in enumerate(_items(document, field))
        )
    for path, item in records:
        object_id = item.get("id")
        if not isinstance(object_id, str) or not object_id.strip():
            continue
        counts[object_id] += 1
        found.setdefault(object_id, (path, item))
    for object_id, count in counts.items():
        if count > 1:
            result.errors.append(
                _issue(
                    "LVGRAPH_DUPLICATE_ID",
                    found[object_id][0] + ".id",
                    f"{object_id!r} occurs {count} times",
                )
            )
    return found, counts


def _validate_references(
    document: Mapping[str, Any],
    objects: Mapping[str, tuple[str, Mapping[str, Any]]],
    result: GraphValidationResult,
) -> None:
    known_ids = set(objects)
    ignored_single = {"native_id", "related_object_id"}
    for object_id, (path, item) in objects.items():
        for key, value in item.items():
            if key in ignored_single or key == "id":
                continue
            if key.endswith("_id"):
                if value is None:
                    continue
                if not isinstance(value, str) or not value:
                    result.errors.append(
                        _issue("LVGRAPH_INVALID_REFERENCE", f"{path}.{key}", "must be a non-empty ID or null")
                    )
                elif value not in known_ids:
                    result.errors.append(
                        _issue("LVGRAPH_DANGLING_REFERENCE", f"{path}.{key}", f"unknown ID {value!r}")
                    )
            elif key.endswith("_ids"):
                if not isinstance(value, list):
                    continue
                for index, referenced in enumerate(value):
                    ref_path = f"{path}.{key}[{index}]"
                    if not isinstance(referenced, str) or not referenced:
                        result.errors.append(
                            _issue("LVGRAPH_INVALID_REFERENCE", ref_path, "must be a non-empty ID")
                        )
                    elif referenced not in known_ids:
                        result.errors.append(
                            _issue("LVGRAPH_DANGLING_REFERENCE", ref_path, f"unknown ID {referenced!r}")
                        )

    for index, connector in enumerate(_items(document, "connector_pane")):
        path = f"$.connector_pane[{index}]"
        _require_fields(
            connector,
            ("connector_index", "direction", "control_id", "terminal_id"),
            path=path,
            result=result,
        )
        if connector.get("direction") not in _DIRECTIONS:
            result.errors.append(
                _issue("LVGRAPH_INVALID_DIRECTION", f"{path}.direction", f"must be one of {sorted(_DIRECTIONS)}")
            )
        for key in ("control_id", "terminal_id", "type_id"):
            value = connector.get(key)
            if value is None and key == "type_id":
                continue
            if not isinstance(value, str) or value not in known_ids:
                result.errors.append(
                    _issue("LVGRAPH_DANGLING_REFERENCE", f"{path}.{key}", f"unknown ID {value!r}")
                )


def _validate_typed_references(
    document: Mapping[str, Any],
    result: GraphValidationResult,
) -> None:
    """Require known relationship fields to reference the expected entity kind."""

    ids_by_field = {
        field: {
            str(item.get("id"))
            for item in _items(document, field)
            if isinstance(item.get("id"), str)
        }
        for field in _ENTITY_FIELDS
    }

    def check(
        item: Mapping[str, Any],
        key: str,
        allowed_fields: tuple[str, ...],
        *,
        path: str,
        many: bool = False,
        optional: bool = False,
    ) -> None:
        allowed_ids = set().union(*(ids_by_field[field] for field in allowed_fields))
        value = item.get(key)
        if optional and value is None:
            return
        values = value if many and isinstance(value, list) else [value]
        for index, referenced in enumerate(values):
            if not isinstance(referenced, str) or referenced not in allowed_ids:
                ref_path = f"{path}.{key}[{index}]" if many else f"{path}.{key}"
                result.errors.append(
                    _issue(
                        "LVGRAPH_WRONG_REFERENCE_KIND",
                        ref_path,
                        f"must reference one of {allowed_fields}, got {referenced!r}",
                    )
                )

    relationships = {
        "controls": (
            ("terminal_ids", ("terminals",), True, False),
            ("type_id", ("types",), False, True),
        ),
        "nodes": (
            ("diagram_id", ("diagrams",), False, False),
            ("terminal_ids", ("terminals",), True, False),
        ),
        "terminals": (
            ("owner_id", ("controls", "nodes", "structures", "tunnels", "shift_registers"), False, False),
            ("wire_ids", ("wires",), True, False),
            ("type_id", ("types",), False, True),
        ),
        "wires": (
            ("diagram_id", ("diagrams",), False, False),
            ("source_terminal_id", ("terminals",), False, True),
            ("sink_terminal_ids", ("terminals",), True, False),
        ),
        "structures": (
            ("diagram_id", ("diagrams",), False, False),
            ("frame_ids", ("frames",), True, False),
            ("tunnel_ids", ("tunnels",), True, False),
            ("shift_register_ids", ("shift_registers",), True, False),
        ),
        "frames": (
            ("structure_id", ("structures",), False, False),
            ("diagram_id", ("diagrams",), False, False),
        ),
        "tunnels": (
            ("structure_id", ("structures",), False, False),
            ("terminal_ids", ("terminals",), True, False),
        ),
        "shift_registers": (
            ("structure_id", ("structures",), False, False),
            ("terminal_ids", ("terminals",), True, False),
        ),
        "subvis": (("node_id", ("nodes",), False, False),),
    }
    for field, specs in relationships.items():
        for index, item in enumerate(_items(document, field)):
            path = f"$.{field}[{index}]"
            for key, allowed_fields, many, optional in specs:
                if key in item:
                    check(
                        item,
                        key,
                        allowed_fields,
                        path=path,
                        many=many,
                        optional=optional,
                    )

    seen_connector_indices: set[int] = set()
    for index, connector in enumerate(_items(document, "connector_pane")):
        path = f"$.connector_pane[{index}]"
        connector_index = connector.get("connector_index")
        if not isinstance(connector_index, int) or connector_index < 0:
            result.errors.append(
                _issue(
                    "LVGRAPH_INVALID_CONNECTOR_INDEX",
                    f"{path}.connector_index",
                    "must be a non-negative integer",
                )
            )
        elif connector_index in seen_connector_indices:
            result.errors.append(
                _issue(
                    "LVGRAPH_DUPLICATE_CONNECTOR_INDEX",
                    f"{path}.connector_index",
                    f"connector index {connector_index} occurs more than once",
                )
            )
        else:
            seen_connector_indices.add(connector_index)
        check(connector, "control_id", ("controls",), path=path)
        check(connector, "terminal_id", ("terminals",), path=path)
        if "type_id" in connector:
            check(connector, "type_id", ("types",), path=path, optional=True)


def _validate_wire_endpoints(
    document: Mapping[str, Any],
    objects: Mapping[str, tuple[str, Mapping[str, Any]]],
    result: GraphValidationResult,
) -> None:
    terminals = {item["id"]: item for item in _items(document, "terminals") if isinstance(item.get("id"), str)}
    wires = {item["id"]: item for item in _items(document, "wires") if isinstance(item.get("id"), str)}

    for wire_id, wire in wires.items():
        path = objects.get(wire_id, ("$.wires", wire))[0]
        source = wire.get("source_terminal_id")
        sinks = wire.get("sink_terminal_ids") if isinstance(wire.get("sink_terminal_ids"), list) else []
        if wire.get("endpoint_complete"):
            if not isinstance(source, str) or not source:
                result.errors.append(
                    _issue("LVGRAPH_INCOMPLETE_WIRE", f"{path}.source_terminal_id", "complete wire must have one source")
                )
            if not sinks:
                result.errors.append(
                    _issue("LVGRAPH_INCOMPLETE_WIRE", f"{path}.sink_terminal_ids", "complete wire must have at least one sink")
                )
        endpoint_ids = ([source] if isinstance(source, str) else []) + [value for value in sinks if isinstance(value, str)]
        for terminal_id in endpoint_ids:
            terminal = terminals.get(terminal_id)
            if terminal is None:
                continue
            terminal_wires = terminal.get("wire_ids") if isinstance(terminal.get("wire_ids"), list) else []
            if wire_id not in terminal_wires:
                result.errors.append(
                    _issue(
                        "LVGRAPH_WIRE_TERMINAL_MISMATCH",
                        path,
                        f"terminal {terminal_id!r} does not reference wire {wire_id!r}",
                    )
                )

    for terminal_id, terminal in terminals.items():
        path = objects.get(terminal_id, ("$.terminals", terminal))[0]
        for wire_id in terminal.get("wire_ids") or []:
            wire = wires.get(wire_id)
            if wire is None:
                continue
            endpoints = [wire.get("source_terminal_id"), *(wire.get("sink_terminal_ids") or [])]
            if terminal_id not in endpoints:
                result.errors.append(
                    _issue(
                        "LVGRAPH_TERMINAL_WIRE_MISMATCH",
                        f"{path}.wire_ids",
                        f"wire {wire_id!r} does not reference terminal {terminal_id!r}",
                    )
                )


def _validate_terminal_ownership(
    document: Mapping[str, Any],
    objects: Mapping[str, tuple[str, Mapping[str, Any]]],
    result: GraphValidationResult,
) -> None:
    terminals = {item["id"]: item for item in _items(document, "terminals") if isinstance(item.get("id"), str)}
    for field in ("controls", "nodes", "tunnels", "shift_registers"):
        for item in _items(document, field):
            owner_id = item.get("id")
            if not isinstance(owner_id, str):
                continue
            path = objects.get(owner_id, (f"$.{field}", item))[0]
            for index, terminal_id in enumerate(item.get("terminal_ids") or []):
                terminal = terminals.get(terminal_id)
                if terminal is not None and terminal.get("owner_id") != owner_id:
                    result.errors.append(
                        _issue(
                            "LVGRAPH_TERMINAL_OWNER_MISMATCH",
                            f"{path}.terminal_ids[{index}]",
                            f"terminal owner is {terminal.get('owner_id')!r}, expected {owner_id!r}",
                        )
                    )


def _validate_owner_cycles(
    objects: Mapping[str, tuple[str, Mapping[str, Any]]],
    result: GraphValidationResult,
) -> None:
    owners = {
        object_id: item.get("owner_id")
        for object_id, (_, item) in objects.items()
        if isinstance(item.get("owner_id"), str)
    }
    for start in owners:
        seen: set[str] = set()
        current = start
        while current in owners:
            if current in seen:
                path = objects.get(start, ("$", {}))[0]
                result.errors.append(
                    _issue("LVGRAPH_OWNER_CYCLE", f"{path}.owner_id", f"owner chain for {start!r} contains a cycle")
                )
                break
            seen.add(current)
            current = owners[current]


def validate_lvgraph_document(document: object) -> GraphValidationResult:
    """Validate shape, schema version, IDs, references, and wire reciprocity."""

    result = GraphValidationResult()
    if not _is_mapping(document):
        result.errors.append(_issue("LVGRAPH_ROOT_NOT_OBJECT", "$", "document must be a JSON object"))
        return result
    doc = document

    for field in _REQUIRED_TOP_LEVEL:
        if field not in doc:
            result.errors.append(_issue("LVGRAPH_MISSING_FIELD", f"$.{field}", "required field is missing"))

    if doc.get("schema") != LVGRAPH_SCHEMA:
        result.errors.append(
            _issue("LVGRAPH_UNSUPPORTED_SCHEMA", "$.schema", f"expected {LVGRAPH_SCHEMA!r}")
        )
    version = doc.get("schema_version")
    match = _VERSION_RE.match(version) if isinstance(version, str) else None
    if not match:
        result.errors.append(
            _issue("LVGRAPH_INVALID_SCHEMA_VERSION", "$.schema_version", "expected semantic version MAJOR.MINOR.PATCH")
        )
    elif int(match.group("major")) != SUPPORTED_LVGRAPH_SCHEMA_MAJOR:
        result.errors.append(
            _issue(
                "LVGRAPH_UNSUPPORTED_SCHEMA_MAJOR",
                "$.schema_version",
                f"supported major is {SUPPORTED_LVGRAPH_SCHEMA_MAJOR}",
            )
        )

    for field in _ARRAY_FIELDS:
        if field in doc and not isinstance(doc[field], list):
            result.errors.append(_issue("LVGRAPH_INVALID_TYPE", f"$.{field}", "must be an array"))
    for field in _OBJECT_FIELDS:
        if field in doc and not _is_mapping(doc[field]):
            result.errors.append(_issue("LVGRAPH_INVALID_TYPE", f"$.{field}", "must be an object"))
    if "ok" in doc and not isinstance(doc["ok"], bool):
        result.errors.append(_issue("LVGRAPH_INVALID_TYPE", "$.ok", "must be a boolean"))

    vi = doc.get("vi")
    if isinstance(vi, Mapping):
        _require_fields(vi, ("id", "path", "name"), path="$.vi", result=result)
        for key in ("id", "path", "name"):
            if key in vi and not isinstance(vi[key], str):
                result.errors.append(
                    _issue("LVGRAPH_INVALID_TYPE", f"$.vi.{key}", "must be a string")
                )
        if isinstance(vi.get("id"), str) and not vi["id"].strip():
            result.errors.append(
                _issue("LVGRAPH_INVALID_ID", "$.vi.id", "must be a non-empty string")
            )

    capabilities = doc.get("capabilities")
    if isinstance(capabilities, Mapping):
        for key, value in capabilities.items():
            if not isinstance(value, bool):
                result.errors.append(
                    _issue(
                        "LVGRAPH_INVALID_TYPE",
                        f"$.capabilities.{key}",
                        "must be a boolean",
                    )
                )

    for field in _ENTITY_FIELDS:
        raw = doc.get(field)
        if not isinstance(raw, list):
            continue
        for index, item in enumerate(raw):
            if not _is_mapping(item):
                result.errors.append(
                    _issue("LVGRAPH_INVALID_TYPE", f"$.{field}[{index}]", "must be an object")
                )

    _validate_issue_records(doc, "warnings", result)
    _validate_issue_records(doc, "errors", result)
    _validate_record_shapes(doc, result)
    objects, _ = _collect_ids(doc, result)
    _validate_references(doc, objects, result)
    _validate_typed_references(doc, result)
    _validate_wire_endpoints(doc, objects, result)
    _validate_terminal_ownership(doc, objects, result)
    _validate_owner_cycles(objects, result)

    if doc.get("ok") is True:
        fatal_errors = [item for item in _items(doc, "errors") if item.get("fatal") is True]
        if fatal_errors:
            result.errors.append(
                _issue("LVGRAPH_OK_WITH_FATAL_ERROR", "$.ok", "ok cannot be true when a fatal error is present")
            )
    elif doc.get("ok") is False and not _items(doc, "errors"):
        result.warnings.append(
            _issue("LVGRAPH_FAILED_WITHOUT_ERROR", "$.errors", "ok is false but no structured error was provided")
        )
    return result


def parse_lvgraph_json(text: str, *, strict: bool = True) -> dict[str, Any]:
    """Decode one LVGraph result string and optionally enforce validation."""

    try:
        value = json.loads(text)
    except (TypeError, ValueError) as exc:
        result = GraphValidationResult(
            errors=[_issue("LVGRAPH_INVALID_JSON", "$", str(exc))]
        )
        if strict:
            raise LVGraphValidationError(result) from exc
        return {"_validation": result.to_dict()}
    result = validate_lvgraph_document(value)
    if strict and not result.valid:
        raise LVGraphValidationError(result)
    if not result.valid:
        if isinstance(value, dict):
            value = dict(value)
            value["_validation"] = result.to_dict()
        else:
            value = {"_raw": value, "_validation": result.to_dict()}
    return value
