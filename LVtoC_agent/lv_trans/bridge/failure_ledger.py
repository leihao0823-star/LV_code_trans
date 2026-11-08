"""Request-local extraction failures, separate from successful artifact caches."""
from __future__ import annotations

from copy import deepcopy
from typing import Any, Callable

from .agent import ConversionResult, ConversionTask
from ..batch.freshness import SourceIdentity
from ..common.exceptions import ExtractError, ExtractErrorCode


class RequestFailureLedger:
    """One registry/request and session generation; never persisted across runs.

    Call only after path authorization. Source identity is re-read on every
    lookup, including the hash, so aliases share a failure but edits invalidate
    it. A poisoned session prevents another COM call even for a different VI.
    """

    def __init__(self) -> None:
        self._failures = {}
        self._session_failure = None

    def clear(self) -> None:
        self._failures.clear()
        self._session_failure = None

    @staticmethod
    def _diagnostics(result: Any) -> list:
        diagnostics = deepcopy(list(getattr(result, "diagnostics", []) or []))
        existing = {row.get("code") for row in diagnostics if isinstance(row, dict)}
        for value in getattr(result, "error_codes", []) or []:
            if value in existing:
                continue
            try:
                code = ExtractErrorCode(value)
            except ValueError:
                continue
            diagnostics.append(ExtractError(code, "提取失败").to_dict())
        return diagnostics

    def lookup(self, task: ConversionTask) -> Any:
        cached = self._failures.get(SourceIdentity.capture(task.vi_path))
        if cached is not None:
            return deepcopy(cached)
        if self._session_failure is not None:
            error = ExtractError(
                ExtractErrorCode.LV_SESSION_UNHEALTHY,
                "前序调用使 LabVIEW 会话失效；本次不再启动 COM",
                str(task.vi_path),
                details={"stage": "session_gate", "classification": "session_unhealthy",
                         "previous_code": self._session_failure.get("code")},
            )
            return ConversionResult(str(task.vi_path), task.target.value, "",
                                    errors=[error.message], error_codes=[error.code.value],
                                    diagnostics=[error.to_dict()])
        return None

    def extract(self, task: ConversionTask, extractor: Callable[[ConversionTask], Any]) -> Any:
        cached = self.lookup(task)
        if cached is not None:
            return cached
        identity = SourceIdentity.capture(task.vi_path)
        result = extractor(task)
        if getattr(result, "pseudo_code", ""):
            return result
        diagnostics = self._diagnostics(result)
        terminal = any(
            row.get("retryable") is False or row.get("session_valid") is False
            for row in diagnostics if isinstance(row, dict)
        )
        for row in diagnostics:
            if isinstance(row, dict) and row.get("session_valid") is False:
                self._session_failure = row
        if terminal:
            try:
                unchanged = SourceIdentity.capture(task.vi_path) == identity
            except OSError:
                unchanged = False
            if unchanged:
                result = deepcopy(result)
                result.diagnostics = diagnostics
                self._failures[identity] = deepcopy(result)
        return result

    def failed_paths(self) -> list:
        from pathlib import Path

        current = []
        for identity in self._failures:
            try:
                unchanged = SourceIdentity.capture(Path(identity.path_key)) == identity
            except OSError:
                unchanged = False
            if unchanged:
                current.append(identity.path_key)
        return list(dict.fromkeys(current))

    @property
    def session_healthy(self) -> bool:
        return self._session_failure is None

    @property
    def session_failure(self) -> dict | None:
        """Return the actual invalidating diagnostic for a downstream report."""
        return deepcopy(self._session_failure)
