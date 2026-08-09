"""Source-neutral extraction contracts for Advisor and LVGraph frontends."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


LVGRAPH_SCHEMA = "com.lvgraph.vi-graph"
LVGRAPH_SCHEMA_VERSION = "0.1.0"
SUPPORTED_LVGRAPH_SCHEMA_MAJOR = 0


class ExtractorMode(str, Enum):
    """Frontend selection policy used by later CLI and batch integration."""

    ADVISOR = "advisor"
    LVGRAPH = "lvgraph"
    AUTO = "auto"
    DUAL = "dual"

    @classmethod
    def parse(cls, value: object) -> "ExtractorMode":
        raw = str(value or cls.ADVISOR.value).strip().lower()
        try:
            return cls(raw)
        except ValueError as exc:
            choices = ", ".join(mode.value for mode in cls)
            raise ValueError(f"extractor must be one of: {choices}") from exc


@dataclass(frozen=True)
class ExtractionRequest:
    """One frontend request without target-language or codegen concerns."""

    vi_path: Path
    need_pic: bool = False
    options: dict[str, Any] = field(default_factory=dict)

    @property
    def resolved_vi_path(self) -> Path:
        return self.vi_path.resolve()


@dataclass
class ProviderAttempt:
    """Observable result of trying one extraction frontend."""

    provider: str
    ok: bool
    errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    elapsed_seconds: float | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ExtractionArtifact:
    """Common envelope carried across legacy pseudo and structured graphs."""

    vi_path: str
    provider: str
    ok: bool
    pseudo_code: str = ""
    subvi_info: str = ""
    graph: dict[str, Any] | None = None
    raw_graph_json: str = ""
    graph_schema_version: str = ""
    warnings: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    attempts: list[ProviderAttempt] = field(default_factory=list)
    fallback_used: bool = False
    fallback_reason: str = ""
    diagnostics: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def advisor(
        cls,
        vi_path: str | Path,
        *,
        pseudo_code: str,
        subvi_info: str = "",
        warnings: list[dict[str, Any]] | None = None,
        errors: list[dict[str, Any]] | None = None,
    ) -> "ExtractionArtifact":
        issue_errors = list(errors or [])
        return cls(
            vi_path=str(Path(vi_path).resolve()),
            provider=ExtractorMode.ADVISOR.value,
            ok=bool(pseudo_code) and not issue_errors,
            pseudo_code=pseudo_code,
            subvi_info=subvi_info,
            warnings=list(warnings or []),
            errors=issue_errors,
        )

    @classmethod
    def lvgraph(
        cls,
        vi_path: str | Path,
        *,
        graph: dict[str, Any],
        raw_graph_json: str = "",
    ) -> "ExtractionArtifact":
        return cls(
            vi_path=str(Path(vi_path).resolve()),
            provider=ExtractorMode.LVGRAPH.value,
            ok=bool(graph.get("ok")),
            graph=graph,
            raw_graph_json=raw_graph_json,
            graph_schema_version=str(graph.get("schema_version", "")),
            warnings=list(graph.get("warnings") or []),
            errors=list(graph.get("errors") or []),
        )

    def to_dict(self, *, include_raw_graph: bool = False) -> dict[str, Any]:
        value = asdict(self)
        if not include_raw_graph:
            value.pop("raw_graph_json", None)
        return value


@dataclass(frozen=True)
class GraphValidationIssue:
    """Stable machine-readable validation diagnostic."""

    code: str
    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class GraphValidationResult:
    """Schema and referential-integrity validation result."""

    errors: list[GraphValidationIssue] = field(default_factory=list)
    warnings: list[GraphValidationIssue] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "errors": [issue.to_dict() for issue in self.errors],
            "warnings": [issue.to_dict() for issue in self.warnings],
        }


class LVGraphValidationError(ValueError):
    """Raised when strict parsing receives an invalid LVGraph document."""

    def __init__(self, result: GraphValidationResult):
        self.result = result
        summary = "; ".join(
            f"{issue.path}: {issue.message}" for issue in result.errors[:5]
        )
        if len(result.errors) > 5:
            summary += f"; ... {len(result.errors) - 5} more"
        super().__init__(summary or "invalid LVGraph document")
