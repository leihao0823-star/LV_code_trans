"""Map raw COM / LabVIEW messages to unified ExtractError (Phase 0 registry)."""

from __future__ import annotations

import re

from ..common.exceptions import (
    ComDisconnectedError,
    ComTimeoutError,
    ExtractError,
    ExtractErrorCode,
    PasswordProtectedError,
    SubVINotLoadedError,
)

_LV_1099_PATTERNS = (
    r"1099",
    r"subvi is not loaded",
    r"scripting.*not loaded",
)
_PASSWORD_PATTERNS = (
    r"password",
    r"authentication",
    r"password-protected",
)
_DISCONNECT_PATTERNS = (
    r"disconnected",
    r"rpc server",
    r"remote procedure call",
    r"labview connection failed",
)


def classify_message(message: str, *, vi_path: str = "") -> ExtractError:
    """Classify a free-text error message into ExtractError."""
    lower = message.lower()
    for pat in _LV_1099_PATTERNS:
        if re.search(pat, lower, re.I):
            return SubVINotLoadedError(message, vi_path=vi_path)
    for pat in _PASSWORD_PATTERNS:
        if re.search(pat, lower, re.I):
            return PasswordProtectedError(message, vi_path=vi_path)
    for pat in _DISCONNECT_PATTERNS:
        if re.search(pat, lower, re.I):
            return ComDisconnectedError(message, vi_path=vi_path)
    if "timeout" in lower or "timed out" in lower:
        return ComTimeoutError(message, vi_path=vi_path)
    return ExtractError(code=ExtractErrorCode.UNKNOWN, message=message, vi_path=vi_path)


def error_codes_from_extract_json(payload: dict) -> list[str]:
    """Read error_codes from .extract.json (backward compatible)."""
    codes = payload.get("error_codes")
    if isinstance(codes, list):
        return [str(c) for c in codes]
    errors = payload.get("errors") or []
    out: list[str] = []
    for msg in errors:
        out.append(classify_message(str(msg)).code.value)
    return out
