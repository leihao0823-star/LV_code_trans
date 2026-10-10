"""Resolve a quote's source in its conversation; clients supply only the ID."""
from __future__ import annotations

from typing import Any, Dict, Optional

from ..common.message_quotes import MAX_QUOTE_CHARS, bounded_message_quote
from .errors import WorkbenchError, WorkbenchErrorCode


def resolve_message_quote(repository: Any, conversation_id: str,
                          source_message_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if source_message_id is None:
        return None
    if not isinstance(source_message_id, str) or not source_message_id or len(source_message_id) > 128:
        raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "引用来源 ID 无效")
    record = repository.get_message(conversation_id, source_message_id)
    if record is None or record.kind != "message" or record.role not in ("user", "assistant"):
        raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "引用来源不存在或不属于当前会话的对话消息")
    content = record.payload.get("content", record.payload.get("text", ""))
    if not isinstance(content, str) or not content.strip():
        raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "不能引用空消息")
    return bounded_message_quote(record.id, record.role, content)
