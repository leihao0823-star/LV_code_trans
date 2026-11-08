"""Unified extract / COM error model for batch reliability framework."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ExtractErrorCode(str, Enum):
    LV_1099 = "LV_1099"
    LV_PASSWORD = "LV_PASSWORD"
    LV_EMPTY_RESULT = "LV_EMPTY_RESULT"
    LV_BROKEN = "LV_BROKEN"
    LV_BUSY = "LV_BUSY"
    LV_STATE_UNKNOWN = "LV_STATE_UNKNOWN"
    LV_STATE_PROBE_FAILED = "LV_STATE_PROBE_FAILED"
    LV_UNSUPPORTED_TYPE = "LV_UNSUPPORTED_TYPE"
    LV_POLYMORPHIC = "LV_POLYMORPHIC"
    LV_SESSION_UNHEALTHY = "LV_SESSION_UNHEALTHY"
    LV_BLOCKING_DIALOG = "LV_BLOCKING_DIALOG"
    VI_NOT_FOUND = "VI_NOT_FOUND"
    MISSING_DEPENDENCY = "MISSING_DEPENDENCY"
    COM_TIMEOUT = "COM_TIMEOUT"
    COM_DISCONNECTED = "COM_DISCONNECTED"
    COM_ATTACH_UNAVAILABLE = "COM_ATTACH_UNAVAILABLE"
    COM_BINDING_FAILED = "COM_BINDING_FAILED"
    COM_INSTANCE_AMBIGUOUS = "COM_INSTANCE_AMBIGUOUS"
    COM_INSTANCE_UNVERIFIED = "COM_INSTANCE_UNVERIFIED"
    COM_BINDING_MISMATCH = "COM_BINDING_MISMATCH"
    UNKNOWN = "UNKNOWN"


# Default policy per error code (Phase 3 will move to extract_errors.py registry).
_ERROR_POLICY: dict[ExtractErrorCode, dict[str, bool]] = {
    ExtractErrorCode.LV_1099: {"retryable": False, "recoverable": True, "session_valid": True},
    ExtractErrorCode.LV_PASSWORD: {"retryable": False, "recoverable": False, "session_valid": True},
    ExtractErrorCode.LV_EMPTY_RESULT: {"retryable": True, "recoverable": True, "session_valid": True},
    ExtractErrorCode.LV_BROKEN: {"retryable": False, "recoverable": False, "session_valid": True},
    ExtractErrorCode.LV_BUSY: {"retryable": False, "recoverable": False, "session_valid": True},
    ExtractErrorCode.LV_STATE_UNKNOWN: {"retryable": False, "recoverable": False, "session_valid": True},
    ExtractErrorCode.LV_STATE_PROBE_FAILED: {"retryable": False, "recoverable": False, "session_valid": True},
    ExtractErrorCode.LV_UNSUPPORTED_TYPE: {"retryable": False, "recoverable": False, "session_valid": True},
    ExtractErrorCode.LV_POLYMORPHIC: {"retryable": False, "recoverable": False, "session_valid": True},
    ExtractErrorCode.LV_SESSION_UNHEALTHY: {"retryable": False, "recoverable": False, "session_valid": False},
    ExtractErrorCode.LV_BLOCKING_DIALOG: {"retryable": False, "recoverable": False, "session_valid": False},
    ExtractErrorCode.VI_NOT_FOUND: {"retryable": False, "recoverable": False, "session_valid": True},
    ExtractErrorCode.MISSING_DEPENDENCY: {"retryable": False, "recoverable": True, "session_valid": True},
    ExtractErrorCode.COM_TIMEOUT: {"retryable": False, "recoverable": False, "session_valid": False},
    ExtractErrorCode.COM_DISCONNECTED: {"retryable": True, "recoverable": False, "session_valid": False},
    ExtractErrorCode.COM_ATTACH_UNAVAILABLE: {"retryable": False, "recoverable": False, "session_valid": False},
    ExtractErrorCode.COM_BINDING_FAILED: {"retryable": False, "recoverable": False, "session_valid": False},
    ExtractErrorCode.COM_INSTANCE_AMBIGUOUS: {"retryable": False, "recoverable": False, "session_valid": False},
    ExtractErrorCode.COM_INSTANCE_UNVERIFIED: {"retryable": False, "recoverable": False, "session_valid": False},
    ExtractErrorCode.COM_BINDING_MISMATCH: {"retryable": False, "recoverable": False, "session_valid": False},
    ExtractErrorCode.UNKNOWN: {"retryable": False, "recoverable": False, "session_valid": True},
}


@dataclass
class ExtractError(Exception):
    """Structured extraction failure consumed by batch retry and session restart."""

    code: ExtractErrorCode
    message: str
    vi_path: str = ""
    retryable: bool = False
    recoverable: bool = False
    session_valid: bool = True
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        policy = _ERROR_POLICY.get(self.code, _ERROR_POLICY[ExtractErrorCode.UNKNOWN])
        if self.code in _ERROR_POLICY:
            self.retryable = policy["retryable"]
            self.recoverable = policy["recoverable"]
            self.session_valid = policy["session_valid"]
        Exception.__init__(self, self.message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "vi_path": self.vi_path,
            "retryable": self.retryable,
            "recoverable": self.recoverable,
            "session_valid": self.session_valid,
            "details": self.details,
        }


class ComTimeoutError(ExtractError):
    def __init__(self, message: str, *, vi_path: str = "", timeout_seconds: float = 0) -> None:
        super().__init__(
            code=ExtractErrorCode.COM_TIMEOUT,
            message=message,
            vi_path=vi_path,
            details={"timeout_seconds": timeout_seconds},
        )


class ComDisconnectedError(ExtractError):
    def __init__(self, message: str, *, vi_path: str = "") -> None:
        super().__init__(
            code=ExtractErrorCode.COM_DISCONNECTED,
            message=message,
            vi_path=vi_path,
        )


class SubVINotLoadedError(ExtractError):
    def __init__(self, message: str, *, vi_path: str = "") -> None:
        super().__init__(
            code=ExtractErrorCode.LV_1099,
            message=message,
            vi_path=vi_path,
        )


class PasswordProtectedError(ExtractError):
    def __init__(self, message: str, *, vi_path: str = "") -> None:
        super().__init__(
            code=ExtractErrorCode.LV_PASSWORD,
            message=message,
            vi_path=vi_path,
        )


class ViBrokenError(ExtractError):
    def __init__(self, message: str, *, vi_path: str = "") -> None:
        super().__init__(
            code=ExtractErrorCode.LV_BROKEN,
            message=message,
            vi_path=vi_path,
        )


class ViNotFoundError(ExtractError):
    def __init__(self, message: str, *, vi_path: str = "") -> None:
        super().__init__(
            code=ExtractErrorCode.VI_NOT_FOUND,
            message=message,
            vi_path=vi_path,
        )


class MissingDependencyError(ExtractError):
    def __init__(
        self,
        message: str,
        *,
        vi_path: str = "",
        missing_paths: list[str] | None = None,
    ) -> None:
        super().__init__(
            code=ExtractErrorCode.MISSING_DEPENDENCY,
            message=message,
            vi_path=vi_path,
            details={"missing_paths": missing_paths or []},
        )
