"""Durable workbench events: strict payloads, envelopes, reducer, and hub.

Event payloads are whitelist-only: unknown keys, wrong types, oversized or
non-JSON-serializable values are rejected instead of being coerced (design
§3 rule 5 — no ``default=str`` serialization of arbitrary Python objects).
The reducer is a pure function so the stored projection can always be rebuilt
by replaying committed events.
"""

from __future__ import annotations

import copy
import json
import queue
import threading
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from .errors import WorkbenchError, WorkbenchErrorCode
from .models import (
    EVENT_SCHEMA_VERSION,
    MAX_EVENT_PAYLOAD_BYTES,
    TEXT_BATCH_MAX_BYTES,
    TEXT_BATCH_MAX_INTERVAL_SECONDS,
)

ENVELOPE_FIELDS = frozenset(
    {
        "schema_version",
        "type",
        "conversation_id",
        "request_id",
        "sequence",
        "timestamp",
        "payload",
    }
)


class EventType(str, Enum):
    run_created = "run.created"
    run_status = "run.status"
    run_terminal = "run.terminal"
    assistant_delta = "assistant.delta"
    assistant_progress = "assistant.progress"
    assistant_reasoning_delta = "assistant.reasoning_delta"
    tool_started = "tool.started"
    tool_progress = "tool.progress"
    tool_completed = "tool.completed"
    tool_failed = "tool.failed"
    approval_requested = "approval.requested"
    approval_resolved = "approval.resolved"
    attachment_prepared = "attachment.prepared"
    artifact_updated = "artifact.updated"
    artifact_report_available = "artifact.report_available"
    run_cancel_requested = "run.cancel_requested"
    run_force_cancel_requested = "run.force_cancel_requested"


# Exact key sets and JSON types per event type; adding a key here is the only
# way a payload field becomes wire-legal.
PAYLOAD_SPECS: Dict[EventType, Dict[str, Tuple[str, ...]]] = {
    EventType.run_created: {"request_id": ("str",)},
    EventType.run_status: {"status": ("str",), "phase": ("str",)},
    EventType.run_terminal: {"status": ("str",), "error": ("str",)},
    EventType.assistant_delta: {"text": ("str",)},
    EventType.assistant_progress: {"text": ("str",)},
    EventType.assistant_reasoning_delta: {"text": ("str",)},
    EventType.tool_started: {"tool_call_id": ("str",), "tool_name": ("str",)},
    EventType.tool_progress: {"tool_call_id": ("str",), "phase": ("str",)},
    EventType.tool_completed: {"tool_call_id": ("str",), "ok": ("bool",)},
    EventType.tool_failed: {"tool_call_id": ("str",), "error": ("str",)},
    EventType.approval_requested: {
        "approval_id": ("str",),
        "kind": ("str",),
        "tool_name": ("str",),
    },
    EventType.approval_resolved: {"approval_id": ("str",), "decision": ("str",)},
    EventType.attachment_prepared: {"attachment_id": ("str",), "name": ("str",)},
    EventType.artifact_updated: {"artifact_id": ("str",), "revision": ("int",)},
    EventType.artifact_report_available: {"artifact_id": ("str",)},
    EventType.run_cancel_requested: {"request_id": ("str",)},
    EventType.run_force_cancel_requested: {"request_id": ("str",)},
}


def _value_matches(value: Any, type_names: Tuple[str, ...]) -> bool:
    for type_name in type_names:
        if type_name == "str" and isinstance(value, str):
            return True
        if type_name == "bool" and isinstance(value, bool):
            return True
        if (
            type_name == "int"
            and isinstance(value, int)
            and not isinstance(value, bool)
        ):
            return True
        if type_name == "float" and isinstance(value, float):
            return True
        if type_name == "null" and value is None:
            return True
    return False


def sanitize_payload(event_type: EventType, payload: Any) -> Dict[str, Any]:
    """Validate and copy a payload against its whitelist spec."""

    if not isinstance(payload, dict):
        raise WorkbenchError(
            WorkbenchErrorCode.event_payload_invalid,
            "事件 payload 必须是 JSON 对象",
            details={"type": event_type.value},
        )
    spec = PAYLOAD_SPECS[event_type]
    expected = set(spec)
    actual = set(payload)
    for missing in sorted(expected - actual):
        raise WorkbenchError(
            WorkbenchErrorCode.event_payload_invalid,
            "事件 payload 缺少字段 {}".format(missing),
            details={"type": event_type.value, "field": missing},
        )
    for unknown in sorted(actual - expected):
        raise WorkbenchError(
            WorkbenchErrorCode.event_payload_invalid,
            "事件 payload 含未知字段 {}".format(unknown),
            details={"type": event_type.value, "field": unknown},
        )
    for field, type_names in spec.items():
        value = payload[field]
        if not _value_matches(value, type_names):
            raise WorkbenchError(
                WorkbenchErrorCode.event_payload_invalid,
                "事件 payload 字段 {} 类型不符合 {}".format(field, "/".join(type_names)),
                details={"type": event_type.value, "field": field},
            )
    sanitized = dict(payload)
    try:
        encoded = json.dumps(
            sanitized, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as error:
        raise WorkbenchError(
            WorkbenchErrorCode.event_payload_invalid,
            "事件 payload 不可序列化为 UTF-8 JSON",
            details={"type": event_type.value, "error": str(error)},
        ) from error
    if len(encoded) > MAX_EVENT_PAYLOAD_BYTES:
        raise WorkbenchError(
            WorkbenchErrorCode.event_too_large,
            "事件 payload 超过 {} 字节上限".format(MAX_EVENT_PAYLOAD_BYTES),
            details={"type": event_type.value, "size": len(encoded)},
        )
    return sanitized


@dataclass(frozen=True)
class EventEnvelope:
    """One durable event as persisted and as sent on the wire (schema 1)."""

    type: EventType
    conversation_id: str
    request_id: str
    sequence: int
    timestamp: str
    payload: Dict[str, Any]
    schema_version: int = EVENT_SCHEMA_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "type": self.type.value,
            "conversation_id": self.conversation_id,
            "request_id": self.request_id,
            "sequence": self.sequence,
            "timestamp": self.timestamp,
            "payload": dict(self.payload),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "EventEnvelope":
        if not isinstance(data, dict):
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_event, "事件必须是 JSON 对象"
            )
        if set(data) != set(ENVELOPE_FIELDS):
            missing = sorted(set(ENVELOPE_FIELDS) - set(data))
            unknown = sorted(set(data) - set(ENVELOPE_FIELDS))
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_event,
                "事件字段集合不合法",
                details={"missing": missing, "unknown": unknown},
            )
        if data["schema_version"] != EVENT_SCHEMA_VERSION:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_event,
                "不支持的事件 schema_version",
                details={"schema_version": data["schema_version"]},
            )
        try:
            event_type = EventType(data["type"])
        except ValueError as error:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_event,
                "未知事件类型",
                details={"type": str(data["type"])},
            ) from error
        conversation_id = data["conversation_id"]
        request_id = data["request_id"]
        if not isinstance(conversation_id, str) or not conversation_id:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_event, "conversation_id 必须是非空字符串"
            )
        if not isinstance(request_id, str) or not request_id:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_event, "request_id 必须是非空字符串"
            )
        sequence = data["sequence"]
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_event, "sequence 必须是非负整数"
            )
        timestamp = data["timestamp"]
        if not isinstance(timestamp, str):
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_event, "timestamp 必须是 ISO-8601 字符串"
            )
        try:
            datetime.fromisoformat(timestamp)
        except ValueError as error:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_event,
                "timestamp 不是合法的 ISO-8601 时间",
            ) from error
        payload = sanitize_payload(event_type, data["payload"])
        return cls(
            type=event_type,
            conversation_id=conversation_id,
            request_id=request_id,
            sequence=sequence,
            timestamp=timestamp,
            payload=payload,
        )


# -- projection reducer ------------------------------------------------------


def initial_projection() -> Dict[str, Any]:
    return {}


def apply_event(projection: Dict[str, Any], envelope: EventEnvelope) -> Dict[str, Any]:
    """Pure reducer: returns the next projection, never mutates the input."""

    state = copy.deepcopy(projection)
    if envelope.type is EventType.run_created:
        state = {
            "status": "preparing",
            "phase": "",
            "error": "",
            "text": "",
            "reasoning": "",
            "tools": [],
            "pending_approval": None,
            "attachments": [],
            "artifact_ids": [],
            "cancel_requested": False,
            "force_cancel_requested": False,
            "terminal": False,
        }
    state["last_sequence"] = envelope.sequence
    payload = envelope.payload
    if envelope.type is EventType.run_status:
        state["status"] = payload["status"]
        state["phase"] = payload["phase"]
    elif envelope.type is EventType.run_terminal:
        state["status"] = payload["status"]
        state["error"] = payload["error"]
        state["terminal"] = True
    elif envelope.type is EventType.assistant_delta:
        state["text"] = state.get("text", "") + payload["text"]
    elif envelope.type is EventType.assistant_progress:
        state.setdefault("progress", []).append(payload["text"])
    elif envelope.type is EventType.assistant_reasoning_delta:
        state["reasoning"] = state.get("reasoning", "") + payload["text"]
    elif envelope.type is EventType.tool_started:
        state.setdefault("tools", []).append(
            {
                "tool_call_id": payload["tool_call_id"],
                "tool_name": payload["tool_name"],
                "status": "started",
            }
        )
    elif envelope.type is EventType.tool_progress:
        for tool in state.get("tools", []):
            if tool["tool_call_id"] == payload["tool_call_id"]:
                tool["status"] = "progress"
                tool["phase"] = payload["phase"]
    elif envelope.type is EventType.tool_completed:
        for tool in state.get("tools", []):
            if tool["tool_call_id"] == payload["tool_call_id"]:
                tool["status"] = "completed"
                tool["ok"] = payload["ok"]
    elif envelope.type is EventType.tool_failed:
        for tool in state.get("tools", []):
            if tool["tool_call_id"] == payload["tool_call_id"]:
                tool["status"] = "failed"
                tool["error"] = payload["error"]
    elif envelope.type is EventType.approval_requested:
        state["pending_approval"] = payload["approval_id"]
    elif envelope.type is EventType.approval_resolved:
        state["pending_approval"] = None
    elif envelope.type is EventType.attachment_prepared:
        attachments = state.setdefault("attachments", [])
        if payload["attachment_id"] not in attachments:
            attachments.append(payload["attachment_id"])
    elif envelope.type in (EventType.artifact_updated, EventType.artifact_report_available):
        artifact_ids = state.setdefault("artifact_ids", [])
        if payload["artifact_id"] not in artifact_ids:
            artifact_ids.append(payload["artifact_id"])
    elif envelope.type is EventType.run_cancel_requested:
        state["cancel_requested"] = True
    elif envelope.type is EventType.run_force_cancel_requested:
        state["force_cancel_requested"] = True
    return state


def replay_events(envelopes: List[EventEnvelope]) -> Dict[str, Any]:
    projection = initial_projection()
    for envelope in envelopes:
        projection = apply_event(projection, envelope)
    return projection


# -- committed event hub ------------------------------------------------------


class EventSubscription:
    """Bounded queue view; ``closed`` means the hub dropped this subscriber."""

    def __init__(self, maxsize: int) -> None:
        self.events: "queue.Queue[EventEnvelope]" = queue.Queue(maxsize=maxsize)
        self.closed = threading.Event()

    def drain(self) -> List[EventEnvelope]:
        items: List[EventEnvelope] = []
        while True:
            try:
                items.append(self.events.get_nowait())
            except queue.Empty:
                return items


class CommittedEventHub:
    """Fan-out of committed events; publishing must happen after DB commit."""

    def __init__(self, default_maxsize: int = 256) -> None:
        self._lock = threading.Lock()
        self._subscriptions: List[EventSubscription] = []
        self._default_maxsize = default_maxsize

    def subscribe(self, maxsize: Optional[int] = None) -> EventSubscription:
        subscription = EventSubscription(maxsize or self._default_maxsize)
        with self._lock:
            self._subscriptions.append(subscription)
        return subscription

    def unsubscribe(self, subscription: EventSubscription) -> None:
        """SSE 断线只撤销订阅（§7.4 规则 7），不影响 run 执行。"""

        subscription.closed.set()
        with self._lock:
            if subscription in self._subscriptions:
                self._subscriptions.remove(subscription)

    def publish(self, envelope: EventEnvelope) -> None:
        with self._lock:
            subscriptions = list(self._subscriptions)
        for subscription in subscriptions:
            if subscription.closed.is_set():
                self.unsubscribe(subscription)
                continue
            try:
                subscription.events.put_nowait(envelope)
            except queue.Full:
                # 队列满则关闭该订阅（消费端收到明确的需重连信号），不阻塞发布方。
                self.unsubscribe(subscription)

    def close_all(self) -> None:
        with self._lock:
            subscriptions = list(self._subscriptions)
            self._subscriptions.clear()
        for subscription in subscriptions:
            subscription.closed.set()


# -- text batching ------------------------------------------------------------


@dataclass(frozen=True)
class TextBatchPolicy:
    """Flush decision for high-frequency text (design §5.2: 50 ms / 8 KiB)."""

    max_bytes: int = TEXT_BATCH_MAX_BYTES
    max_interval_seconds: float = TEXT_BATCH_MAX_INTERVAL_SECONDS

    def should_flush(self, pending_text: str, last_flush_at: float, now: float) -> bool:
        if not pending_text:
            return False
        if len(pending_text.encode("utf-8")) >= self.max_bytes:
            return True
        return (now - last_flush_at) >= self.max_interval_seconds
