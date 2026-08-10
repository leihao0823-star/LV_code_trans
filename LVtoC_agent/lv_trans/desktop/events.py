"""Typed desktop events shared by worker threads and the Tk view."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DesktopEvent:
    kind: str
    payload: Any = None
    conversation_id: str = ""
    request_id: str = ""
    sequence: int = 0
    timestamp: float = 0.0

    @classmethod
    def create(
        cls,
        kind: str,
        payload: Any = None,
        *,
        conversation_id: str = "",
        request_id: str = "",
        sequence: int = 0,
    ) -> "DesktopEvent":
        return cls(
            kind=str(kind),
            payload=payload,
            conversation_id=str(conversation_id),
            request_id=str(request_id),
            sequence=int(sequence),
            timestamp=time.time(),
        )

    @classmethod
    def coerce(cls, value: object) -> "DesktopEvent":
        if isinstance(value, cls):
            return value
        if isinstance(value, tuple) and len(value) == 2:
            return cls.create(str(value[0]), value[1])
        raise TypeError("desktop event must be DesktopEvent or (kind, payload)")
