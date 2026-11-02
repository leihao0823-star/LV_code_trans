"""Concrete, immutable values crossing the agent execution boundary."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
from types import MappingProxyType
from typing import Any, Mapping, Optional


class AgentMode(str, Enum):
    MANUAL = "manual"
    EDIT = "edit"
    PLAN = "plan"
    AUTO = "auto"

    @classmethod
    def parse(
        cls,
        value: Optional[str],
        default: "AgentMode" = AUTO,
    ) -> "AgentMode":
        cleaned = str(value or "").strip().lower()
        for mode in cls:
            if mode.value == cleaned:
                return mode
        return default


def freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("Configuration keys must be strings")
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(item) for item in value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Configuration numbers must be finite")
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise ValueError("Unsupported configuration value")


def thaw(value: Any) -> Any:
    """Produce a serialization copy, never a reference into execution state."""
    if isinstance(value, Mapping):
        return {key: thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(item) for item in value]
    return value


class TerminationReason(str, Enum):
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    DEADLINE = "deadline"
    ROUND_BUDGET = "round_budget"
    TOOL_BUDGET = "tool_budget"
    CONTEXT_BUDGET = "context_budget"


@dataclass(frozen=True)
class TurnTermination:
    reason: TerminationReason
    detail: str = ""


@dataclass(frozen=True)
class AgentEvent:
    """Internal event, not a browser DTO or a raw provider response."""
    kind: str
    text: str = ""
    data: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "data", freeze(self.data))


@dataclass(frozen=True)
class RunMemoryUpdate:
    key: str
    version: int
    payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not self.key or type(self.version) is not int or self.version < 1:
            raise ValueError("Memory updates require a key and positive version")
        if self.payload.get("memory_key", self.key) != self.key:
            raise ValueError("Memory key does not match update identity")
        object.__setattr__(self, "payload", freeze(self.payload))
