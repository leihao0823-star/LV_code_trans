"""Stable workbench error codes shared by the domain layer and the future API."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class WorkbenchErrorCode(str, Enum):
    """Lowercase stable wire values; the API maps them to HTTP status codes."""

    stale_revision = "stale_revision"
    conversation_not_found = "conversation_not_found"
    run_not_found = "run_not_found"
    active_run_exists = "active_run_exists"
    idempotency_conflict = "idempotency_conflict"
    invalid_transition = "invalid_transition"
    run_already_terminal = "run_already_terminal"
    event_after_terminal = "event_after_terminal"
    db_schema_future = "db_schema_future"
    schema_checksum_mismatch = "schema_checksum_mismatch"
    database_busy = "database_busy"
    instance_locked = "instance_locked"
    store_closed = "store_closed"
    invalid_event = "invalid_event"
    event_payload_invalid = "event_payload_invalid"
    event_too_large = "event_too_large"
    migration_invalid_source = "migration_invalid_source"
    migration_future_source = "migration_future_source"
    migration_recovery_pending = "migration_recovery_pending"
    migration_backup_failed = "migration_backup_failed"
    migration_source_changed = "migration_source_changed"
    migration_too_large = "migration_too_large"
    invalid_argument = "invalid_argument"
    approval_not_found = "approval_not_found"
    approval_conflict = "approval_conflict"
    approval_unavailable = "approval_unavailable"
    grant_not_found = "grant_not_found"
    grant_expired = "grant_expired"
    grant_already_consumed = "grant_already_consumed"
    grant_path_changed = "grant_path_changed"
    attachment_path_mismatch = "attachment_path_mismatch"
    picker_canceled = "picker_canceled"
    picker_failed = "picker_failed"
    picker_closed = "picker_closed"
    force_challenge_invalid = "force_challenge_invalid"
    workbench_closing = "workbench_closing"
    path_invalid = "path_invalid"
    unauthorized = "unauthorized"
    forbidden = "forbidden"
    bootstrap_invalid = "bootstrap_invalid"
    cursor_invalid = "cursor_invalid"
    rate_limited = "rate_limited"
    request_too_large = "request_too_large"
    artifact_not_found = "artifact_not_found"
    artifact_changed = "artifact_changed"
    artifact_expired = "artifact_expired"
    storage_quota = "storage_quota"
    secret_write_unsupported = "secret_write_unsupported"
    internal = "internal"


@dataclass
class WorkbenchError(Exception):
    """Structured workbench failure; D3 renders it as the unified error DTO."""

    code: WorkbenchErrorCode
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        Exception.__init__(self, self.message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "details": self.details,
        }
