"""Explicit auto-fallback and dual-run extraction policies."""

from __future__ import annotations

from typing import Any, Callable

from .models import ExtractionArtifact, ExtractionRequest, ProviderAttempt
from .provider import ExtractionProvider


_NO_FALLBACK_CODES = {
    "CANCELED",
    "VI_NOT_FOUND",
    "LV_PASSWORD",
    "LV_BLOCKING_DIALOG",
}


def _attempt(artifact: ExtractionArtifact) -> ProviderAttempt:
    return ProviderAttempt(
        provider=artifact.provider,
        ok=artifact.ok,
        errors=list(artifact.errors),
        warnings=list(artifact.warnings),
        diagnostics=dict(artifact.diagnostics),
    )


def _is_canceled(artifact: ExtractionArtifact) -> bool:
    return any(
        isinstance(issue, dict) and issue.get("code") == "CANCELED"
        for issue in artifact.errors
    )


def default_should_fallback(artifact: ExtractionArtifact) -> bool:
    """Fallback only for frontend/contract failures, never user/target failures."""

    codes = {
        str(issue.get("code", ""))
        for issue in artifact.errors
        if isinstance(issue, dict)
    }
    return not bool(codes & _NO_FALLBACK_CODES)


class AutoFallbackProvider:
    """Run a primary frontend, then an explicit fallback when policy allows."""

    name = "auto"

    def __init__(
        self,
        primary: ExtractionProvider,
        fallback: ExtractionProvider,
        *,
        should_fallback: Callable[[ExtractionArtifact], bool] = default_should_fallback,
    ):
        self.primary = primary
        self.fallback = fallback
        self.should_fallback = should_fallback

    def extract(self, request: ExtractionRequest) -> ExtractionArtifact:
        primary = self.primary.extract(request)
        primary_attempt = _attempt(primary)
        if primary.ok or not self.should_fallback(primary):
            primary.attempts = [primary_attempt]
            return primary

        fallback = self.fallback.extract(request)
        fallback.attempts = [primary_attempt, _attempt(fallback)]
        fallback.fallback_used = True
        fallback.fallback_reason = "; ".join(
            str(issue.get("code") or issue.get("message") or "frontend failure")
            for issue in primary.errors
            if isinstance(issue, dict)
        ) or "primary frontend failed"
        fallback.diagnostics = {
            **fallback.diagnostics,
            "primary_provider": primary.provider,
            "primary_errors": list(primary.errors),
        }
        return fallback


class DualExtractionProvider:
    """Run both frontends while selecting exactly one artifact for production."""

    name = "dual"

    def __init__(
        self,
        first: ExtractionProvider,
        second: ExtractionProvider,
        *,
        selected_provider: str,
        compare: Callable[[ExtractionArtifact, ExtractionArtifact], Any] | None = None,
    ):
        self.first = first
        self.second = second
        self.selected_provider = selected_provider
        self.compare = compare

    def extract(self, request: ExtractionRequest) -> ExtractionArtifact:
        first = self.first.extract(request)
        if _is_canceled(first):
            first.attempts = [_attempt(first)]
            return first
        second = self.second.extract(request)
        if _is_canceled(second):
            second.attempts = [_attempt(first), _attempt(second)]
            return second
        by_name = {first.provider: first, second.provider: second}
        if self.selected_provider not in by_name:
            raise ValueError(
                f"selected provider {self.selected_provider!r} was not run: {sorted(by_name)}"
            )
        selected = by_name[self.selected_provider]
        selected.attempts = [_attempt(first), _attempt(second)]
        if self.compare is not None:
            try:
                comparison = self.compare(first, second)
                if hasattr(comparison, "to_dict"):
                    comparison = comparison.to_dict()
                selected.diagnostics = {
                    **selected.diagnostics,
                    "dual_comparison": comparison,
                }
            except Exception as exc:
                selected.diagnostics = {
                    **selected.diagnostics,
                    "dual_comparison_error": f"{type(exc).__name__}: {exc}",
                }
        return selected
