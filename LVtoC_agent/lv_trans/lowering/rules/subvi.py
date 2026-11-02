"""Phase 1 — SubVICall lowering to Python function call when callee is known."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Sequence

from ...sdk.library import ParamSignature
from ...types.type_system import sanitize_py_identifier

_SUBVI_CALL_RE = re.compile(
    r"^([\w,\s]+)\s*=\s*vibridge\.subvi\(\s*(?:BASE_PATH\s*\+\s*)?r?[\"']([^\"']+)[\"']\s*,?(.*)\)\s*(?:\[(.+)\])?\s*$",
    re.I | re.DOTALL,
)
_SIMPLE_IDENT_RE = re.compile(r"^[A-Za-z_]\w*$")


def _normalize_stem(stem: str) -> str:
    return stem.replace(" ", "_").lower()


def split_top_level_args(args_blob: str) -> list[str]:
    """Split a comma-separated arg list, respecting quotes and nesting."""
    if not (args_blob or "").strip():
        return []
    parts: list[str] = []
    depth = 0
    in_str: str | None = None
    start = 0
    s = args_blob
    i = 0
    while i < len(s):
        ch = s[i]
        if in_str:
            if ch == "\\" and i + 1 < len(s):
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_str = ch
            i += 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(s[start:i].strip())
            start = i + 1
        i += 1
    tail = s[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def align_call_args_to_signature(
    args_blob: str,
    params: Sequence[ParamSignature] | None,
) -> str:
    """Reorder vibridge call args to match generated callee parameter order.

    LabVIEW advisor emits diagram wire order; Python defs use connector-pane /
    interface-parser order. Match simple identifier args to params by sanitized
    name/label; leave the blob unchanged when alignment is ambiguous.
    """
    if not params or not (args_blob or "").strip():
        return args_blob or ""
    parts = split_top_level_args(args_blob)
    if len(parts) != len(params):
        return args_blob
    if not all(_SIMPLE_IDENT_RE.match(p or "") for p in parts):
        return args_blob

    by_key: dict[str, str] = {}
    for part in parts:
        key = sanitize_py_identifier(part)
        if key in by_key:
            return args_blob
        by_key[key] = part

    ordered: list[str] = []
    for param in params:
        key = sanitize_py_identifier(param.name)
        if key not in by_key and param.label:
            key = sanitize_py_identifier(param.label)
        expr = by_key.pop(key, None)
        if expr is None:
            return args_blob
        ordered.append(expr)
    if by_key:
        return args_blob
    return ", ".join(ordered)


def try_lower_subvi_call(line: str, callee_map: dict[str, str]) -> list[str] | None:
    """
    Lower vibridge.subvi(...) to a Python call when the callee is in callee_map.

    callee_map keys are Path(vi_path).stem from ConvertedVI registry entries.
    """
    s = (line or "").strip()
    m = _SUBVI_CALL_RE.match(s)
    if not m:
        return None

    targets = [t.strip() for t in m.group(1).split(",") if t.strip()]
    vi_path = m.group(2)
    args = m.group(3).strip().rstrip(",")
    index_suffix = (m.group(4) or "").strip()

    stem = Path(vi_path).stem
    fn = callee_map.get(stem)
    if fn is None:
        fn = callee_map.get(_normalize_stem(stem))
    if fn is None:
        for key, val in callee_map.items():
            if _normalize_stem(key) == _normalize_stem(stem):
                fn = val
                break
    if fn is None:
        return None

    call = f"{fn}({args})" if args else f"{fn}()"
    if index_suffix:
        call = f"{call}[{index_suffix}]"
    if len(targets) == 1:
        return [f"{targets[0]} = {call}"]
    return [f"{', '.join(targets)} = {call}"]


_PURE_SPLIT_TOP_LEVEL_ARGS = split_top_level_args


from ...common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
