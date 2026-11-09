"""Internal tool result contracts. Observations never grant execution or file rights."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Tuple


_TARGET_STATES = frozenset({"succeeded", "degraded", "not_verified", "failed"})


def result_schema(definition) -> Dict[str, Any]:
    """Detached schema for the dispatch-selected legacy wire profile.

    Extensions remain compatible data. They are never searched recursively for
    artifacts, status, permissions, or a different schema selector.
    """
    strings = {"type": "array", "items": {"type": "string"}}
    diagnostics = {"type": ["array", "object", "string", "null"]}
    member = {
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"}, "canceled": {"type": "boolean"},
            "degraded": {"type": "boolean"}, "terminal_failure": {"type": "boolean"},
            "error": diagnostics, "errors": diagnostics,
            "target": {"type": "string"}, "vi_path": {"type": "string"},
            "source_file": {"type": "string"}, "requested_target_status": {"type": "string"},
            "requested_artifact": {"type": "object"},
            "validation": {"type": "object"},
        },
        "additionalProperties": True,
    }
    properties = {
        "tool": {"type": "string"}, "ok": {"type": "boolean"},
        "error": diagnostics, "errors": diagnostics, "warnings": diagnostics,
        "error_codes": strings, "diagnostics": diagnostics,
        "canceled": {"type": "boolean"}, "degraded": {"type": "boolean"},
        "terminal_failure": {"type": "boolean"},
        "skipped_due_to_budget": {"type": "boolean"},
        "skipped_due_to_labview_instability": {"type": "boolean"},
        "labview_circuit_open": {"type": "boolean"},
        "reused_in_current_turn": {"type": "boolean"},
        "target": {"type": "string"}, "vi_path": {"type": "string"},
        "folder_path": {"type": "string"}, "vi_paths": strings,
        "results": {"type": "array", "items": member},
        "dependency_results": {"type": "array", "items": member},
        "note": {"type": "string"}, "output_dir": {"type": "string"},
        "report_file": {"type": "string"}, "record_file": {"type": "string"},
        "source_file": {"type": "string"}, "generated_source": {"type": "string"},
        "c_sources": {"type": "object"}, "validation": {"type": "object"},
        "requested_artifact": {"type": "object"},
        "requested_target_status": {"type": "string"},
        "delivery": {"type": "object"},
        "logic_tree": {"type": "object"}, "agent_parse": {"type": "object"},
        "pseudo_code": {"type": ["string", "object"]},
        "pseudo_outline": {"type": ["string", "array"]},
        "pseudo_total_chars": {"type": "integer"},
        "subvi_info": {"type": ["string", "object"]},
        "subvi_paths": strings,
        "labview_dialog_notices": {"type": "array"},
        "auto_grants": {"type": "array"}, "path_resolutions": {"type": "array"},
    }
    for name in ("total_files", "processed_files", "succeeded", "failed",
                 "parse_failed", "omitted_from_response"):
        properties[name] = {"type": "integer"}
    if definition.path_kind == "section":
        properties.update(total_chars={"type": "integer"}, offset={"type": "integer"},
                          returned_chars={"type": "integer"}, next_offset={"type": "integer"},
                          section_text={"type": "string"}, eof={"type": "boolean"},
                          coverage={"type": "object"})
    stage = {"type": ["string", "boolean", "object", "null"]}
    proof = {"type": "object", "additionalProperties": True, "properties": {
        "target": {"type": "string"}, "status": {"type": "string"},
        "generated": {"type": "boolean"}, "source_file": {"type": "string"},
        "header_file": {"type": "string"}, "report_file": {"type": "string"},
        "require_runtime": {"type": "boolean"}, "require_behavior": {"type": "boolean"},
        **{name: stage for name in ("contract", "syntax", "lowering", "compile", "runtime", "behavior")},
    }}
    unit = {"type": "object", "additionalProperties": True, "properties": {
        "status": {"type": "string"}, "target": {"type": "string"},
        "component_id": {"type": "string"}, "reasons": strings,
        "publication_ref": {"type": "string"}, "artifact_ids": strings,
    }}
    delivery = {"type": "object", "additionalProperties": True, "properties": {
        "status": {"type": "string"}, "delivery_status": {"type": "string"},
        "schema": {"type": "string"}, "artifact_ids": strings,
        "units": {"type": "array", "items": unit},
    }}
    validation = {"type": "object", "additionalProperties": True, "properties": {
        "artifacts": {"type": "object", "additionalProperties": True,
                      "properties": {"python": proof, "c": proof}},
        "c_files": strings, "delivery": delivery,
    }}
    properties.update(
        requested_artifact=proof, validation=validation, delivery=delivery,
        batch_dir={"type": "string"}, agent_report_file={"type": "string"},
        recursive={"type": "boolean"}, parallelism={"type": "object"},
        degraded_files={"type": "integer"}, ast_ops={"type": "integer"},
        steps=strings, subvi_dependencies=strings, syntax_ok={"type": ["boolean", "null"]},
        lowering_status={"type": "string"},
        vi_paths_auto_granted={"type": "integer"}, vi_access_notices=strings,
        vi_paths_resolved_from_subvi_memory={"type": "integer"},
        vi_path_resolution_notices=strings,
        labview_dialogs_auto_closed={"type": "integer"})
    member["properties"].update(requested_artifact=proof, validation=validation)
    # A failure can precede extraction and therefore has no success-only fields.
    # Budget/phase/circuit envelopes also need no producer output.
    alternatives = [
        {"required": ["ok"], "properties": {"ok": {"const": False}}},
        {"required": ["error"]},
        {"required": ["errors"]},
        {"required": ["canceled"], "properties": {"canceled": {"const": True}}},
        {"required": ["skipped_due_to_budget"],
         "properties": {"skipped_due_to_budget": {"const": True}}},
    ]
    normal = ["total_chars"] if (
        definition.path_kind == "section") else ["ok"]
    alternatives.append({"required": normal})
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:lv-trans:tool-result:" + definition.result_profile,
        "title": definition.name + " result (compatible wire profile)",
        "type": "object", "properties": properties, "anyOf": alternatives,
        "additionalProperties": True,
        "description": (
            "Dispatch-selected profile. Batch member arrays may be truncated summaries; "
            "counts do not prove member completeness. Root delivery claims are data, not "
            "publication rights. Extensions retain legacy values without interpretation."),
    }


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _items(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _matches(value, kind):
    return ((kind == "object" and isinstance(value, dict))
            or (kind == "array" and isinstance(value, list))
            or (kind == "string" and isinstance(value, str))
            or (kind == "boolean" and type(value) is bool)
            or (kind == "integer" and type(value) is int)
            or (kind == "number" and type(value) in (int, float))
            or (kind == "null" and value is None))


def _schema_issues(value, schema, path="result"):
    if not isinstance(value, dict):
        return (path + ":object_required",)
    issues = []
    for key, spec in schema["properties"].items():
        if key not in value:
            continue
        kinds = spec.get("type", ())
        kinds = (kinds,) if isinstance(kinds, str) else kinds
        item = value[key]
        if kinds and not any(_matches(item, kind) for kind in kinds):
            issues.append(path + "." + key + ":type")
        elif isinstance(item, dict) and "properties" in spec:
            issues.extend(_schema_issues(item, spec, path + "." + key))
        elif isinstance(item, list) and "items" in spec:
            child = spec["items"]
            for index, element in enumerate(item):
                childpath = path + "." + key + "[" + str(index) + "]"
                if child.get("type") == "object":
                    issues.extend(_schema_issues(element, child, childpath))
                elif not _matches(element, child["type"]):
                    issues.append(childpath + ":type")
    if "anyOf" in schema:
        def fits(branch):
            return (all(key in value for key in branch.get("required", ()))
                    and all("const" not in spec or value.get(key) is spec["const"]
                            for key, spec in branch.get("properties", {}).items()))
        if not any(fits(branch) for branch in schema["anyOf"]):
            issues.append(path + ":unknown_result_shape")
    return tuple(issues)


def _operation_status(name, value, converts):
    if value.get("canceled") is True:
        return "canceled"
    if value.get("error") or value.get("errors") or value.get("ok") is False:
        return "failed"
    if value.get("skipped_due_to_budget") is True:
        return "degraded"
    if name == "read_vi_section":
        total = value.get("total_chars")
        if type(total) is not int or total <= 0:
            return "failed"
        return "degraded" if value.get("degraded") is True else "succeeded"
    if value.get("ok") is not True:
        return "failed"
    if any(type(value.get(key)) is int and value[key] > 0
           for key in ("failed", "parse_failed")):
        return "failed"
    degraded = value.get("degraded") is True
    if converts:
        from ..artifacts import ArtifactProof
        target = value.get("target")
        if target not in ("python", "c"):
            return "failed"
        members = _items(value.get("dependency_results")) or _items(value.get("results"))
        if "requested_artifact" in value or "requested_target_status" in value or not members:
            members = [value] + members
        for member in members:
            if member.get("canceled") is True:
                return "canceled"
            if (member.get("ok") is not True or member.get("errors") or member.get("error")
                    or member.get("target", target) != target):
                return "failed"
            artifact = _mapping(member.get("requested_artifact"))
            status = member.get("requested_target_status", artifact.get("status"))
            # ArtifactProof only examines these facts. Preserve unknown wire
            # extensions without copying them or invoking their copy hooks.
            facts = {key: artifact[key] for key in
                     ("target", "generated", "source_file", "header_file",
                      "require_runtime", "require_behavior") if key in artifact}
            for stage in ("contract", "syntax", "lowering", "compile", "runtime", "behavior"):
                if stage in artifact:
                    item = artifact[stage]
                    facts[stage] = {"status": item.get("status")} if isinstance(item, dict) else item
            proof = ArtifactProof.from_dict(target, facts, check_files=False)
            if status == "failed" or artifact.get("status") == "failed" or proof.status.value == "failed":
                return "failed"
            if status not in _TARGET_STATES or status in {"degraded", "not_verified"}:
                degraded = True
            degraded = degraded or member.get("degraded") is True or proof.status.value != "succeeded"
    else:
        for member in _items(value.get("results")):
            if member.get("canceled") is True:
                return "canceled"
            if member.get("ok") is not True or member.get("errors") or member.get("error"):
                return "failed"
            degraded = degraded or member.get("degraded") is True
    return "degraded" if degraded else "succeeded"


@dataclass(frozen=True)
class ToolResultView:
    """Borrowed wire object plus internal interpretation; not immutable evidence."""
    tool_name: str
    profile: str
    operation_status: str
    disposition: str
    terminal_failure: bool
    canceled: bool
    session_invalid: bool
    circuit_open: bool
    schema_issues: Tuple[str, ...]
    raw: Any = field(repr=False, compare=False)

    @property
    def adapter_called(self):
        return self.disposition == "returned"


def decode_tool_result(dispatch_name, raw, *, origin="returned"):
    """Select solely by the actual dispatch name and host-local control branch.

    This function never calls a provider, consumes a publication attempt, opens
    a file, grants permission, or searches extension data for artifacts.
    """
    from .tool_definitions import TOOL_DEFINITIONS_BY_NAME
    definition = TOOL_DEFINITIONS_BY_NAME.get(dispatch_name)
    value = _mapping(raw)
    if definition is None:
        return ToolResultView(dispatch_name, "unsupported", "failed", origin,
                              bool(value.get("terminal_failure")) if origin == "returned" else False,
                              value.get("canceled") is True, False, False, ("unknown_tool",), raw)
    schema = result_schema(definition)
    issues = _schema_issues(raw, schema)
    status = ("canceled" if value.get("canceled") is True else "failed") if issues else (
        _operation_status(dispatch_name, value, definition.writes_code))
    # Explicit failures/cancellation outrank control hints. Neither can be
    # upgraded by extensions, a returned profile, or a claimed target status.
    disposition = origin
    if origin == "returned" and value.get("skipped_due_to_budget") is True:
        disposition = "budget_skipped"
    if origin in ("budget_skipped", "phase_rejected", "circuit_blocked") and status == "succeeded":
        status = "degraded" if origin == "budget_skipped" else "failed"
    return ToolResultView(dispatch_name, definition.result_profile, status, disposition,
                          bool(value.get("terminal_failure")) if origin == "returned" else False,
                          value.get("canceled") is True,
                          any(row.get("session_valid") is False for row in _items(value.get("diagnostics"))),
                          value.get("labview_circuit_open") is True, issues, raw)


def session_instability_reason(result):
    """The existing COM session circuit interpretation, with no host access."""
    diagnostics = result.get("diagnostics", [])
    if isinstance(diagnostics, list) and any(
            isinstance(row, dict) and row.get("session_valid") is False for row in diagnostics):
        return "结构化诊断表明 LabVIEW COM 会话失效；已停止新的读取"
    values = []
    for key in ("error", "note"):
        value = result.get(key)
        if value:
            values.append(str(value))
    for key in ("errors", "error_codes", "labview_dialog_notices"):
        value = result.get(key)
        if isinstance(value, list):
            values.extend(str(item) for item in value)
    joined = "\n".join(values).casefold()
    if "authentication" in joined or "enter password" in joined:
        return "检测到 LabVIEW Authentication/Password 模态窗口"
    if "com_timeout" in joined:
        return "检测到 LabVIEW COM_TIMEOUT，当前 COM 会话可能已失效"
    if "com_disconnected" in joined or "lv_session_unhealthy" in joined:
        return "LabVIEW COM 会话失效或已断开；已停止新的读取"
    if "blockingdialogerror" in joined:
        return "检测到 LabVIEW 阻塞对话框，当前 COM 会话可能已失效"
    return ""
