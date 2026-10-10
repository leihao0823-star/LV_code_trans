"""Bounded historical message material, kept separate from current intent."""
from __future__ import annotations

from typing import Any, Dict, Optional

MAX_QUOTE_CHARS = 6000


def bounded_message_quote(source_message_id: str, role: str, content: str) -> Dict[str, Any]:
    return {"source_message_id": source_message_id, "role": role,
            "content": content[:MAX_QUOTE_CHARS], "truncated": len(content) > MAX_QUOTE_CHARS}


def read_message_quote(value: Any) -> Optional[Dict[str, Any]]:
    """Normalize legacy JSON without carrying arbitrary fields into a request."""
    if not isinstance(value, dict):
        return None
    source_id, role, content = (value.get(key) for key in ("source_message_id", "role", "content"))
    if not isinstance(source_id, str) or not source_id or len(source_id) > 128:
        return None
    if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
        return None
    quote = bounded_message_quote(source_id, role, content)
    quote["truncated"] = quote["truncated"] or value.get("truncated") is True
    return quote
