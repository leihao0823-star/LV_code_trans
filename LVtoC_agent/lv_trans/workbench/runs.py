"""Run state machine, idempotent run creation, and the commit→publish order.

Transitions follow design §4.1 plus explicit ``→ failed`` edges from the
non-terminal states a worker exception can abort (preparing/queued/
awaiting_approval); ``interrupted`` is only reachable through
:meth:`RunRepository.interrupt_stale_runs`.  Terminal status lands exactly
once via a status CAS plus the transition check.  :class:`RunCommitter`
serializes commit-then-publish per run so subscribers observe durable events
in strict sequence order.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .errors import WorkbenchError, WorkbenchErrorCode
from .events import (
    CommittedEventHub,
    EventEnvelope,
    EventType,
    apply_event,
    sanitize_payload,
)
from .models import (
    ACTIVE_RUN_STATUSES,
    TERMINAL_RUN_STATUSES,
    CreateRunInput,
    CreatedRun,
    RunRecord,
    RunStatus,
    MAX_MESSAGE_PAYLOAD_BYTES,
    MESSAGE_PAYLOAD_VERSION,
    looks_like_credential_field,
    new_id,
    utc_now_iso,
)
from .store import WorkbenchStore
from .conversations import _require_json_payload

RUN_TRANSITIONS: Dict[RunStatus, frozenset] = {
    RunStatus.preparing: frozenset(
        {RunStatus.queued, RunStatus.canceling, RunStatus.failed}
    ),
    RunStatus.queued: frozenset(
        {RunStatus.running, RunStatus.canceling, RunStatus.failed}
    ),
    RunStatus.running: frozenset(
        {
            RunStatus.awaiting_approval,
            RunStatus.canceling,
            RunStatus.completed,
            RunStatus.failed,
        }
    ),
    RunStatus.awaiting_approval: frozenset(
        {RunStatus.running, RunStatus.canceling, RunStatus.failed}
    ),
    RunStatus.canceling: frozenset({RunStatus.canceled}),
    RunStatus.canceled: frozenset(),
    RunStatus.completed: frozenset(),
    RunStatus.failed: frozenset(),
    RunStatus.interrupted: frozenset(),
}

# Non-secret run configuration keys kept in runs.config_summary_json (design
# §4.1 “非敏感配置摘要”); everything else is dropped before storage.
# action/target 是随 run 冻结的显式意图（§4.2 门禁 2 的输入），同为非敏感。
CONFIG_SUMMARY_FIELDS = (
    "provider",
    "model",
    "agent_mode",
    "reasoning_effort",
    "thinking_enabled",
    "action",
    "target",
    "vi_permission_mode", "chat_revision", "agent_revision", "policy_revision",
    "effective_config_digest", "prompt_version", "tool_contract_version", "phase", "skill_count",
    "skill_versions",
)

_TERMINAL_VALUES = tuple(sorted(status.value for status in TERMINAL_RUN_STATUSES))
_ACTIVE_VALUES = tuple(sorted(status.value for status in ACTIVE_RUN_STATUSES))


def ensure_transition(current: RunStatus, target: RunStatus) -> None:
    if current in TERMINAL_RUN_STATUSES:
        raise WorkbenchError(
            WorkbenchErrorCode.run_already_terminal,
            "run 已处于终态 {}，不能再变更".format(current.value),
            details={"current": current.value, "target": target.value},
        )
    if target not in RUN_TRANSITIONS[current]:
        raise WorkbenchError(
            WorkbenchErrorCode.invalid_transition,
            "不允许的 run 状态转移 {} → {}".format(current.value, target.value),
            details={"current": current.value, "target": target.value},
        )


def filter_config_summary(config: Dict[str, Any]) -> Dict[str, Any]:
    """Whitelist + credential guard for the persisted config summary."""

    filtered: Dict[str, Any] = {}
    for key, value in config.items():
        if looks_like_credential_field(str(key)):
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument,
                "config_summary 含疑似凭据字段 {}".format(key),
                details={"field": str(key)},
            )
        if key not in CONFIG_SUMMARY_FIELDS:
            continue
        if key == "skill_versions":
            if isinstance(value, list) and len(value) <= 5:
                filtered[key] = [
                    {field: item[field] for field in ("id", "version", "digest")
                     if isinstance(item.get(field), str)}
                    for item in value if isinstance(item, dict)
                ]
        elif value is None or isinstance(value, (str, int, float, bool)):
            filtered[key] = value
    return filtered


def _status_event(
    target: RunStatus, phase: str, error: str
) -> Tuple[EventType, Dict[str, Any]]:
    if target in TERMINAL_RUN_STATUSES:
        return EventType.run_terminal, {"status": target.value, "error": error}
    return EventType.run_status, {"status": target.value, "phase": phase}


def _run_row_to_record(row: Sequence[Any]) -> RunRecord:
    return RunRecord(
        request_id=str(row[0]),
        conversation_id=str(row[1]),
        status=str(row[2]),
        phase=str(row[3]),
        idempotency_key=str(row[4]) if row[4] is not None else "",
        request_digest=str(row[5]),
        config_summary=dict(json.loads(row[6])),
        last_sequence=int(row[7]),
        projection=dict(json.loads(row[8])),
        created_at=str(row[9]),
        updated_at=str(row[10]),
        terminal_at=str(row[11]) if row[11] is not None else None,
    )


_RUN_COLUMNS = (
    "request_id, conversation_id, status, phase, idempotency_key,"
    " request_digest, config_summary_json, last_sequence, projection_json,"
    " created_at, updated_at, terminal_at"
)


class RunRepository:
    def __init__(self, store: WorkbenchStore) -> None:
        self._store = store

    # -- creation -----------------------------------------------------------

    def create_run(self, input: CreateRunInput, user_text: Optional[str] = None,
                   quoted_message: Optional[Dict[str, Any]] = None) -> CreatedRun:
        """First acceptance binds run and its one user fact in one transaction.

        Repository-only legacy callers can omit user_text; application accepts
        always provide it. The second key check precedes every write.
        """

        config_summary = filter_config_summary(input.config_summary)
        now = utc_now_iso()
        request_id = new_id()

        def _op(connection: sqlite3.Connection) -> CreatedRun:
            conversation = connection.execute(
                "SELECT deleted_at FROM conversations WHERE id = ?",
                (input.conversation_id,),
            ).fetchone()
            if conversation is None or conversation[0] is not None:
                raise WorkbenchError(
                    WorkbenchErrorCode.conversation_not_found,
                    "会话不存在或已删除",
                    details={"conversation_id": input.conversation_id},
                )
            if input.idempotency_key:
                existing = connection.execute(
                    "SELECT {} FROM runs WHERE conversation_id = ?"
                    " AND idempotency_key = ?".format(_RUN_COLUMNS),
                    (input.conversation_id, input.idempotency_key),
                ).fetchone()
                if existing is not None:
                    record = _run_row_to_record(existing)
                    if record.request_digest != input.request_digest:
                        raise WorkbenchError(
                            WorkbenchErrorCode.idempotency_conflict,
                            "幂等键已用于不同请求内容",
                            details={
                                "idempotency_key": input.idempotency_key,
                                "conversation_id": input.conversation_id,
                            },
                        )
                    return CreatedRun(record=record, created=False)
            active = connection.execute(
                "SELECT COUNT(*) FROM runs WHERE conversation_id = ?"
                " AND status IN ({})".format(
                    ", ".join("?" for _ in _ACTIVE_VALUES)
                ),
                (input.conversation_id, *_ACTIVE_VALUES),
            ).fetchone()[0]
            if active:
                raise WorkbenchError(
                    WorkbenchErrorCode.active_run_exists,
                    "会话已有运行中的请求",
                    details={"conversation_id": input.conversation_id},
                )
            connection.execute(
                "INSERT INTO runs (request_id, conversation_id, status, phase,"
                " idempotency_key, request_digest, config_summary_json,"
                " last_sequence, projection_json, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)",
                (
                    request_id,
                    input.conversation_id,
                    RunStatus.preparing.value,
                    "",
                    input.idempotency_key or None,
                    input.request_digest,
                    json.dumps(
                        config_summary,
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                    ),
                    "{}",
                    now,
                    now,
                ),
            )
            payload = sanitize_payload(
                EventType.run_created, {"request_id": request_id}
            )
            envelope = EventEnvelope(
                type=EventType.run_created,
                conversation_id=input.conversation_id,
                request_id=request_id,
                sequence=1,
                timestamp=now,
                payload=payload,
            )
            projection = apply_event({}, envelope)
            connection.execute(
                "INSERT INTO run_events (request_id, sequence, schema_version,"
                " type, timestamp, payload_json) VALUES (?, 1, ?, ?, ?, ?)",
                (
                    request_id,
                    envelope.schema_version,
                    envelope.type.value,
                    envelope.timestamp,
                    json.dumps(
                        payload,
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                    ),
                ),
            )
            connection.execute(
                "UPDATE runs SET last_sequence = 1, projection_json = ?"
                " WHERE request_id = ?",
                (
                    json.dumps(
                        projection,
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                    ),
                    request_id,
                ),
            )
            if user_text is not None:
                first_user_message = connection.execute(
                    "SELECT 1 FROM messages WHERE conversation_id = ? AND role = 'user' LIMIT 1",
                    (input.conversation_id,),
                ).fetchone() is None
                body = {"role": "user", "content": user_text}
                if quoted_message is not None:
                    body["quoted_message"] = quoted_message
                payload = _require_json_payload(body, limit_bytes=MAX_MESSAGE_PAYLOAD_BYTES)
                message_id = new_id()
                ordinal = connection.execute(
                    "SELECT COALESCE(MAX(ordinal), 0) + 1 FROM messages WHERE conversation_id = ?",
                    (input.conversation_id,),
                ).fetchone()[0]
                connection.execute(
                    "INSERT INTO messages (id, conversation_id, request_id, ordinal, role, kind,"
                    " payload_version, payload_json) VALUES (?, ?, ?, ?, 'user', 'message', ?, ?)",
                    (message_id, input.conversation_id, request_id, ordinal, MESSAGE_PAYLOAD_VERSION, payload),
                )
                connection.execute("INSERT INTO run_acceptances (request_id, user_message_id) VALUES (?, ?)",
                                   (request_id, message_id))
                connection.execute("UPDATE conversations SET updated_at = ? WHERE id = ?",
                                   (now, input.conversation_id))
                if first_user_message:
                    # Server display metadata must not invalidate the accepted policy/draft revision.
                    text = user_text.split("\n\n本轮选择的附件（路径数据）：", 1)[0]
                    title = " ".join(text.split())
                    if title:
                        title = title[:24].rstrip() + ("…" if len(title) > 24 else "")
                        connection.execute(
                            "UPDATE conversations SET title = ? WHERE id = ? AND title = '新对话'",
                            (title, input.conversation_id),
                        )
            record = self._get_record_in(connection, request_id)
            return CreatedRun(record=record, created=True, envelope=envelope)

        return self._store.transaction(_op)

    # -- reads ----------------------------------------------------------------

    def get_run(self, request_id: str) -> Optional[RunRecord]:
        row = self._store.execute(
            lambda connection: connection.execute(
                "SELECT {} FROM runs WHERE request_id = ?".format(_RUN_COLUMNS),
                (request_id,),
            ).fetchone()
        )
        return _run_row_to_record(row) if row is not None else None

    def get_run_by_idempotency_key(
        self, conversation_id: str, idempotency_key: str
    ) -> Optional[RunRecord]:
        """Exact conversation/key lookup; this read never submits or retries."""

        row = self._store.execute(
            lambda connection: connection.execute(
                "SELECT {} FROM runs WHERE conversation_id = ?"
                " AND idempotency_key = ?".format(_RUN_COLUMNS),
                (conversation_id, idempotency_key),
            ).fetchone()
        )
        return _run_row_to_record(row) if row is not None else None

    def active_run_summaries(
        self, conversation_ids: Sequence[str]
    ) -> Dict[str, Dict[str, Any]]:
        """Batch compact read for a bounded conversation page, no projections."""

        if not conversation_ids:
            return {}

        def _op(connection: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
            rows = connection.execute(
                "SELECT conversation_id, request_id, status, phase, last_sequence"
                " FROM runs WHERE conversation_id IN ({}) AND status IN ({})"
                " ORDER BY created_at, request_id".format(
                    ", ".join("?" for _ in conversation_ids),
                    ", ".join("?" for _ in _ACTIVE_VALUES),
                ),
                (*conversation_ids, *_ACTIVE_VALUES),
            ).fetchall()
            return {
                str(row[0]): {
                    "request_id": str(row[1]),
                    "status": str(row[2]),
                    "phase": str(row[3]),
                    "last_sequence": int(row[4]),
                }
                for row in rows
            }

        return self._store.execute(_op)

    def list_active_runs(self, conversation_id: str) -> List[RunRecord]:
        def _op(connection: sqlite3.Connection) -> List[RunRecord]:
            rows = connection.execute(
                "SELECT {} FROM runs WHERE conversation_id = ?"
                " AND status IN ({}) ORDER BY created_at".format(
                    _RUN_COLUMNS, ", ".join("?" for _ in _ACTIVE_VALUES)
                ),
                (conversation_id, *_ACTIVE_VALUES),
            ).fetchall()
            return [_run_row_to_record(row) for row in rows]

        return self._store.execute(_op)

    def load_events(
        self, request_id: str, *, after_sequence: int = 0
    ) -> List[EventEnvelope]:
        """Load and re-validate durable events in sequence order."""

        def _op(connection: sqlite3.Connection) -> List[EventEnvelope]:
            rows = connection.execute(
                "SELECT schema_version, type, timestamp, sequence, payload_json"
                " FROM run_events WHERE request_id = ? AND sequence > ?"
                " ORDER BY sequence",
                (request_id, after_sequence),
            ).fetchall()
            envelopes = []
            for row in rows:
                data = {
                    "schema_version": row[0],
                    "type": row[1],
                    "conversation_id": "",  # filled below after the run lookup
                    "request_id": request_id,
                    "sequence": row[3],
                    "timestamp": row[2],
                    "payload": json.loads(row[4]),
                }
                envelopes.append(data)
            return envelopes

        raw = self._store.execute(_op)
        if not raw:
            return []
        conversation_id = self.get_run_conversation(request_id)
        if conversation_id is None:
            raise WorkbenchError(
                WorkbenchErrorCode.run_not_found,
                "run 不存在",
                details={"request_id": request_id},
            )
        return [EventEnvelope.from_dict({**item, "conversation_id": conversation_id}) for item in raw]

    def get_run_conversation(self, request_id: str) -> Optional[str]:
        row = self._store.execute(
            lambda connection: connection.execute(
                "SELECT conversation_id FROM runs WHERE request_id = ?",
                (request_id,),
            ).fetchone()
        )
        return str(row[0]) if row is not None else None

    # -- event append / status -------------------------------------------------

    def append_events(
        self,
        request_id: str,
        events: Sequence[Tuple[EventType, Dict[str, Any]]],
        *,
        expected_conversation_id: Optional[str] = None,
    ) -> List[EventEnvelope]:
        """Persist a batch atomically; any invalid event rolls back the batch.

        ``run.status`` / ``run.terminal`` events drive the runs columns with
        the same transition checks :meth:`set_status` applies; the caller's
        captured conversation identity must match or the append is refused.
        """

        if not events:
            return []

        def _op(connection: sqlite3.Connection) -> List[EventEnvelope]:
            record = self._require_record_in(
                connection, request_id, expected_conversation_id
            )
            if record.status in {status.value for status in TERMINAL_RUN_STATUSES}:
                raise WorkbenchError(
                    WorkbenchErrorCode.event_after_terminal,
                    "run 已终态，拒绝追加事件",
                    details={"request_id": request_id, "status": record.status},
                )
            current = RunStatus(record.status)
            phase = record.phase
            sequence = record.last_sequence
            projection = dict(record.projection)
            terminal_at: Optional[str] = record.terminal_at
            now = utc_now_iso()
            envelopes: List[EventEnvelope] = []
            for event_type, raw_payload in events:
                payload = sanitize_payload(event_type, raw_payload)
                sequence += 1
                envelope = EventEnvelope(
                    type=event_type,
                    conversation_id=record.conversation_id,
                    request_id=request_id,
                    sequence=sequence,
                    timestamp=now,
                    payload=payload,
                )
                if event_type is EventType.run_status:
                    target = RunStatus(payload["status"])
                    if not (current is target is RunStatus.running and payload["phase"]
                            and payload["phase"] != phase):
                        ensure_transition(current, target)
                    current = target
                    phase = payload["phase"]
                elif event_type is EventType.run_terminal:
                    target = RunStatus(payload["status"])
                    ensure_transition(current, target)
                    current = target
                envelopes.append(envelope)
                projection = apply_event(projection, envelope)

            # Persist events first, then the run row with CAS semantics for
            # the terminal target (terminal lands exactly once).
            for envelope in envelopes:
                connection.execute(
                    "INSERT INTO run_events (request_id, sequence,"
                    " schema_version, type, timestamp, payload_json)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        request_id,
                        envelope.sequence,
                        envelope.schema_version,
                        envelope.type.value,
                        envelope.timestamp,
                        json.dumps(
                            envelope.payload,
                            ensure_ascii=False,
                            allow_nan=False,
                            separators=(",", ":"),
                        ),
                    ),
                )
            new_status = current.value
            if current in TERMINAL_RUN_STATUSES:
                placeholders = ", ".join("?" for _ in _TERMINAL_VALUES)
                cursor = connection.execute(
                    "UPDATE runs SET status = ?, phase = ?, last_sequence = ?,"
                    " projection_json = ?, updated_at = ?, terminal_at = ?"
                    " WHERE request_id = ? AND status NOT IN ({})".format(
                        placeholders
                    ),
                    (
                        new_status,
                        phase,
                        sequence,
                        json.dumps(
                            projection,
                            ensure_ascii=False,
                            allow_nan=False,
                            separators=(",", ":"),
                        ),
                        now,
                        terminal_at or now,
                        request_id,
                        *_TERMINAL_VALUES,
                    ),
                )
                if not cursor.rowcount:
                    raise WorkbenchError(
                        WorkbenchErrorCode.run_already_terminal,
                        "run 已处于终态，终态只能落一次",
                        details={"request_id": request_id},
                    )
            else:
                connection.execute(
                    "UPDATE runs SET status = ?, phase = ?, last_sequence = ?,"
                    " projection_json = ?, updated_at = ? WHERE request_id = ?",
                    (
                        new_status,
                        phase,
                        sequence,
                        json.dumps(
                            projection,
                            ensure_ascii=False,
                            allow_nan=False,
                            separators=(",", ":"),
                        ),
                        now,
                        request_id,
                    ),
                )
            return envelopes

        return self._store.transaction(_op)

    def set_status(
        self,
        request_id: str,
        target: RunStatus,
        *,
        expected_conversation_id: Optional[str] = None,
        phase: Optional[str] = None,
        error: str = "",
    ) -> EventEnvelope:
        """Convenience wrapper appending the matching status/terminal event."""

        record = self.get_run(request_id)
        if record is None:
            raise WorkbenchError(
                WorkbenchErrorCode.run_not_found,
                "run 不存在",
                details={"request_id": request_id},
            )
        event_type, payload = _status_event(
            target, record.phase if phase is None else phase, error
        )
        envelopes = self.append_events(
            request_id,
            [(event_type, payload)],
            expected_conversation_id=expected_conversation_id,
        )
        return envelopes[0]

    def interrupt_stale_runs(self) -> List[str]:
        """Mark non-terminal runs interrupted after an abnormal restart."""

        def _op(connection: sqlite3.Connection) -> List[str]:
            rows = connection.execute(
                "SELECT request_id FROM runs WHERE status IN ({})".format(
                    ", ".join("?" for _ in _ACTIVE_VALUES)
                ),
                _ACTIVE_VALUES,
            ).fetchall()
            interrupted: List[str] = []
            now = utc_now_iso()
            placeholders = ", ".join("?" for _ in _TERMINAL_VALUES)
            for row in rows:
                request_id = str(row[0])
                record = self._get_record_in(connection, request_id)
                sequence = record.last_sequence + 1
                envelope = EventEnvelope(
                    type=EventType.run_terminal,
                    conversation_id=record.conversation_id,
                    request_id=request_id,
                    sequence=sequence,
                    timestamp=now,
                    payload=sanitize_payload(
                        EventType.run_terminal,
                        {"status": RunStatus.interrupted.value, "error": "进程退出时请求未完成"},
                    ),
                )
                connection.execute(
                    "INSERT INTO run_events (request_id, sequence,"
                    " schema_version, type, timestamp, payload_json)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        request_id,
                        sequence,
                        envelope.schema_version,
                        envelope.type.value,
                        envelope.timestamp,
                        json.dumps(
                            envelope.payload,
                            ensure_ascii=False,
                            allow_nan=False,
                            separators=(",", ":"),
                        ),
                    ),
                )
                cursor = connection.execute(
                    "UPDATE runs SET status = ?, last_sequence = ?,"
                    " projection_json = ?, updated_at = ?, terminal_at = ?"
                    " WHERE request_id = ? AND status NOT IN ({})".format(
                        placeholders
                    ),
                    (
                        RunStatus.interrupted.value,
                        sequence,
                        json.dumps(
                            apply_event(record.projection, envelope),
                            ensure_ascii=False,
                            allow_nan=False,
                            separators=(",", ":"),
                        ),
                        now,
                        now,
                        request_id,
                        *_TERMINAL_VALUES,
                    ),
                )
                if cursor.rowcount:
                    interrupted.append(request_id)
            return interrupted

        return self._store.transaction(_op)

    # -- shared helpers ---------------------------------------------------------

    def _get_record_in(
        self, connection: sqlite3.Connection, request_id: str
    ) -> RunRecord:
        row = connection.execute(
            "SELECT {} FROM runs WHERE request_id = ?".format(_RUN_COLUMNS),
            (request_id,),
        ).fetchone()
        if row is None:
            raise WorkbenchError(
                WorkbenchErrorCode.run_not_found,
                "run 不存在",
                details={"request_id": request_id},
            )
        return _run_row_to_record(row)

    def _require_record_in(
        self,
        connection: sqlite3.Connection,
        request_id: str,
        expected_conversation_id: Optional[str],
    ) -> RunRecord:
        record = self._get_record_in(connection, request_id)
        if (
            expected_conversation_id is not None
            and record.conversation_id != expected_conversation_id
        ):
            raise WorkbenchError(
                WorkbenchErrorCode.run_not_found,
                "run 不属于该会话（captured context 校验失败）",
                details={
                    "request_id": request_id,
                    "expected_conversation_id": expected_conversation_id,
                },
            )
        return record


class RunCommitter:
    """Serialize per-run commit→publish so live order matches durable order."""

    def __init__(self, repository: RunRepository, hub: CommittedEventHub) -> None:
        self._repository = repository
        self._hub = hub
        self._guard = threading.Lock()
        self._locks: Dict[str, threading.Lock] = {}

    def _lock_for(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    def create_run(self, input: CreateRunInput, user_text: Optional[str] = None,
                   quoted_message: Optional[Dict[str, Any]] = None) -> CreatedRun:
        with self._lock_for("conversation:{}".format(input.conversation_id)):
            created = self._repository.create_run(input, user_text=user_text, quoted_message=quoted_message)
        if created.created and created.envelope is not None:
            self._hub.publish(created.envelope)
        return created

    def append_events(
        self,
        request_id: str,
        events: Sequence[Tuple[EventType, Dict[str, Any]]],
        *,
        expected_conversation_id: Optional[str] = None,
    ) -> List[EventEnvelope]:
        with self._lock_for("run:{}".format(request_id)):
            envelopes = self._repository.append_events(
                request_id,
                events,
                expected_conversation_id=expected_conversation_id,
            )
        for envelope in envelopes:
            self._hub.publish(envelope)
        return envelopes

    def set_status(
        self,
        request_id: str,
        target: RunStatus,
        *,
        expected_conversation_id: Optional[str] = None,
        phase: Optional[str] = None,
        error: str = "",
    ) -> EventEnvelope:
        record = self._repository.get_run(request_id)
        if record is None:
            raise WorkbenchError(
                WorkbenchErrorCode.run_not_found,
                "run 不存在",
                details={"request_id": request_id},
            )
        event_type, payload = _status_event(
            target, record.phase if phase is None else phase, error
        )
        envelopes = self.append_events(
            request_id,
            [(event_type, payload)],
            expected_conversation_id=expected_conversation_id,
        )
        return envelopes[0]
