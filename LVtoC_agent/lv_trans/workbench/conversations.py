"""Conversation repository: CAS updates, drafts, policy, and messages.

``revision`` lives on the ``conversations`` table and is mirrored into
``conversation_state`` in the same transaction; client edit operations carry
``expected_revision``, while server-side message appends only touch
``updated_at`` so an in-flight run cannot invalidate open drafts.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..common.message_quotes import read_message_quote
from .errors import WorkbenchError, WorkbenchErrorCode
from .models import (
    ACTIVE_RUN_STATUSES,
    AGENT_MODES,
    VI_PERMISSION_MODES,
    MAX_MESSAGE_PAYLOAD_BYTES,
    MESSAGE_PAYLOAD_VERSION,
    ConversationState,
    ConversationSummary,
    MessageKind,
    MessageRecord,
    MessageRole,
    ViFolderRef,
    new_id,
    utc_now_iso,
)
from .store import WorkbenchStore
from .projects import inherit_project_policy

DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 200


def _dump_json(value: Any) -> str:
    """Strict JSON encode: no NaN/Infinity, no arbitrary python objects."""

    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _require_json_payload(payload: Any, *, limit_bytes: int) -> str:
    try:
        encoded = _dump_json(payload)
    except (TypeError, ValueError) as error:
        raise WorkbenchError(
            WorkbenchErrorCode.invalid_argument,
            "消息 payload 不可 JSON 序列化",
            details={"error": str(error)},
        ) from error
    if len(encoded.encode("utf-8")) > limit_bytes:
        raise WorkbenchError(
            WorkbenchErrorCode.invalid_argument,
            "消息 payload 超过 {} 字节上限".format(limit_bytes),
        )
    return encoded


class ConversationRepository:
    def __init__(self, store: WorkbenchStore) -> None:
        self._store = store

    # -- create / read -----------------------------------------------------

    def create(self, title: str = "新对话", *, project_id: Optional[str] = None) -> ConversationSummary:
        now = utc_now_iso()
        conversation_id = new_id()

        def _op(connection: sqlite3.Connection) -> ConversationSummary:
            if project_id is not None and connection.execute(
                "SELECT 1 FROM settings_metadata WHERE scope = ?",
                ("workspace-project:" + project_id,),
            ).fetchone() is None:
                raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "项目不存在")
            connection.execute(
                "INSERT INTO conversations (id, title, created_at, updated_at,"
                " revision) VALUES (?, ?, ?, ?, 1)",
                (conversation_id, title, now, now),
            )
            connection.execute(
                "INSERT INTO conversation_state (conversation_id, revision,"
                " draft_json, attachment_refs_json, vi_permission_mode,"
                " approved_vi_paths_json, approved_vi_folders_json,"
                " legacy_extras_json, agent_mode) VALUES (?, 1, ?, ?, ?, ?, ?, ?, 'auto')",
                (
                    conversation_id,
                    _dump_json({"text": "", "notice": "", "vi_folders": []}),
                    _dump_json([]),
                    "ask",
                    _dump_json([]),
                    _dump_json([]),
                    _dump_json({"workspace_project_id": project_id} if project_id is not None else {}),
                ),
            )
            return ConversationSummary(
                id=conversation_id,
                title=title,
                created_at=now,
                updated_at=now,
                revision=1,
            )

        return self._store.transaction(_op)

    def get(self, conversation_id: str) -> Optional[ConversationSummary]:
        row = self._store.execute(
            lambda connection: connection.execute(
                "SELECT id, title, created_at, updated_at, revision, deleted_at"
                " FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
        )
        return _row_to_summary(row) if row is not None else None

    def list_conversations(
        self,
        *,
        limit: int = DEFAULT_LIST_LIMIT,
        cursor: Optional[str] = None,
        include_deleted: bool = False,
    ) -> Tuple[List[ConversationSummary], Optional[str]]:
        """Keyset pagination over (updated_at DESC, id DESC)."""

        bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
        clauses: List[str] = []
        parameters: List[Any] = []
        if not include_deleted:
            clauses.append("deleted_at IS NULL")
        if cursor:
            try:
                cursor_updated_at, cursor_id = cursor.split("|", 1)
            except ValueError as error:
                raise WorkbenchError(
                    WorkbenchErrorCode.invalid_argument, "无效的会话分页游标"
                ) from error
            clauses.append("(updated_at < ? OR (updated_at = ? AND id < ?))")
            parameters.extend([cursor_updated_at, cursor_updated_at, cursor_id])
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        sql = (
            "SELECT id, title, created_at, updated_at, revision, deleted_at"
            " FROM conversations{} ORDER BY updated_at DESC, id DESC LIMIT {}".format(
                where, bounded + 1
            )
        )

        def _op(connection: sqlite3.Connection) -> List[Any]:
            return connection.execute(sql, parameters).fetchall()

        rows = self._store.execute(_op)
        more = len(rows) > bounded
        items = [_row_to_summary(row) for row in rows[:bounded]]
        next_cursor = None
        if more and items:
            last = items[-1]
            next_cursor = "{}|{}".format(last.updated_at, last.id)
        return items, next_cursor

    # -- client CAS updates -------------------------------------------------

    def rename(
        self, conversation_id: str, title: str, expected_revision: int
    ) -> ConversationSummary:
        now = utc_now_iso()

        def _op(connection: sqlite3.Connection) -> ConversationSummary:
            _cas_update(
                connection,
                conversation_id,
                expected_revision,
                "UPDATE conversations SET title = ?, updated_at = ?,"
                " revision = revision + 1 WHERE id = ? AND revision = ?"
                " AND deleted_at IS NULL",
                (title, now, conversation_id, expected_revision),
            )
            _mirror_state_revision(
                connection, conversation_id, expected_revision + 1
            )
            return _summary_in(connection, conversation_id)

        return self._store.transaction(_op)

    def save_state(
        self, conversation_id: str, expected_revision: int, state: ConversationState
    ) -> ConversationState:
        """Atomically persist draft/policy/approved-path state with CAS."""

        if state.agent_mode not in AGENT_MODES or state.vi_permission_mode not in VI_PERMISSION_MODES:
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "未知会话策略模式")
        now = utc_now_iso()
        draft_json = _dump_json(
            {
                "text": state.draft_text,
                "notice": state.draft_notice,
                "quote": read_message_quote(state.draft_quote),
                "vi_folders": [
                    {
                        "path": item.path,
                        "count": item.count,
                        "pending": item.pending,
                        "needs_confirmation": item.needs_confirmation,
                    }
                    for item in state.vi_folders
                ],
            }
        )

        def _op(connection: sqlite3.Connection) -> ConversationState:
            _cas_update(
                connection,
                conversation_id,
                expected_revision,
                "UPDATE conversations SET updated_at = ?, revision = revision + 1"
                " WHERE id = ? AND revision = ? AND deleted_at IS NULL",
                (now, conversation_id, expected_revision),
            )
            new_revision = expected_revision + 1
            connection.execute(
                "UPDATE conversation_state SET revision = ?, draft_json = ?,"
                " attachment_refs_json = ?, vi_permission_mode = ?,"
                " approved_vi_paths_json = ?, approved_vi_folders_json = ?,"
                " legacy_extras_json = ?, agent_mode = ? WHERE conversation_id = ?",
                (
                    new_revision,
                    draft_json,
                    _dump_json(list(state.attachments)),
                    state.vi_permission_mode,
                    _dump_json(list(state.approved_vi_paths)),
                    _dump_json(list(state.approved_vi_folders)),
                    _dump_json(state.legacy_extras),
                    state.agent_mode,
                    conversation_id,
                ),
            )
            return ConversationState(
                conversation_id=conversation_id,
                revision=new_revision,
                draft_text=state.draft_text,
                draft_quote=read_message_quote(state.draft_quote),
                draft_notice=state.draft_notice,
                attachments=state.attachments,
                vi_folders=state.vi_folders,
                vi_permission_mode=state.vi_permission_mode,
                approved_vi_paths=state.approved_vi_paths,
                approved_vi_folders=state.approved_vi_folders,
                legacy_extras=state.legacy_extras,
                agent_mode=state.agent_mode,
            )

        return self._store.transaction(_op)

    def delete(self, conversation_id: str, expected_revision: int) -> None:
        """Soft delete; refuses while the conversation still has an active run."""

        now = utc_now_iso()

        def _op(connection: sqlite3.Connection) -> None:
            active_values = [status.value for status in ACTIVE_RUN_STATUSES]
            placeholders = ", ".join("?" for _ in active_values)
            active = connection.execute(
                "SELECT COUNT(*) FROM runs WHERE conversation_id = ?"
                " AND status IN ({})".format(placeholders),
                (conversation_id, *active_values),
            ).fetchone()[0]
            if active:
                raise WorkbenchError(
                    WorkbenchErrorCode.active_run_exists,
                    "会话仍有运行中的请求，禁止删除",
                )
            _cas_update(
                connection,
                conversation_id,
                expected_revision,
                "UPDATE conversations SET deleted_at = ?, revision = revision + 1"
                " WHERE id = ? AND revision = ? AND deleted_at IS NULL",
                (now, conversation_id, expected_revision),
            )
            _mirror_state_revision(connection, conversation_id, expected_revision + 1)

        self._store.transaction(_op)

    def get_state(self, conversation_id: str) -> Optional[ConversationState]:
        def _op(connection: sqlite3.Connection) -> Optional[Tuple[Any, ...]]:
            row = connection.execute(
                "SELECT s.draft_json, s.attachment_refs_json,"
                " s.vi_permission_mode, s.approved_vi_paths_json,"
                " s.approved_vi_folders_json, s.legacy_extras_json, c.revision, s.agent_mode"
                " FROM conversation_state s JOIN conversations c"
                " ON c.id = s.conversation_id WHERE s.conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if row is not None:
                row = list(row)
                mode, folders = inherit_project_policy(connection, json.loads(row[5]), str(row[2]), json.loads(row[4]))
                row[2], row[4] = mode, _dump_json(folders)
            return row

        row = self._store.execute(_op)
        if row is None:
            return None
        draft = json.loads(row[0])
        folders_raw = draft.get("vi_folders", [])
        folders = tuple(
            ViFolderRef(
                path=str(item.get("path", "")),
                count=int(item.get("count", 0)),
                pending=bool(item.get("pending", False)),
                needs_confirmation=bool(item.get("needs_confirmation", False)),
            )
            for item in folders_raw
            if isinstance(item, dict)
        )
        return ConversationState(
            conversation_id=conversation_id,
            revision=int(row[6]),
            draft_text=str(draft.get("text", "")),
            draft_quote=read_message_quote(draft.get("quote")),
            draft_notice=str(draft.get("notice", "")),
            attachments=tuple(str(item) for item in json.loads(row[1])),
            vi_folders=folders,
            vi_permission_mode=str(row[2]),
            approved_vi_paths=tuple(str(item) for item in json.loads(row[3])),
            approved_vi_folders=tuple(str(item) for item in json.loads(row[4])),
            legacy_extras=dict(json.loads(row[5])),
            agent_mode=str(row[7]),
        )

    # -- messages -----------------------------------------------------------

    def append_message(
        self,
        conversation_id: str,
        *,
        request_id: str,
        role: MessageRole,
        kind: MessageKind,
        body: Dict[str, Any],
    ) -> MessageRecord:
        """Server-side append: assigns the next ordinal in the same transaction."""

        payload: Dict[str, Any] = dict(body)
        payload["role"] = role.value
        if kind is MessageKind.tool_memory:
            payload["kind"] = kind.value
        encoded = _require_json_payload(payload, limit_bytes=MAX_MESSAGE_PAYLOAD_BYTES)
        message_id = new_id()

        def _op(connection: sqlite3.Connection) -> MessageRecord:
            row = connection.execute(
                "SELECT deleted_at FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
            if row is None:
                raise WorkbenchError(
                    WorkbenchErrorCode.conversation_not_found,
                    "会话不存在",
                    details={"conversation_id": conversation_id},
                )
            if row[0] is not None:
                raise WorkbenchError(
                    WorkbenchErrorCode.conversation_not_found,
                    "会话已删除",
                    details={"conversation_id": conversation_id},
                )
            ordinal = connection.execute(
                "SELECT COALESCE(MAX(ordinal), 0) + 1 FROM messages"
                " WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()[0]
            connection.execute(
                "INSERT INTO messages (id, conversation_id, request_id, ordinal,"
                " role, kind, payload_version, payload_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    message_id,
                    conversation_id,
                    request_id or None,
                    ordinal,
                    role.value,
                    kind.value,
                    MESSAGE_PAYLOAD_VERSION,
                    encoded,
                ),
            )
            connection.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (utc_now_iso(), conversation_id),
            )
            return MessageRecord(
                id=message_id,
                conversation_id=conversation_id,
                ordinal=int(ordinal),
                request_id=request_id,
                role=role.value,
                kind=kind.value,
                payload_version=MESSAGE_PAYLOAD_VERSION,
                payload=json.loads(encoded),
            )

        return self._store.transaction(_op)

    def get_message(self, conversation_id: str, message_id: str) -> Optional[MessageRecord]:
        row = self._store.execute(
            lambda connection: connection.execute(
                "SELECT id, conversation_id, request_id, ordinal, role, kind, payload_version, payload_json"
                " FROM messages WHERE conversation_id = ? AND id = ?",
                (conversation_id, message_id),
            ).fetchone()
        )
        return _row_to_message(row) if row is not None else None

    def get_user_message(
        self, conversation_id: str, request_id: str
    ) -> Optional[MessageRecord]:
        """Read the persisted submission echo, never reconstruct its body."""

        row = self._store.execute(
            lambda connection: connection.execute(
                "SELECT m.id, m.conversation_id, m.request_id, m.ordinal, m.role, m.kind,"
                " m.payload_version, m.payload_json FROM messages m"
                " LEFT JOIN run_acceptances a ON a.request_id = m.request_id"
                " WHERE m.conversation_id = ? AND m.request_id = ?"
                " AND m.role = ? AND m.kind = ?"
                " AND (a.user_message_id IS NULL OR a.user_message_id = m.id)"
                " ORDER BY m.ordinal LIMIT 1",
                (conversation_id, request_id, MessageRole.user.value, MessageKind.message.value),
            ).fetchone()
        )
        return _row_to_message(row) if row is not None else None

    def list_message_page(
        self,
        conversation_id: str,
        *,
        after_ordinal: Optional[int] = None,
        before_ordinal: Optional[int] = None,
        latest: bool = False,
        limit: int = MAX_LIST_LIMIT,
    ) -> Tuple[List[MessageRecord], Optional[int], Optional[int]]:
        """Visible history page; backwards selection is returned ascending.

        Keep the legacy after=0 default and forward cursor convention. The
        backwards cursor is exclusive and only present when older rows exist.
        Read visibility and rows on the same store executor turn.
        """

        if (
            (after_ordinal is not None and (before_ordinal is not None or latest))
            or (latest and before_ordinal is not None)
            or (after_ordinal is not None and after_ordinal < 0)
            or (before_ordinal is not None and before_ordinal < 1)
        ):
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "消息分页参数不兼容或无效"
            )
        bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
        backwards = latest or before_ordinal is not None

        def _op(connection: sqlite3.Connection) -> Tuple[List[MessageRecord], Optional[int], Optional[int]]:
            visible = connection.execute(
                "SELECT deleted_at FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
            if visible is None or visible[0] is not None:
                raise WorkbenchError(
                    WorkbenchErrorCode.conversation_not_found, "会话不存在或已删除"
                )
            parameters: List[Any] = [conversation_id]
            clause = ""
            if before_ordinal is not None:
                clause = " AND ordinal < ?"
                parameters.append(before_ordinal)
            elif not latest:
                clause = " AND ordinal > ?"
                parameters.append(after_ordinal if after_ordinal is not None else 0)
            parameters.append(bounded + 1)
            rows = connection.execute(
                "SELECT id, conversation_id, request_id, ordinal, role, kind,"
                " payload_version, payload_json FROM messages"
                " WHERE conversation_id = ?{} ORDER BY ordinal {} LIMIT ?".format(
                    clause, "DESC" if backwards else "ASC"
                ),
                parameters,
            ).fetchall()
            more = len(rows) > bounded
            records = [_row_to_message(row) for row in rows[:bounded]]
            if backwards:
                records.reverse()
                return records, None, records[0].ordinal if more and records else None
            # Existing callers follow an additional empty page at an exact
            # limit boundary; retain that after cursor behavior.
            return records, records[-1].ordinal if len(records) == bounded else None, None

        return self._store.execute(_op)

    def capture_history_ordinal(self, conversation_id: str) -> int:
        """Bound a message prefix under the supported append-only writers.

        This is not a transaction snapshot for arbitrary SQL updates/deletes.
        Each subsequent bounded page releases the shared executor independently.
        """
        def _op(connection: sqlite3.Connection) -> int:
            cursor = connection.execute(
                "SELECT COALESCE(MAX(ordinal), 0) FROM messages WHERE conversation_id = ?",
                (conversation_id,),
            )
            try:
                return int(cursor.fetchone()[0])
            finally:
                cursor.close()

        return self._store.execute(_op)

    def list_messages(
        self,
        conversation_id: str,
        *,
        after_ordinal: int = 0,
        limit: int = MAX_LIST_LIMIT,
        through_ordinal: Optional[int] = None,
    ) -> List[MessageRecord]:
        bounded = max(1, min(int(limit), MAX_LIST_LIMIT))

        def _op(connection: sqlite3.Connection) -> List[MessageRecord]:
            query = (
                "SELECT id, conversation_id, request_id, ordinal, role, kind,"
                " payload_version, payload_json FROM messages"
                " WHERE conversation_id = ? AND ordinal > ?"
            )
            parameters: Tuple[Any, ...] = (conversation_id, after_ordinal)
            if through_ordinal is not None:
                query += " AND ordinal <= ?"
                parameters += (through_ordinal,)
            cursor = connection.execute(query + " ORDER BY ordinal LIMIT ?", parameters + (bounded,))
            try:
                return [_row_to_message(row) for row in cursor.fetchall()]
            finally:
                cursor.close()

        return self._store.execute(_op)


# -- helpers ---------------------------------------------------------------


def _row_to_message(row: Sequence[Any]) -> MessageRecord:
    return MessageRecord(
        id=str(row[0]),
        conversation_id=str(row[1]),
        request_id=str(row[2]) if row[2] is not None else "",
        ordinal=int(row[3]),
        role=str(row[4]),
        kind=str(row[5]),
        payload_version=int(row[6]),
        payload=json.loads(row[7]),
    )


def _row_to_summary(row: Sequence[Any]) -> ConversationSummary:
    return ConversationSummary(
        id=str(row[0]),
        title=str(row[1]),
        created_at=str(row[2]),
        updated_at=str(row[3]),
        revision=int(row[4]),
        deleted=row[5] is not None,
    )


def _summary_in(
    connection: sqlite3.Connection, conversation_id: str
) -> ConversationSummary:
    row = connection.execute(
        "SELECT id, title, created_at, updated_at, revision, deleted_at"
        " FROM conversations WHERE id = ?",
        (conversation_id,),
    ).fetchone()
    if row is None:
        raise WorkbenchError(
            WorkbenchErrorCode.conversation_not_found,
            "会话不存在",
            details={"conversation_id": conversation_id},
        )
    return _row_to_summary(row)


def _cas_update(
    connection: sqlite3.Connection,
    conversation_id: str,
    expected_revision: int,
    statement: str,
    parameters: Sequence[Any],
) -> None:
    cursor = connection.execute(statement, parameters)
    if cursor.rowcount:
        return
    row = connection.execute(
        "SELECT revision, deleted_at FROM conversations WHERE id = ?",
        (conversation_id,),
    ).fetchone()
    if row is None or row[1] is not None:
        raise WorkbenchError(
            WorkbenchErrorCode.conversation_not_found,
            "会话不存在或已删除",
            details={"conversation_id": conversation_id},
        )
    raise WorkbenchError(
        WorkbenchErrorCode.stale_revision,
        "会话已更新，请刷新后重试",
        details={
            "conversation_id": conversation_id,
            "expected_revision": expected_revision,
            "current_revision": int(row[0]),
        },
    )


def _mirror_state_revision(
    connection: sqlite3.Connection, conversation_id: str, revision: int
) -> None:
    connection.execute(
        "UPDATE conversation_state SET revision = ? WHERE conversation_id = ?",
        (revision, conversation_id),
    )
