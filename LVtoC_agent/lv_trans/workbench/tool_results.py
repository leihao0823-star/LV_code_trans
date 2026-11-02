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
from ..agent.tool_definitions import TOOL_DEFINITIONS
from ..agent.tool_results import decode_tool_result

INSPECT_TOOLS = frozenset(item.name for item in TOOL_DEFINITIONS if item.artifact_role == "inspect")
CONVERT_TOOLS = frozenset(item.name for item in TOOL_DEFINITIONS if item.artifact_role == "convert")
TRUSTED_TOOLS = INSPECT_TOOLS | CONVERT_TOOLS
_PROOF_STATES = frozenset({
    "passed", "failed", "not_run", "not_verified", "succeeded", "degraded",
    "success", "unknown", "not_required", "skipped", "not_configured",
    "ok", "complete", "error", "invalid", "failure", "partial", "unsupported",
})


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
    for stage in ("status", "contract", "code_review", "lowering", "syntax", "compile", "runtime", "behavior"):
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
    """Shared operation interpretation; no execution or publication rights."""
    return decode_tool_result(name, result).operation_status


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
        if kind == "code" and proof_summary(proof).get("code_review") not in ("passed", "degraded"):
            return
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
