"""Per-conversation runtime state for concurrent desktop requests."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .stream_buffer import FrameStreamBuffer


BUSY_STATUSES = frozenset(
    {
        "preparing",
        "queued",
        "running",
        "awaiting_approval",
        "parsing",
        "optimizing",
        "reviewing",
        "stopping",
    }
)


@dataclass
class ConversationRuntime:
    conversation_id: str
    status: str = "idle"
    current_request_id: str = ""
    stop_event: threading.Event = field(default_factory=threading.Event)
    worker: Any = None
    client: Any = None
    tool_registry: Any = None
    settings_snapshot: Any = None
    stream_buffer: str = ""
    reasoning_buffer: str = ""
    tool_buffer: str = ""
    thinking_activity_notified: bool = False
    frame_stream: FrameStreamBuffer = field(default_factory=FrameStreamBuffer)
    event_sequence: int = 0
    last_event_sequence: int = 0
    event_lock: threading.Lock = field(default_factory=threading.Lock)
    pending_text_events: dict[str, list[tuple[str, str]]] = field(
        default_factory=dict
    )
    queued_text_batches: set[str] = field(default_factory=set)
    stream_render_start: str = ""
    attachments: list[Path] = field(default_factory=list)
    vi_folders: list[dict[str, object]] = field(default_factory=list)
    draft_text: str = ""
    pending_text: str = ""
    pending_attachments: list[Path] = field(default_factory=list)
    pending_vi_folders: list[dict[str, object]] = field(default_factory=list)
    composer_notice: str = ""
    folder_scan_futures: dict[str, Any] = field(default_factory=dict)
    folder_scan_cancel_events: dict[str, threading.Event] = field(
        default_factory=dict
    )
    deleted: bool = False
    error: str = ""
    last_persisted_chars: int = 0
    last_persisted_at: float = 0.0

    @property
    def busy(self) -> bool:
        return self.status in BUSY_STATUSES

    def begin(self, request_id: str, settings_snapshot: Any) -> None:
        self.current_request_id = str(request_id)
        self.settings_snapshot = settings_snapshot
        self.stop_event = threading.Event()
        self.stream_buffer = ""
        self.reasoning_buffer = ""
        self.tool_buffer = ""
        self.thinking_activity_notified = False
        self.frame_stream.clear()
        with self.event_lock:
            self.pending_text_events.clear()
            self.queued_text_batches.clear()
        self.last_event_sequence = 0
        self.stream_render_start = ""
        self.status = "preparing"
        self.error = ""
        self.last_persisted_chars = 0
        self.last_persisted_at = 0.0

    def finish(self, status: str = "completed", error: str = "") -> None:
        self.status = status
        self.error = error
        self.client = None
        self.worker = None
        self.tool_registry = None
        self.settings_snapshot = None
        self.stream_buffer = ""
        self.reasoning_buffer = ""
        self.tool_buffer = ""
        self.pending_text = ""
        self.pending_attachments = []
        self.pending_vi_folders = []
        self.frame_stream.clear()
        with self.event_lock:
            self.pending_text_events.clear()
            self.queued_text_batches.clear()
        self.current_request_id = ""
        self.stream_render_start = ""
