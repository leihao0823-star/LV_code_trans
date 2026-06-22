"""Phase 1 — SubVICall lowering to Python function call when callee is known."""

from __future__ import annotations

import re
from pathlib import Path

_SUBVI_CALL_RE = re.compile(
    r"^([\w,\s]+)\s*=\s*vibridge\.subvi\(\s*r?[\"']([^\"']+)[\"']\s*,?(.*)\)\s*(?:\[(.+)\])?\s*$",
    re.I | re.DOTALL,
)


def _normalize_stem(stem: str) -> str:
    return stem.replace(" ", "_").lower()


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
