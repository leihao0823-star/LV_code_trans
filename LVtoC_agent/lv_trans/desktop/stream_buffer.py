"""Frame-bounded coalescing for high-frequency desktop stream events."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True)
class StreamSegment:
    kind: str
    text: str


class FrameStreamBuffer:
    """Preserve event order while merging adjacent stream fragments."""

    def __init__(self, *, coalesced_kinds: tuple[str, ...] = ("chunk", "thinking")):
        self._segments: deque[StreamSegment] = deque()
        self._coalesced_kinds = frozenset(coalesced_kinds)
        self._chars = 0

    @property
    def pending_segments(self) -> int:
        return len(self._segments)

    @property
    def pending_chars(self) -> int:
        return self._chars

    def append(self, kind: str, value: object) -> None:
        text = str(value or "")
        if not text:
            return
        normalized = str(kind)
        if (
            normalized in self._coalesced_kinds
            and self._segments
            and self._segments[-1].kind == normalized
        ):
            previous = self._segments.pop()
            self._segments.append(
                StreamSegment(normalized, previous.text + text)
            )
        else:
            self._segments.append(StreamSegment(normalized, text))
        self._chars += len(text)

    def drain(
        self,
        *,
        max_segments: int = 64,
        max_chars: int = 32768,
    ) -> list[StreamSegment]:
        values: list[StreamSegment] = []
        used_chars = 0
        char_limit = max(1, int(max_chars))
        while self._segments and len(values) < max(1, max_segments):
            segment = self._segments[0]
            remaining = char_limit - used_chars
            if remaining <= 0:
                break
            if len(segment.text) > remaining:
                if values:
                    break
                prefix = segment.text[:remaining]
                suffix = segment.text[remaining:]
                self._segments[0] = StreamSegment(segment.kind, suffix)
                self._chars -= len(prefix)
                values.append(StreamSegment(segment.kind, prefix))
                used_chars += len(prefix)
                break
            self._segments.popleft()
            self._chars -= len(segment.text)
            values.append(segment)
            used_chars += len(segment.text)
        return values

    def clear(self) -> None:
        self._segments.clear()
        self._chars = 0
