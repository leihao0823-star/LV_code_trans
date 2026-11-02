"""Constrained LLM code optimizer that proposes hash-checked patches."""

from __future__ import annotations

import json
from typing import Any

from ..patch.llm_patch import CodePatch, PatchKind, PatchPlan, apply_patches
from .contracts import (
    AgentDiagnostic,
    AgentStatus,
    CodeOptimizationRequest,
    CodeOptimizationResult,
    DiagnosticSeverity,
)

_SYSTEM = """You optimize generated LabVIEW conversion code conservatively.
Return JSON only with this shape:
{"patches":[{"kind":"replace_node|replace_function|insert_state|add_import","target":"exact unique source text","content":"replacement text","reason":"..."}],"improvements":["..."]}
Rules: preserve the public signature and behavior; never rewrite the whole file; every target must be copied exactly from the supplied source; use at most the requested changed-line budget."""


class CodeOptimizerAgent:
    def __init__(self, ai_client: Any = None):
        self.ai_client = ai_client

    @property
    def enabled(self) -> bool:
        return bool(self.ai_client is not None and getattr(self.ai_client, "enabled", False))

    def optimize(self, request: CodeOptimizationRequest) -> CodeOptimizationResult:
        if not self.enabled:
            return CodeOptimizationResult(status=AgentStatus.SKIPPED)
        payload = {
            "vi_name": request.vi_name,
            "target": request.target,
            "baseline_sha256": request.baseline_sha256,
            "interface": request.interface,
            "quality_report": request.quality_report,
            "lowering_report": request.lowering_report,
            "max_changed_lines": request.max_changed_lines,
            "source": request.baseline_source[:24000],
        }
        try:
            value = self.ai_client.chat_json(
                _SYSTEM,
                json.dumps(payload, ensure_ascii=False),
            )
            plan = _plan_from_payload(value, request)
            if not plan.patches:
                return CodeOptimizationResult(
                    status=AgentStatus.SKIPPED,
                    patch_plan=plan.to_dict(),
                    claimed_improvements=list(value.get("improvements") or []),
                )
            candidate = apply_patches(request.baseline_source, plan)
            changed_lines = _changed_lines(request.baseline_source, candidate)
            return CodeOptimizationResult(
                status=AgentStatus.SUCCEEDED,
                candidate_source=candidate,
                patch_plan=plan.to_dict(),
                claimed_improvements=[str(item) for item in value.get("improvements") or []][:8],
                changed_lines=changed_lines,
            )
        except Exception as exc:
            return CodeOptimizationResult(
                status=AgentStatus.FAILED,
                diagnostics=[
                    AgentDiagnostic(
                        code="optimizer_failed",
                        stage="optimize",
                        severity=DiagnosticSeverity.WARNING,
                        message="{}: {}".format(type(exc).__name__, exc),
                    )
                ],
            )


def _plan_from_payload(value: object, request: CodeOptimizationRequest) -> PatchPlan:
    data = value if isinstance(value, dict) else {}
    patches = []
    for raw in list(data.get("patches") or [])[:20]:
        if not isinstance(raw, dict):
            continue
        try:
            kind = PatchKind(str(raw.get("kind", "")))
        except ValueError:
            continue
        target = str(raw.get("target", ""))
        content = str(raw.get("content", ""))
        if kind != PatchKind.ADD_IMPORT and not target:
            continue
        patches.append(
            CodePatch(
                kind=kind,
                target=target,
                content=content,
                reason=str(raw.get("reason", "")),
            )
        )
    return PatchPlan(
        vi_path=request.vi_name,
        baseline_sha256=request.baseline_sha256,
        max_changed_lines=request.max_changed_lines,
        patches=patches,
    )


def _changed_lines(before: str, after: str) -> int:
    before_lines = before.splitlines()
    after_lines = after.splitlines()
    shared = min(len(before_lines), len(after_lines))
    changed = sum(1 for index in range(shared) if before_lines[index] != after_lines[index])
    return changed + abs(len(before_lines) - len(after_lines))


from ..common.native_snapshot import capture_native_namespace as _capture_ai_reentry
_AI_REENTRY_NATIVE = _capture_ai_reentry(globals())
