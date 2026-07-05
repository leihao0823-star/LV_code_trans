"""Preflight / post-extract checks — abort current VI when source or deps are unusable."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from ..common.exceptions import (
    ExtractError,
    ExtractErrorCode,
    MissingDependencyError,
    ViBrokenError,
    ViNotFoundError,
)
from .extract_errors import classify_message

_PLACEHOLDER_VI = re.compile(r"(?:^|[/\\])x\.vi$", re.I)
_BROKEN_PSEUDO_MARKERS = (
    r"labview error",
    r"vi is broken",
    r"corrupt",
    r"bad\s+vi",
    r"cannot open",
    r"not executable",
)
_SUBVI_PATH_PATTERNS = (
    re.compile(r"""['"]([^'"]+\.vi)['"]""", re.IGNORECASE),
    re.compile(r"(?:SubVI|子VI|调用|Call|Reference)\s*[:：]\s*([^\s'\"]+\.vi)", re.IGNORECASE),
    re.compile(r"([A-Za-z]:[^\s'\"]+\.vi)", re.IGNORECASE),
)


@dataclass
class ExtractGuardResult:
    ok: bool
    error: ExtractError | None = None
    missing_deps: list[str] = field(default_factory=list)


def check_before_extract(vi_path: Path) -> ExtractGuardResult:
    """Ensure the target VI file exists before COM / parse."""
    vi_path = vi_path.resolve()
    if not vi_path.is_file():
        err = ViNotFoundError(f"VI file not found: {vi_path}", vi_path=str(vi_path))
        return ExtractGuardResult(ok=False, error=err)
    return ExtractGuardResult(ok=True)


def check_after_extract(
    vi_path: Path,
    pseudo: str,
    *,
    errors: list[str] | None = None,
    require_pseudo: bool = True,
) -> ExtractGuardResult:
    """
    Validate extraction output. Returns fatal error when the VI is broken,
    pseudo is empty, or referenced subVI files are missing on disk.
    """
    vi_path = vi_path.resolve()
    errors = errors or []

    for msg in errors:
        classified = classify_message(str(msg), vi_path=str(vi_path))
        if classified.code in (
            ExtractErrorCode.LV_1099,
            ExtractErrorCode.LV_PASSWORD,
            ExtractErrorCode.COM_DISCONNECTED,
            ExtractErrorCode.COM_TIMEOUT,
        ):
            return ExtractGuardResult(ok=False, error=classified)

    pseudo_stripped = (pseudo or "").strip()
    if require_pseudo and not pseudo_stripped:
        detail = "; ".join(errors) if errors else "empty pseudo-code"
        err = ViBrokenError(
            f"VI broken or not extractable ({vi_path.name}): {detail}",
            vi_path=str(vi_path),
        )
        return ExtractGuardResult(ok=False, error=err)

    lower = pseudo_stripped.lower()
    for pat in _BROKEN_PSEUDO_MARKERS:
        if re.search(pat, lower):
            err = ViBrokenError(
                f"VI appears broken in pseudo output: matched {pat!r}",
                vi_path=str(vi_path),
            )
            return ExtractGuardResult(ok=False, error=err)

    missing = find_missing_subvi_paths(pseudo_stripped, anchor=vi_path)
    if missing:
        shown = ", ".join(Path(p).name for p in missing[:5])
        extra = f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""
        err = MissingDependencyError(
            f"Missing subVI dependencies for {vi_path.name}: {shown}{extra}",
            vi_path=str(vi_path),
            missing_paths=missing,
        )
        return ExtractGuardResult(ok=False, error=err, missing_deps=missing)

    if errors and not pseudo_stripped:
        classified = classify_message(errors[0], vi_path=str(vi_path))
        if classified.code == ExtractErrorCode.LV_EMPTY_RESULT:
            return ExtractGuardResult(ok=False, error=classified)

    return ExtractGuardResult(ok=True)


def find_missing_subvi_paths(pseudo: str, *, anchor: Path) -> list[str]:
    """Return subVI paths referenced in diagram pseudo that do not exist."""
    missing: list[str] = []
    seen: set[str] = set()
    for raw in _extract_vi_paths_local(pseudo or ""):
        key = raw.replace("\\", "/").lower()
        if key in seen:
            continue
        seen.add(key)
        if _PLACEHOLDER_VI.search(raw.replace("\\", "/")):
            continue
        if _resolve_subvi_path(raw, anchor) is None:
            missing.append(raw)
    return missing


def _resolve_subvi_path(raw: str, anchor: Path) -> Path | None:
    raw = raw.strip().strip("'\"")
    candidate = Path(raw)
    if candidate.is_file():
        return candidate.resolve()
    by_name = anchor.parent / candidate.name
    if by_name.is_file():
        return by_name.resolve()
    if not candidate.is_absolute():
        rel = anchor.parent / candidate
        if rel.is_file():
            return rel.resolve()
    return None


def _extract_vi_paths_local(text: str) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for pat in _SUBVI_PATH_PATTERNS:
        for m in pat.finditer(text):
            p = m.group(1).replace("\\", "/")
            if p.lower() not in seen:
                seen.add(p.lower())
                paths.append(p)
    return paths
