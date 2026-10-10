"""Trusted desktop result adapter: explicit fields only, never text/path discovery.

Only production registry.execute calls the artifact sink after the legacy permission
checks. Callback dictionaries can describe tool status, but cannot register files.
Generated files and target proof stages remain independent of operation status.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Tuple

from ..artifacts import ArtifactProof

INSPECT_TOOLS = frozenset({"inspect_vi", "inspect_vi_batch", "inspect_vi_folder"})
CONVERT_TOOLS = frozenset({"convert_vi", "convert_vi_batch", "convert_vi_folder"})
TRUSTED_TOOLS = INSPECT_TOOLS | CONVERT_TOOLS
_PROOF_STATES = frozenset({
    "passed", "failed", "not_run", "not_verified", "succeeded", "degraded",
    "success", "unknown", "not_required", "skipped", "not_configured",
    "ok", "complete", "error", "invalid", "failure", "partial", "unsupported",
})
_TARGET_STATES = frozenset({"succeeded", "degraded", "not_verified", "failed"})


def _mapping(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> List[Dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def proof_summary(value: Any) -> Dict[str, Any]:
    """Whitelist scalars; never persist paths, reasons, source or exception text."""

    value = _mapping(value)
    summary: Dict[str, Any] = {}
    if isinstance(value.get("generated"), bool):
        summary["generated"] = value["generated"]
    for stage in ("status", "contract", "lowering", "syntax", "compile", "runtime", "behavior"):
        state = value.get(stage)
        # The real pipeline contract is {status, ...}; retain only its scalar
        # status, never diagnostics/reasons/paths from that structured evidence.
        if isinstance(state, dict):
            state = state.get("status")
        if isinstance(state, bool):
            state = "passed" if state else "failed"
        if isinstance(state, str) and state.lower() in _PROOF_STATES:
            summary[stage] = state.lower()
    return summary


def normalize_tool_status(name: str, result: Any) -> str:
    """No error is not success; only explicit operation/target facts qualify."""

    value = _mapping(result)
    if value.get("canceled") is True:
        return "canceled"
    if value.get("error") or value.get("errors") or value.get("ok") is False:
        return "failed"
    if name == "read_vi_section":
        total = value.get("total_chars")
        return "succeeded" if type(total) is int and total > 0 else "failed"
    if value.get("ok") is not True:
        return "failed"
    if any(type(value.get(key)) is int and value[key] > 0
           for key in ("failed", "parse_failed")):
        return "failed"
    degraded = value.get("degraded") is True
    if name in CONVERT_TOOLS:
        target = value.get("target")
        if target not in ("python", "c"):
            return "failed"
        members = _items(value.get("dependency_results")) or _items(value.get("results"))
        # Batch envelopes have no root artifact; each returned member has its own.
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
            proof = ArtifactProof.from_dict(target, artifact, check_files=False)
            if status == "failed" or artifact.get("status") == "failed" or proof.status.value == "failed":
                return "failed"
            if status not in _TARGET_STATES or status in {"degraded", "not_verified"}:
                degraded = True
            degraded = (degraded or member.get("degraded") is True
                        or proof.status.value != "succeeded")
    else:
        for member in _items(value.get("results")):
            if member.get("canceled") is True:
                return "canceled"
            if member.get("ok") is not True or member.get("errors") or member.get("error"):
                return "failed"
            degraded = degraded or member.get("degraded") is True
    return "degraded" if degraded else "succeeded"


@dataclass(frozen=True)
class ToolArtifact:
    backend_path: str
    target: str
    kind: str
    proof: Dict[str, Any]


@dataclass(frozen=True)
class TrustedToolResult:
    tool_name: str
    output_root: str
    status: str
    artifacts: Tuple[ToolArtifact, ...]


def adapt_tool_result(name: str, result: Any, *, output_root: str, target: str = "") -> TrustedToolResult:
    """Called only on a real registry result; root/target come from its policy.

    Known shapes: inspect logic_tree, batch results/agent_parse; convert root and
    dependency_results, validation.artifacts.{python,c}, requested_artifact, and
    validation.c_files. Do not open reports to discover additional paths.
    """

    value = _mapping(result)
    status = normalize_tool_status(name, value)
    artifacts: List[ToolArtifact] = []
    if name not in TRUSTED_TOOLS:
        return TrustedToolResult(name, output_root, status, ())
    if name in CONVERT_TOOLS and (target not in ("python", "c") or value.get("target") != target):
        return TrustedToolResult(name, output_root, "failed", ())

    def add(path: Any, kind: str, language: str = "", proof: Any = None) -> None:
        if not isinstance(path, str) or not path or not Path(path).is_absolute():
            return
        suffix = Path(path).suffix.lower()
        allowed = {".py"} if language == "python" and kind == "code" else (
            {".c", ".h"} if language == "c" and kind == "code" else {".json", ".md", ".txt"}
        )
        if suffix in allowed:
            artifacts.append(ToolArtifact(path, language, kind, proof_summary(proof)))

    def reports(item: Dict[str, Any]) -> None:
        for field in ("report_file", "agent_report_file", "record_file", "ir_file"):
            add(item.get(field), "report")
        tree = _mapping(item.get("logic_tree"))
        add(tree.get("logic_tree_file"), "report")
        parsed = _mapping(item.get("agent_parse"))
        for field in ("ir_file", "summary_file"):
            add(parsed.get(field), "report")

    def conversion(item: Dict[str, Any]) -> None:
        # Single's source_file is always Python, even for a C request.
        validation = _mapping(item.get("validation"))
        languages = _mapping(validation.get("artifacts"))
        requested = _mapping(item.get("requested_artifact"))
        python_proof = languages.get("python", requested if target == "python" else {})
        add(item.get("source_file"), "code", "python", python_proof)
        for language in ("python", "c"):
            proof = _mapping(languages.get(language))
            add(proof.get("source_file"), "code", language, proof)
            if language == "c":
                add(proof.get("header_file"), "code", language, proof)
            add(proof.get("report_file"), "report", language, proof)
        add(requested.get("source_file"), "code", target, requested)
        if target == "c":
            add(requested.get("header_file"), "code", target, requested)
        add(requested.get("report_file"), "report", target, requested)
        c_files = validation.get("c_files")
        if target == "c" and isinstance(c_files, list):
            for path in c_files:
                add(path, "code", "c", languages.get("c", requested))

    reports(value)
    if name in CONVERT_TOOLS:
        conversion(value)
    # These arrays are trusted structured fields, not recursive dictionary scans.
    members = _items(value.get("results")) + _items(value.get("dependency_results"))
    for member in members:
        reports(member)
        if name in CONVERT_TOOLS:
            conversion(member)
    return TrustedToolResult(name, output_root, status, tuple(artifacts))
