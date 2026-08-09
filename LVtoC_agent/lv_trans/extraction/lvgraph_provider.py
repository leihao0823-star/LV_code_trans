"""LVGraph provider over a caller-supplied LabVIEW tool invocation."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable

from .models import (
    ExtractionArtifact,
    ExtractionRequest,
    ExtractorMode,
    LVGraphValidationError,
)
from .validation import parse_lvgraph_json


LVGraphResultReader = Callable[[ExtractionRequest, str], str]


def _provider_error(code: str, message: str, *, stage: str, retryable: bool = False) -> dict:
    return {
        "code": code,
        "message": message,
        "stage": stage,
        "fatal": True,
        "retryable": retryable,
    }


class LVGraphExtractionProvider:
    """Decode and validate JSON returned by ``Get VI Graph JSON.vi``.

    The result reader is deliberately transport-neutral. Phase 2 will bind it
    to the existing same-STA COM invocation path without duplicating COM code.
    """

    name = ExtractorMode.LVGRAPH.value

    def __init__(self, result_reader: LVGraphResultReader):
        self._result_reader = result_reader

    def extract(self, request: ExtractionRequest) -> ExtractionArtifact:
        vi_path = request.resolved_vi_path
        if not vi_path.is_file():
            return ExtractionArtifact(
                vi_path=str(vi_path),
                provider=self.name,
                ok=False,
                errors=[
                    _provider_error(
                        "VI_NOT_FOUND",
                        f"VI does not exist: {vi_path}",
                        stage="preflight",
                    )
                ],
            )
        options_json = json.dumps(
            request.options or {},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        try:
            raw = self._result_reader(request, options_json)
            graph = parse_lvgraph_json(str(raw), strict=True)
        except LVGraphValidationError as exc:
            return ExtractionArtifact(
                vi_path=str(vi_path),
                provider=self.name,
                ok=False,
                errors=[
                    _provider_error(
                        issue.code,
                        f"{issue.path}: {issue.message}",
                        stage="validation",
                    )
                    for issue in exc.result.errors
                ],
                diagnostics={"validation": exc.result.to_dict()},
            )
        except Exception as exc:
            return ExtractionArtifact(
                vi_path=str(vi_path),
                provider=self.name,
                ok=False,
                errors=[
                    _provider_error(
                        "LVGRAPH_FRONTEND_ERROR",
                        f"{type(exc).__name__}: {exc}",
                        stage="lvgraph",
                    )
                ],
                diagnostics={"exception_type": type(exc).__name__},
            )

        artifact = ExtractionArtifact.lvgraph(
            vi_path,
            graph=graph,
            raw_graph_json=str(raw),
        )
        graph_path = str((graph.get("vi") or {}).get("path") or "").strip()
        if graph_path:
            requested_key = os.path.normcase(os.path.normpath(str(vi_path)))
            graph_key = os.path.normcase(os.path.normpath(graph_path))
            if requested_key != graph_key:
                artifact.warnings.append(
                    {
                        "code": "LVGRAPH_VI_PATH_MISMATCH",
                        "message": f"result path {graph_path!r} differs from request {str(vi_path)!r}",
                        "stage": "validation",
                        "fatal": False,
                        "retryable": False,
                    }
                )
        return artifact
