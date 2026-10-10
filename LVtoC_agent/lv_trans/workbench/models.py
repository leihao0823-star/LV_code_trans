"""Workbench domain models: runs, conversations, events, and migration results.

Domain models stay standard-library only (no Pydantic); wire DTOs are a D3
concern.  Timestamps are ISO-8601 UTC text, IDs are backend-generated text.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from re import IGNORECASE, Pattern, compile
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple
from uuid import uuid4

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids an import cycle
    from .events import EventEnvelope

DB_SCHEMA_VERSION = 2
EVENT_SCHEMA_VERSION = 1
MESSAGE_PAYLOAD_VERSION = 1

# Bounded-size constants shared by store, events, and migration (design §5.2/§6.3).
MAX_EVENT_PAYLOAD_BYTES = 256 * 1024
MAX_MESSAGE_PAYLOAD_BYTES = 512 * 1024
MAX_IMPORT_SOURCE_BYTES = 64 * 1024 * 1024
TEXT_BATCH_MAX_BYTES = 8 * 1024
TEXT_BATCH_MAX_INTERVAL_SECONDS = 0.05

# Artifact preview bounds (design §8): first version is bounded text only.
ARTIFACT_PREVIEW_EXTENSIONS = frozenset({".py", ".c", ".h", ".json", ".md", ".txt"})
MAX_ARTIFACT_PREVIEW_BYTES = 1024 * 1024
MAX_ARTIFACT_MANIFEST_BYTES = 256 * 1024
MAX_ARTIFACT_HASH_BYTES = 64 * 1024 * 1024

# Settings metadata bounds (design §7.2): non-secret fields only.
SETTINGS_SCOPES = frozenset({"chat", "agent", "conversion"})
AGENT_MODES = frozenset({"auto", "plan", "edit", "manual"})
MAX_SETTINGS_METADATA_BYTES = 256 * 1024

# Field-NAME pattern for suspected credentials (design §5.3 step 4).  It is
# matched against key names only, never against values, and known user-text
# fields are never routed through it.
CREDENTIAL_FIELD_PATTERN: "Pattern[str]" = compile(
    r"(api[_-]?key|token|secret|passw(or)?d|credential|private[_-]?key|auth[_-]?key)",
    IGNORECASE,
)


def looks_like_credential_field(name: str) -> bool:
    return bool(CREDENTIAL_FIELD_PATTERN.search(name))


def utc_now_iso() -> str:
    """Current UTC time as ISO-8601 text; the only timestamp format in the DB."""

    return datetime.now(timezone.utc).isoformat()


def new_id() -> str:
    """Backend-generated opaque identifier (uuid4 hex, same shape as legacy)."""

    return uuid4().hex


class RunStatus(str, Enum):
    preparing = "preparing"
    queued = "queued"
    running = "running"
    awaiting_approval = "awaiting_approval"
    canceling = "canceling"
    canceled = "canceled"
    completed = "completed"
    failed = "failed"
    interrupted = "interrupted"


TERMINAL_RUN_STATUSES = frozenset(
    {
        RunStatus.canceled,
        RunStatus.completed,
        RunStatus.failed,
        RunStatus.interrupted,
    }
)
ACTIVE_RUN_STATUSES = frozenset(set(RunStatus) - TERMINAL_RUN_STATUSES)


class RunPhase(str, Enum):
    """Progress phase kept separate from run status (design §4.1)."""

    none = ""
    parsing = "parsing"
    optimizing = "optimizing"
    reviewing = "reviewing"


class ViPermissionMode(str, Enum):
    """Mirrors desktop ``VI_PERMISSION_*`` values (desktop_tools.py)."""

    ask = "ask"
    auto = "auto"
    full = "full"


VI_PERMISSION_MODES = frozenset(mode.value for mode in ViPermissionMode)
DEFAULT_VI_PERMISSION_MODE = ViPermissionMode.ask.value


class MessageRole(str, Enum):
    user = "user"
    assistant = "assistant"
    system = "system"


class MessageKind(str, Enum):
    message = "message"
    tool_memory = "tool_memory"


@dataclass(frozen=True)
class ConversationSummary:
    id: str
    title: str
    created_at: str
    updated_at: str
    revision: int
    deleted: bool = False


@dataclass(frozen=True)
class ViFolderRef:
    """Draft VI-folder reference as persisted by the legacy composer."""

    path: str
    count: int = 0
    pending: bool = False
    needs_confirmation: bool = False


@dataclass(frozen=True)
class ConversationState:
    conversation_id: str
    revision: int
    draft_text: str = ""
    draft_notice: str = ""
    attachments: Tuple[str, ...] = ()
    vi_folders: Tuple[ViFolderRef, ...] = ()
    vi_permission_mode: str = DEFAULT_VI_PERMISSION_MODE
    approved_vi_paths: Tuple[str, ...] = ()
    approved_vi_folders: Tuple[str, ...] = ()
    legacy_extras: Dict[str, Any] = field(default_factory=dict)
    agent_mode: str = "auto"
    draft_quote: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class MessageRecord:
    id: str
    conversation_id: str
    ordinal: int
    request_id: str
    role: str
    kind: str
    payload_version: int
    payload: Dict[str, Any]


@dataclass(frozen=True)
class RunRecord:
    request_id: str
    conversation_id: str
    status: str
    phase: str
    idempotency_key: str
    request_digest: str
    config_summary: Dict[str, Any]
    last_sequence: int
    projection: Dict[str, Any]
    created_at: str
    updated_at: str
    terminal_at: Optional[str] = None


@dataclass(frozen=True)
class CreateRunInput:
    conversation_id: str
    idempotency_key: str
    request_digest: str
    config_summary: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CreatedRun:
    record: RunRecord
    created: bool
    envelope: Optional["EventEnvelope"] = None  # set when created=True (run.created)


@dataclass(frozen=True)
class MigrationDiagnostic:
    code: str
    message: str
    conversation_id: str = ""
    field_path: str = ""


@dataclass(frozen=True)
class MigrationResult:
    source_path: str
    source_sha256: str
    backup_path: str
    already_imported: bool
    counts: Dict[str, int] = field(default_factory=dict)
    diagnostics: Tuple[MigrationDiagnostic, ...] = ()

    def diagnostics_by_code(self, code: str) -> List[MigrationDiagnostic]:
        return [item for item in self.diagnostics if item.code == code]
