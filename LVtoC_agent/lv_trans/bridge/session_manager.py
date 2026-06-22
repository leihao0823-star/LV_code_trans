"""LabVIEW COM session lifecycle — Phase 1 implementation target.

Session restart is preferred over Abort-only recovery when modals or COM
apartment blocking invalidate the current LabVIEW session.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..common.exceptions import ComDisconnectedError, ExtractError


@dataclass
class LabViewSession:
    """Handle to an active LabVIEW.Application COM session."""

    version: str = ""
    application: Any = None
    restart_count: int = 0
    valid: bool = True


class SessionManager(ABC):
    """Acquire, health-check, restart, and release LabVIEW COM sessions."""

    @abstractmethod
    def acquire(self) -> LabViewSession:
        """Connect to LabVIEW or return the current healthy session."""

    @abstractmethod
    def health_check(self) -> bool:
        """Return True if the current session responds to a lightweight COM probe."""

    @abstractmethod
    def restart(self, reason: str) -> LabViewSession:
        """Invalidate and recreate the LabVIEW COM session."""

    @abstractmethod
    def release(self) -> None:
        """Release COM references (batch shutdown)."""

    @property
    @abstractmethod
    def session_valid(self) -> bool:
        """Whether the current session is considered usable."""

    @property
    @abstractmethod
    def session(self) -> LabViewSession | None:
        """Current session, if any."""


class StubSessionManager(SessionManager):
    """Phase 0 stub — wraps existing ViAdvisorClient.connect() when wired."""

    def __init__(self, connect_fn: Callable[[], str] | None = None) -> None:
        self._connect_fn = connect_fn
        self._session: LabViewSession | None = None
        self._valid = False

    def acquire(self) -> LabViewSession:
        if self._session is not None and self._valid:
            return self._session
        version = ""
        if self._connect_fn is not None:
            version = self._connect_fn()
        self._session = LabViewSession(version=version, valid=True)
        self._valid = True
        return self._session

    def health_check(self) -> bool:
        return self._valid and self._session is not None

    def restart(self, reason: str) -> LabViewSession:
        self.release()
        session = self.acquire()
        session.restart_count += 1
        return session

    def release(self) -> None:
        self._valid = False
        if self._session is not None:
            self._session.valid = False
            self._session.application = None
        self._session = None

    @property
    def session_valid(self) -> bool:
        return self._valid

    @property
    def session(self) -> LabViewSession | None:
        return self._session


def ensure_session_after_error(
    manager: SessionManager,
    error: BaseException,
) -> None:
    """Restart session when error indicates session_valid=false (Phase 1 hook)."""
    if isinstance(error, ExtractError) and not error.session_valid:
        manager.restart(str(error.code.value))
    elif isinstance(error, ComDisconnectedError):
        manager.restart(str(error))


# Default singleton for gradual orchestrator integration (Phase 1).
_default_manager: Optional[SessionManager] = None


def get_session_manager() -> SessionManager:
    global _default_manager
    if _default_manager is None:
        _default_manager = StubSessionManager()
    return _default_manager


def set_session_manager(manager: SessionManager) -> None:
    global _default_manager
    _default_manager = manager
