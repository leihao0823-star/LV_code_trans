"""Explicit host execution ports and the legacy public-execute adapter."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, Dict, Protocol


class ToolExecutor(Protocol):
    def execute(self, name: str, arguments: Dict[str, Any]) -> Any:
        ...


class ToolExecutorProvider(ABC):
    """Nominal opt-in: a host supplies its authority-preserving execution port."""

    @abstractmethod
    def tool_executor(self) -> ToolExecutor:
        raise NotImplementedError


@dataclass(frozen=True)
class CallableToolExecutor:
    callback: Callable[[str, Dict[str, Any]], Any]

    def execute(self, name: str, arguments: Dict[str, Any]) -> Any:
        return self.callback(name, arguments)


@dataclass(frozen=True)
class LegacyToolExecutor:
    """Compatibility for integrations whose public execute owns host checks."""

    registry: Any

    def execute(self, name: str, arguments: Dict[str, Any]) -> Any:
        return self.registry.execute(name, arguments)


def bind_tool_executor(registry: Any) -> ToolExecutor:
    if isinstance(registry, ToolExecutorProvider):
        return registry.tool_executor()
    return LegacyToolExecutor(registry)
