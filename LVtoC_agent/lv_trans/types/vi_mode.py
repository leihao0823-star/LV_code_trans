"""Detect VI conversion mode."""

from __future__ import annotations

import re
from enum import Enum
from pathlib import Path


class ViMode(str, Enum):
    FUNCTION = "function"
    OBJECT = "object"
    STATE_MACHINE = "state_machine"
    ACTION_ENGINE = "action_engine"
    TASK = "task"
    STREAM = "stream"


_PATTERNS: list[tuple[ViMode, str]] = [
    (ViMode.STATE_MACHINE, r"state\s*machine|状态机|\b(init|run|stop)\s+state\b"),
    (ViMode.ACTION_ENGINE, r"action\s*engine|functional\s*global|\b(read|write|open|close)\b"),
    (ViMode.TASK, r"queued\s*message|producer\s*consumer|消息队列|qmh"),
    (ViMode.STREAM, r"stream|pipeline|dataflow\s*loop|连续采集"),
    # Word boundary avoids viscript `className=` false positives.
    (ViMode.OBJECT, r"\bclass\s+\w+|\boop\b|对象"),
]


def detect_vi_mode(vi_path: Path, pseudo: str, subvi_info: str) -> ViMode:
    blob = f"{vi_path.stem}\n{pseudo}\n{subvi_info}".lower()
    scores: dict[ViMode, int] = {m: 0 for m in ViMode}
    for mode, pat in _PATTERNS:
        if re.search(pat, blob, re.IGNORECASE):
            scores[mode] += 1

    best = max(scores.items(), key=lambda x: x[1])
    if best[1] >= 1 and best[0] != ViMode.STATE_MACHINE:
        return best[0]
    if best[0] == ViMode.STATE_MACHINE and best[1] >= 1:
        if re.search(r"vibridge\.subvi\(", subvi_info or "", re.I):
            return ViMode.FUNCTION
        return ViMode.STATE_MACHINE

    if "case" in blob and re.search(r"\b(init|read|write|close|stop)\b", blob):
        return ViMode.STATE_MACHINE
    return ViMode.FUNCTION


from ..common.native_snapshot import capture_native_namespace as _capture_lowering_native

_LOWERING_NATIVE = _capture_lowering_native(globals())
