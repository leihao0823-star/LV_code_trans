"""Frontend protocol shared by Advisor text and LVGraph JSON extractors."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from .models import ExtractionArtifact, ExtractionRequest


@runtime_checkable
class ExtractionProvider(Protocol):
    """Extract one VI without coupling the caller to a frontend format."""

    @property
    def name(self) -> str:
        ...

    def extract(self, request: ExtractionRequest) -> ExtractionArtifact:
        ...
