"""One-shot import of the legacy schema-2 conversations JSON archive.

Implements design §5.3.  Failure is always preferred over guessing: an
unreadable or corrupt source is never treated as empty history, a backup is
verified before any DB write, and the source hash is re-verified inside the
import transaction so a legacy desktop instance still writing the archive
rolls the whole import back.  The legacy field vocabulary below is a
self-held copy — the workbench never imports the Tk desktop modules.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .errors import WorkbenchError, WorkbenchErrorCode
from .locking import SingleInstanceLock
from .models import (
    DEFAULT_VI_PERMISSION_MODE,
    MAX_IMPORT_SOURCE_BYTES,
    MAX_MESSAGE_PAYLOAD_BYTES,
    MESSAGE_PAYLOAD_VERSION,
    MigrationDiagnostic,
    MigrationResult,
    ViFolderRef,
    looks_like_credential_field,
    new_id,
    utc_now_iso,
)
from .store import WorkbenchStore

LEGACY_SCHEMA_VERSION = 2

# 忙状态集合副本：来源 lv_trans/desktop/state.py:13-24（不 import 桌面模块）。
LEGACY_BUSY_STATUSES = frozenset(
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
# VI 权限模式副本：来源旧 desktop_app.py:71-74（D5 已删除，见 git 历史）。
LEGACY_VI_PERMISSION_MODES = frozenset({"ask", "auto", "full"})
LEGACY_ROLES = frozenset({"user", "assistant", "system"})

# schema-2 已知字段（序列化侧：旧 desktop_app.py（D5 已删除，见 git 历史）、
# desktop_client.py:1460-1494 persisted_tool_memory）。
KNOWN_CONVERSATION_FIELDS = frozenset(
    {
        "id",
        "schema_version",
        "title",
        "updated_at",
        "messages",
        "approved_vi_paths",
        "approved_vi_folders",
        "vi_permission_mode",
        "draft",
    }
)
KNOWN_DRAFT_FIELDS = frozenset({"text", "attachments", "vi_folders", "notice"})
KNOWN_VI_FOLDER_FIELDS = frozenset(
    {"path", "count", "pending", "needs_confirmation"}
)
KNOWN_MESSAGE_FIELDS = frozenset(
    {
        "request_id",
        "status",
        "model",
        "provider",
        "agent_mode",
        "reasoning_effort",
        "content",
        "reasoning",
        "error",
        "tool_activity",
    }
)
KNOWN_TOOL_MEMORY_FIELDS = frozenset(
    {
        "content",
        "hidden",
        "kind",
        "memory_key",
        "tool_name",
        "local_path",
        "target",
        "ok",
        "degraded",
        "subvi_paths",
        "logic_tree_paths",
        "logic_tree_file",
        "cached",
        "vi_name",
        "compact_summary",
        "critical_facts",
        "fact_capture_complete",
        "polish_status",
        "degradation_reasons",
        "analysis_file",
        "evidence_kind",
        "coverage_complete",
        "pseudo_total_chars",
    }
)


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _epoch_to_iso(epoch: Any) -> Optional[str]:
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


@dataclass
class _ConvertedMessage:
    ordinal: int
    role: str
    kind: str
    request_id: str
    payload: Dict[str, Any]


@dataclass
class _ConvertedConversation:
    conversation_id: str
    title: str
    created_at: str
    updated_at: str
    draft_text: str
    draft_notice: str
    attachments: List[str]
    vi_folders: List[Dict[str, Any]]
    vi_permission_mode: str
    approved_vi_paths: List[str]
    approved_vi_folders: List[str]
    legacy_extras: Dict[str, Any]
    messages: List[_ConvertedMessage] = field(default_factory=list)


def _split_fields(
    source: Dict[str, Any],
    known: frozenset,
    *,
    conversation_id: str,
    path_prefix: str,
    diagnostics: List[MigrationDiagnostic],
    counts: Dict[str, int],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Split unknown keys into safe legacy extras vs quarantined credentials."""

    payload: Dict[str, Any] = {}
    extras: Dict[str, Any] = {}
    for key, value in source.items():
        if key in known:
            payload[key] = value
            continue
        if looks_like_credential_field(key):
            # 只按字段名隔离：值不落库，也不进入诊断文本。
            digest = hashlib.sha256(_dump(value).encode("utf-8")).hexdigest()[:8]
            diagnostics.append(
                MigrationDiagnostic(
                    code="credential_field_quarantined",
                    message="可疑凭据字段已隔离（值保留在原备份中）",
                    conversation_id=conversation_id,
                    field_path="{}{}".format(path_prefix, key),
                )
            )
            diagnostics.append(
                MigrationDiagnostic(
                    code="credential_field_digest",
                    message=digest,
                    conversation_id=conversation_id,
                    field_path="{}{}".format(path_prefix, key),
                )
            )
            counts["credential_fields_quarantined"] = (
                counts.get("credential_fields_quarantined", 0) + 1
            )
            continue
        extras["{}{}".format(path_prefix, key)] = value
    return payload, extras


def _convert_conversation(
    entry: Dict[str, Any],
    seen_ids: set,
    diagnostics: List[MigrationDiagnostic],
    counts: Dict[str, int],
    import_time_iso: str,
) -> Optional[_ConvertedConversation]:
    conversation_id = str(entry.get("id") or "").strip()
    if not conversation_id:
        diagnostics.append(
            MigrationDiagnostic(
                code="conversation_invalid",
                message="会话缺少 id，整条跳过",
            )
        )
        counts["conversations_skipped_invalid"] = (
            counts.get("conversations_skipped_invalid", 0) + 1
        )
        return None
    if conversation_id in seen_ids:
        regenerated = new_id()
        diagnostics.append(
            MigrationDiagnostic(
                code="conversation_id_regenerated",
                message="重复会话 id 已重新生成",
                conversation_id=regenerated,
                field_path=conversation_id,
            )
        )
        counts["ids_regenerated"] = counts.get("ids_regenerated", 0) + 1
        conversation_id = regenerated
    seen_ids.add(conversation_id)

    schema_version = entry.get("schema_version")
    if schema_version != LEGACY_SCHEMA_VERSION:
        diagnostics.append(
            MigrationDiagnostic(
                code="conversation_schema_version_assumed",
                message="schema_version 缺失或低于 2，按 schema 2 导入",
                conversation_id=conversation_id,
                field_path="schema_version={}".format(schema_version),
            )
        )

    payload_fields, extras = _split_fields(
        entry,
        KNOWN_CONVERSATION_FIELDS,
        conversation_id=conversation_id,
        path_prefix="",
        diagnostics=diagnostics,
        counts=counts,
    )

    title = str(payload_fields.get("title") or "新对话")
    updated_at_iso = _epoch_to_iso(payload_fields.get("updated_at"))
    if updated_at_iso is None:
        diagnostics.append(
            MigrationDiagnostic(
                code="conversation_updated_at_invalid",
                message="updated_at 无法解析，使用导入时刻",
                conversation_id=conversation_id,
                field_path="updated_at",
            )
        )
        updated_at_iso = import_time_iso
    # schema-2 没有 created_at：一律由 updated_at 合成，不伪造更早的历史。
    created_at_iso = updated_at_iso
    diagnostics.append(
        MigrationDiagnostic(
            code="created_at_from_updated_at",
            message="schema-2 无 created_at，已由 updated_at 合成",
            conversation_id=conversation_id,
            field_path="created_at",
        )
    )
    counts["created_at_synthesized"] = counts.get("created_at_synthesized", 0) + 1

    mode = payload_fields.get("vi_permission_mode")
    if mode not in LEGACY_VI_PERMISSION_MODES:
        if mode is not None:
            extras["vi_permission_mode"] = mode
            diagnostics.append(
                MigrationDiagnostic(
                    code="vi_permission_mode_invalid",
                    message="vi_permission_mode 非法，回退为 ask",
                    conversation_id=conversation_id,
                    field_path="vi_permission_mode={}".format(mode),
                )
            )
        mode = DEFAULT_VI_PERMISSION_MODE

    approved_paths = _string_list(
        payload_fields.get("approved_vi_paths"),
        conversation_id,
        "approved_vi_paths",
        extras,
        diagnostics,
    )
    approved_folders = _string_list(
        payload_fields.get("approved_vi_folders"),
        conversation_id,
        "approved_vi_folders",
        extras,
        diagnostics,
    )

    draft_text = ""
    draft_notice = ""
    attachments: List[str] = []
    vi_folders: List[Dict[str, Any]] = []
    draft = payload_fields.get("draft")
    if draft is not None:
        if not isinstance(draft, dict):
            extras["draft"] = draft
            diagnostics.append(
                MigrationDiagnostic(
                    code="draft_invalid",
                    message="draft 不是对象，整体移入 legacy extras",
                    conversation_id=conversation_id,
                    field_path="draft",
                )
            )
        else:
            draft_payload, draft_extras = _split_fields(
                draft,
                KNOWN_DRAFT_FIELDS,
                conversation_id=conversation_id,
                path_prefix="draft.",
                diagnostics=diagnostics,
                counts=counts,
            )
            extras.update(draft_extras)
            draft_text = str(draft_payload.get("text") or "")
            draft_notice = str(draft_payload.get("notice") or "")
            attachments = _string_list(
                draft_payload.get("attachments"),
                conversation_id,
                "draft.attachments",
                extras,
                diagnostics,
            )
            raw_folders = draft_payload.get("vi_folders")
            if raw_folders is not None and not isinstance(raw_folders, list):
                extras["draft.vi_folders"] = raw_folders
                diagnostics.append(
                    MigrationDiagnostic(
                        code="draft_vi_folders_invalid",
                        message="draft.vi_folders 不是数组",
                        conversation_id=conversation_id,
                        field_path="draft.vi_folders",
                    )
                )
            elif isinstance(raw_folders, list):
                for index, raw in enumerate(raw_folders):
                    if not isinstance(raw, dict) or not str(raw.get("path") or "").strip():
                        extras["draft.vi_folders[{}]".format(index)] = raw
                        diagnostics.append(
                            MigrationDiagnostic(
                                code="draft_vi_folder_invalid",
                                message="draft.vi_folders 项缺少 path",
                                conversation_id=conversation_id,
                                field_path="draft.vi_folders[{}]".format(index),
                            )
                        )
                        continue
                    item_fields, item_extras = _split_fields(
                        raw,
                        KNOWN_VI_FOLDER_FIELDS,
                        conversation_id=conversation_id,
                        path_prefix="draft.vi_folders[{}].".format(index),
                        diagnostics=diagnostics,
                        counts=counts,
                    )
                    extras.update(item_extras)
                    folder = ViFolderRef(
                        path=str(item_fields["path"]),
                        count=_nonnegative_int(item_fields.get("count", 0)),
                        pending=bool(item_fields.get("pending", False)),
                        needs_confirmation=bool(
                            item_fields.get("needs_confirmation", False)
                        ),
                    )
                    vi_folders.append(
                        {
                            "path": folder.path,
                            "count": folder.count,
                            "pending": folder.pending,
                            "needs_confirmation": folder.needs_confirmation,
                        }
                    )
            if draft_text or draft_notice or attachments or vi_folders:
                counts["drafts_imported"] = counts.get("drafts_imported", 0) + 1

    converted = _ConvertedConversation(
        conversation_id=conversation_id,
        title=title,
        created_at=created_at_iso,
        updated_at=updated_at_iso,
        draft_text=draft_text,
        draft_notice=draft_notice,
        attachments=attachments,
        vi_folders=vi_folders,
        vi_permission_mode=str(mode),
        approved_vi_paths=approved_paths,
        approved_vi_folders=approved_folders,
        legacy_extras=extras,
    )

    messages = payload_fields.get("messages")
    if messages is not None and not isinstance(messages, list):
        extras["messages"] = messages
        diagnostics.append(
            MigrationDiagnostic(
                code="messages_invalid",
                message="messages 不是数组",
                conversation_id=conversation_id,
                field_path="messages",
            )
        )
        messages = []
    for index, raw_message in enumerate(messages or []):
        converted_message = _convert_message(
            raw_message,
            conversation_id,
            index,
            diagnostics,
            counts,
        )
        if converted_message is not None:
            converted.messages.append(converted_message)
    return converted


def _convert_message(
    raw: Any,
    conversation_id: str,
    index: int,
    diagnostics: List[MigrationDiagnostic],
    counts: Dict[str, int],
) -> Optional[_ConvertedMessage]:
    field_path = "messages[{}]".format(index)
    if not isinstance(raw, dict):
        diagnostics.append(
            MigrationDiagnostic(
                code="message_invalid",
                message="消息不是对象，整条跳过",
                conversation_id=conversation_id,
                field_path=field_path,
            )
        )
        counts["messages_skipped_invalid"] = counts.get("messages_skipped_invalid", 0) + 1
        return None
    role = str(raw.get("role") or "")
    if role not in LEGACY_ROLES:
        diagnostics.append(
            MigrationDiagnostic(
                code="message_invalid",
                message="消息 role 非法，整条跳过",
                conversation_id=conversation_id,
                field_path="{}.role={}".format(field_path, role),
            )
        )
        counts["messages_skipped_invalid"] = counts.get("messages_skipped_invalid", 0) + 1
        return None
    is_tool_memory = raw.get("kind") == "tool_memory"
    known = KNOWN_TOOL_MEMORY_FIELDS if is_tool_memory else KNOWN_MESSAGE_FIELDS
    payload, extras = _split_fields(
        raw,
        known | {"role"},
        conversation_id=conversation_id,
        path_prefix="{}.".format(field_path),
        diagnostics=diagnostics,
        counts=counts,
    )
    payload["role"] = role
    if extras:
        payload["legacy_extras"] = extras
    request_id = ""
    if not is_tool_memory and "request_id" in payload:
        request_id = str(payload.pop("request_id") or "")

    if not is_tool_memory:
        status = str(payload.get("status") or "")
        if status in LEGACY_BUSY_STATUSES:
            payload["status"] = "interrupted"
            payload["legacy_interrupted"] = True
            diagnostics.append(
                MigrationDiagnostic(
                    code="message_interrupted_from_busy",
                    message="忙状态消息标记为 interrupted（legacy）",
                    conversation_id=conversation_id,
                    field_path="{}.status={}".format(field_path, status),
                )
            )
            counts["busy_messages_interrupted"] = (
                counts.get("busy_messages_interrupted", 0) + 1
            )
    else:
        counts["tool_memories_imported"] = (
            counts.get("tool_memories_imported", 0) + 1
        )

    try:
        encoded = _dump(payload).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError):
        diagnostics.append(
            MigrationDiagnostic(
                code="message_invalid",
                message="消息不可序列化为 JSON，整条跳过",
                conversation_id=conversation_id,
                field_path=field_path,
            )
        )
        counts["messages_skipped_invalid"] = counts.get("messages_skipped_invalid", 0) + 1
        return None
    if len(encoded) > MAX_MESSAGE_PAYLOAD_BYTES:
        diagnostics.append(
            MigrationDiagnostic(
                code="message_too_large",
                message="消息超过 {} 字节上限，整条跳过（保留在原备份）".format(
                    MAX_MESSAGE_PAYLOAD_BYTES
                ),
                conversation_id=conversation_id,
                field_path=field_path,
            )
        )
        counts["messages_skipped_too_large"] = (
            counts.get("messages_skipped_too_large", 0) + 1
        )
        return None
    counts["messages_imported"] = counts.get("messages_imported", 0) + 1
    return _ConvertedMessage(
        ordinal=0,  # assigned in import order below
        role=role,
        kind="tool_memory" if is_tool_memory else "message",
        request_id=request_id,
        payload=payload,
    )


def _string_list(
    raw: Any,
    conversation_id: str,
    field: str,
    extras: Dict[str, Any],
    diagnostics: List[MigrationDiagnostic],
) -> List[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        extras[field] = raw
        diagnostics.append(
            MigrationDiagnostic(
                code="path_list_invalid",
                message="{} 不是数组".format(field),
                conversation_id=conversation_id,
                field_path=field,
            )
        )
        return []
    values: List[str] = []
    for index, item in enumerate(raw):
        if isinstance(item, str) and item.strip():
            values.append(item)
        else:
            extras["{}[{}]".format(field, index)] = item
            diagnostics.append(
                MigrationDiagnostic(
                    code="path_list_item_invalid",
                    message="{} 项不是非空字符串".format(field),
                    conversation_id=conversation_id,
                    field_path="{}[{}]".format(field, index),
                )
            )
    return values


def _nonnegative_int(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed >= 0 else 0


def _write_verified_backup(source_bytes: bytes, source: Path, source_hash: str) -> Path:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup = source.with_name(
        "{}.pre-import.{}.{}.json".format(source.stem, stamp, source_hash[:8])
    )
    temporary = backup.with_suffix(backup.suffix + ".tmp")
    try:
        with open(temporary, "wb") as handle:
            handle.write(source_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, backup)
        if _sha256(backup.read_bytes()) != source_hash:
            raise OSError("备份内容校验失败")
    except OSError as error:
        raise WorkbenchError(
            WorkbenchErrorCode.migration_backup_failed,
            "迁移备份失败，已停止（原档未改写）",
            details={"backup": str(backup), "error": str(error)},
        ) from error
    return backup


def _import_record_exists(
    connection: sqlite3.Connection, source_hash: str
) -> Optional[sqlite3.Row]:
    return connection.execute(
        "SELECT source_path, backup_path, result_json, diagnostics_json"
        " FROM import_records WHERE source_sha256 = ?",
        (source_hash,),
    ).fetchone()


def run_json_migration(
    store: WorkbenchStore,
    source_path: Path,
    *,
    lock: SingleInstanceLock,
) -> MigrationResult:
    """Import the legacy archive once; see the module docstring for guarantees."""

    lock.require("JSON 会话迁移")
    source = Path(source_path)
    import_time_iso = utc_now_iso()

    # 1) 源读取与预检：读失败绝不当空历史。
    try:
        source_bytes = source.read_bytes()
    except OSError as error:
        raise WorkbenchError(
            WorkbenchErrorCode.migration_invalid_source,
            "无法读取迁移源文件（不当作空历史处理）",
            details={"source": str(source), "error": str(error)},
        ) from error
    if len(source_bytes) > MAX_IMPORT_SOURCE_BYTES:
        raise WorkbenchError(
            WorkbenchErrorCode.migration_too_large,
            "迁移源超过 {} 字节上限".format(MAX_IMPORT_SOURCE_BYTES),
            details={"source": str(source), "size": len(source_bytes)},
        )
    recovery = source.with_name(source.stem + ".recovery.json")
    if recovery.exists():
        try:
            recovery_bytes = recovery.read_bytes()
        except OSError as error:
            raise WorkbenchError(
                WorkbenchErrorCode.migration_recovery_pending,
                "存在恢复文件但无法读取，迁移暂停",
                details={"recovery": str(recovery), "error": str(error)},
            ) from error
        if _sha256(recovery_bytes) != _sha256(source_bytes):
            raise WorkbenchError(
                WorkbenchErrorCode.migration_recovery_pending,
                "conversations.recovery.json 与主档不一致，需先在旧桌面完成恢复",
                details={"recovery": str(recovery)},
            )

    source_hash = _sha256(source_bytes)

    already = store.execute(
        lambda connection: _import_record_exists(connection, source_hash)
    )
    if already is not None:
        return MigrationResult(
            source_path=str(source),
            source_sha256=source_hash,
            backup_path=str(already[1]),
            already_imported=True,
            counts=dict(json.loads(already[2])),
            diagnostics=tuple(
                MigrationDiagnostic(**item) for item in json.loads(already[3])
            ),
        )

    try:
        parsed = json.loads(source_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise WorkbenchError(
            WorkbenchErrorCode.migration_invalid_source,
            "迁移源不是合法 JSON",
            details={"source": str(source), "error": str(error)},
        ) from error
    if not isinstance(parsed, list):
        raise WorkbenchError(
            WorkbenchErrorCode.migration_invalid_source,
            "迁移源根节点必须是会话数组",
            details={"source": str(source)},
        )

    # future schema 检测发生在任何写入（含备份）之前。
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        version = entry.get("schema_version")
        if isinstance(version, int) and not isinstance(version, bool) and version > LEGACY_SCHEMA_VERSION:
            raise WorkbenchError(
                WorkbenchErrorCode.migration_future_source,
                "源含 schema_version {} 的会话（仅支持 <=2），整库拒绝导入".format(version),
                details={"source": str(source), "schema_version": version},
            )

    # 2) 备份：时间戳 + 内容 hash 可核验，失败即停止。
    backup_path = _write_verified_backup(source_bytes, source, source_hash)

    # 3) 纯内存转换。
    diagnostics: List[MigrationDiagnostic] = []
    counts: Dict[str, int] = {"conversations_total": len(parsed)}
    seen_ids: set = set()
    converted_conversations: List[_ConvertedConversation] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            diagnostics.append(
                MigrationDiagnostic(
                    code="conversation_invalid",
                    message="会话条目不是对象，整条跳过",
                )
            )
            counts["conversations_skipped_invalid"] = (
                counts.get("conversations_skipped_invalid", 0) + 1
            )
            continue
        converted = _convert_conversation(
            entry, seen_ids, diagnostics, counts, import_time_iso
        )
        if converted is not None:
            converted_conversations.append(converted)

    # 4) 单事务导入 + 提交前源 hash 复核。
    def _tx(connection: sqlite3.Connection) -> Tuple[Dict[str, int], List[MigrationDiagnostic], bool]:
        tx_diagnostics = list(diagnostics)
        tx_counts = dict(counts)
        raced = _import_record_exists(connection, source_hash)
        if raced is not None:
            return dict(json.loads(raced[2])), [
                MigrationDiagnostic(**item) for item in json.loads(raced[3])
            ], True
        imported = 0
        for converted in converted_conversations:
            exists = connection.execute(
                "SELECT 1 FROM conversations WHERE id = ?", (converted.conversation_id,)
            ).fetchone()
            if exists:
                tx_diagnostics.append(
                    MigrationDiagnostic(
                        code="conversation_exists_not_overwritten",
                        message="数据库已存在同 id 会话，未覆盖",
                        conversation_id=converted.conversation_id,
                    )
                )
                tx_counts["conversations_skipped_existing"] = (
                    tx_counts.get("conversations_skipped_existing", 0) + 1
                )
                continue
            connection.execute(
                "INSERT INTO conversations (id, title, created_at, updated_at,"
                " revision) VALUES (?, ?, ?, ?, 1)",
                (
                    converted.conversation_id,
                    converted.title,
                    converted.created_at,
                    converted.updated_at,
                ),
            )
            connection.execute(
                "INSERT INTO conversation_state (conversation_id, revision,"
                " draft_json, attachment_refs_json, vi_permission_mode,"
                " approved_vi_paths_json, approved_vi_folders_json,"
                " legacy_extras_json, agent_mode) VALUES (?, 1, ?, ?, ?, ?, ?, ?, 'auto')",
                (
                    converted.conversation_id,
                    _dump(
                        {
                            "text": converted.draft_text,
                            "notice": converted.draft_notice,
                            "vi_folders": converted.vi_folders,
                        }
                    ),
                    _dump(converted.attachments),
                    converted.vi_permission_mode,
                    _dump(converted.approved_vi_paths),
                    _dump(converted.approved_vi_folders),
                    _dump(converted.legacy_extras),
                ),
            )
            for ordinal, message in enumerate(converted.messages, start=1):
                connection.execute(
                    "INSERT INTO messages (id, conversation_id, request_id,"
                    " ordinal, role, kind, payload_version, payload_json)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        new_id(),
                        converted.conversation_id,
                        message.request_id or None,
                        ordinal,
                        message.role,
                        message.kind,
                        MESSAGE_PAYLOAD_VERSION,
                        _dump(message.payload),
                    ),
                )
            imported += 1
            tx_counts["approved_paths_imported"] = (
                tx_counts.get("approved_paths_imported", 0)
                + len(converted.approved_vi_paths)
            )
            tx_counts["approved_folders_imported"] = (
                tx_counts.get("approved_folders_imported", 0)
                + len(converted.approved_vi_folders)
            )
        tx_counts["conversations_imported"] = imported

        # 提交前复核：旧桌面仍在写档则全部回滚，不留下半套导入。
        try:
            current_bytes = source.read_bytes()
        except OSError as error:
            raise WorkbenchError(
                WorkbenchErrorCode.migration_source_changed,
                "导入期间源文件不可读，已回滚",
                details={"source": str(source), "error": str(error)},
            ) from error
        if _sha256(current_bytes) != source_hash:
            raise WorkbenchError(
                WorkbenchErrorCode.migration_source_changed,
                "导入期间源文件发生变化，已回滚",
                details={"source": str(source)},
            )
        connection.execute(
            "INSERT INTO import_records (source_sha256, source_schema_version,"
            " source_path, import_version, imported_at, backup_path,"
            " result_json, diagnostics_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source_hash,
                LEGACY_SCHEMA_VERSION,
                str(source),
                1,
                import_time_iso,
                str(backup_path),
                _dump(tx_counts),
                _dump(
                    [
                        {
                            "code": item.code,
                            "message": item.message,
                            "conversation_id": item.conversation_id,
                            "field_path": item.field_path,
                        }
                        for item in tx_diagnostics
                    ]
                ),
            ),
        )
        return tx_counts, tx_diagnostics, False

    tx_counts, tx_diagnostics, raced = store.transaction(_tx)
    return MigrationResult(
        source_path=str(source),
        source_sha256=source_hash,
        backup_path=str(backup_path),
        already_imported=raced,
        counts=tx_counts,
        diagnostics=tuple(tx_diagnostics),
    )
