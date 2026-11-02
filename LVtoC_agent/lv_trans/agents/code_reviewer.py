"""Rules-first generated-code reviewer with an optional bounded LLM pass."""

from __future__ import annotations

import json
import re
from typing import Any

from ..pipeline.validate import validate_python_source
from .contracts import (
    CodeReviewRequest,
    CodeReviewResult,
    DiagnosticSeverity,
    ReviewFinding,
    ReviewVerdict,
)

_SYSTEM = """Review generated LabVIEW conversion code against the supplied interface and deterministic checks.
Return JSON only: {"verdict":"pass|warn|fail","semantic_fidelity_score":0-100,"maintainability_score":0-100,"confidence":0-1,"findings":[{"code":"...","severity":"info|warning|error","message":"...","line":null,"confidence":0-1}]}.
Do not request a full rewrite. Report only concrete, source-grounded findings."""


class CodeReviewAgent:
    def __init__(self, ai_client: Any = None):
        self.ai_client = ai_client

    def review(self, request: CodeReviewRequest, *, use_llm: bool = True) -> CodeReviewResult:
        rules = self._rules_review(request)
        if not use_llm or self.ai_client is None or not getattr(self.ai_client, "enabled", False):
            return rules
        payload = {
            "vi_name": request.vi_name,
            "target": request.target,
            "interface": request.interface,
            "rule_checks": list(request.rule_checks),
            "quality_report": request.quality_report,
            "lowering_report": request.lowering_report,
            "source": request.source[:24000],
        }
        try:
            data = self.ai_client.chat_json(_SYSTEM, json.dumps(payload, ensure_ascii=False))
            llm = _result_from_payload(data)
        except Exception:
            return rules
        findings = _dedupe_findings([*rules.findings, *llm.findings])
        verdict = _max_verdict(rules.verdict, llm.verdict)
        return CodeReviewResult(
            verdict=verdict,
            findings=findings[:20],
            semantic_fidelity_score=llm.semantic_fidelity_score,
            maintainability_score=llm.maintainability_score,
            source="rules+ai",
            confidence=llm.confidence,
        )

    @staticmethod
    def _rules_review(request: CodeReviewRequest) -> CodeReviewResult:
        findings: list[ReviewFinding] = []
        source = request.source
        if request.target.lower() == "python":
            syntax = validate_python_source(source, label=request.vi_name)
            if not syntax.get("syntax_ok"):
                findings.append(
                    ReviewFinding(
                        code="python_syntax",
                        severity=DiagnosticSeverity.ERROR,
                        message=str(syntax.get("error", "Python syntax check failed")),
                    )
                )
        elif source.count("{") != source.count("}"):
            findings.append(
                ReviewFinding(
                    code="c_unbalanced_braces",
                    severity=DiagnosticSeverity.ERROR,
                    message="C source has unbalanced braces",
                )
            )
        patterns = [
            (r"\bter_[0-9A-Fa-f]+\b", "terminal_residual", "Generated terminal identifier remains", DiagnosticSeverity.ERROR),
            (r"\bctl_\w+\.t\b", "control_terminal_residual", "Control terminal scaffold remains", DiagnosticSeverity.ERROR),
            (r"raise\s+NotImplementedError\(", "unlowered_stub", "Generated code still contains an honest unlowered stub", DiagnosticSeverity.WARNING),
            (r"\bNone\s*\[", "none_subscript", "Generated code indexes None", DiagnosticSeverity.ERROR),
        ]
        for pattern, code, message, severity in patterns:
            match = re.search(pattern, source)
            if match:
                findings.append(
                    ReviewFinding(
                        code=code,
                        severity=severity,
                        message=message,
                        line=source.count("\n", 0, match.start()) + 1,
                    )
                )
        for check in request.rule_checks:
            if not check.get("ok", False):
                findings.append(
                    ReviewFinding(
                        code="rule_{}".format(check.get("item", "failed")),
                        severity=DiagnosticSeverity.WARNING,
                        message="Deterministic validation failed: {}".format(check.get("item", "unknown")),
                    )
                )
        verdict = ReviewVerdict.PASS
        if any(item.severity == DiagnosticSeverity.ERROR for item in findings):
            verdict = ReviewVerdict.FAIL
        elif findings:
            verdict = ReviewVerdict.WARN
        penalty = sum(20 if item.severity == DiagnosticSeverity.ERROR else 7 for item in findings)
        score = max(0.0, 100.0 - penalty)
        return CodeReviewResult(
            verdict=verdict,
            findings=_dedupe_findings(findings),
            semantic_fidelity_score=score,
            maintainability_score=score,
            source="rules",
            confidence=1.0,
        )


def _result_from_payload(value: object) -> CodeReviewResult:
    data = value if isinstance(value, dict) else {}
    try:
        verdict = ReviewVerdict(str(data.get("verdict", "warn")).lower())
    except ValueError:
        verdict = ReviewVerdict.WARN
    findings = []
    for raw in list(data.get("findings") or [])[:20]:
        if not isinstance(raw, dict):
            continue
        try:
            severity = DiagnosticSeverity(str(raw.get("severity", "warning")).lower())
        except ValueError:
            severity = DiagnosticSeverity.WARNING
        findings.append(
            ReviewFinding(
                code=str(raw.get("code", "ai_review")),
                severity=severity,
                message=str(raw.get("message", ""))[:500],
                line=int(raw["line"]) if isinstance(raw.get("line"), int) else None,
                confidence=float(raw.get("confidence", 0.5)),
            )
        )
    return CodeReviewResult(
        verdict=verdict,
        findings=findings,
        semantic_fidelity_score=float(data.get("semantic_fidelity_score", 0.0)),
        maintainability_score=float(data.get("maintainability_score", 0.0)),
        source="ai",
        confidence=float(data.get("confidence", 0.0)),
    )


def _dedupe_findings(values: list[ReviewFinding]) -> list[ReviewFinding]:
    seen = set()
    result = []
    for item in values:
        key = (item.code, item.line, item.message)
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _max_verdict(first: ReviewVerdict, second: ReviewVerdict) -> ReviewVerdict:
    rank = {ReviewVerdict.PASS: 0, ReviewVerdict.WARN: 1, ReviewVerdict.FAIL: 2}
    return first if rank[first] >= rank[second] else second


from ..common.native_snapshot import capture_native_namespace as _capture_retry_policy

_RETRY_POLICY_NATIVE = _capture_retry_policy(globals())
