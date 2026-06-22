"""Conversion run mode — dev Degraded vs ci/release Strict."""

from __future__ import annotations

from enum import Enum


class ConversionMode(str, Enum):
    """Gate Unlowered VI outcomes (see docs/架构-v3-Planner.md §2.4)."""

    DEV = "dev"
    CI = "ci"
    RELEASE = "release"

    @classmethod
    def parse(cls, value: str | None) -> "ConversionMode":
        if not value:
            return cls.DEV
        raw = value.strip().lower()
        for member in cls:
            if member.value == raw:
                return member
        raise ValueError(f"Unknown conversion mode: {value!r} (use dev, ci, release)")

    def fail_on_unlowered(self) -> bool:
        return self in (ConversionMode.CI, ConversionMode.RELEASE)
