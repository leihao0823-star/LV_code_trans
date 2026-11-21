"""Run acceptance: explicit identity, frozen configuration, and one user fact.

Grant redemption remains a separate single-use input boundary. A failure after
redemption does not roll it back; the caller must select a fresh attachment.
"""
from __future__ import annotations

import hashlib
import json
import threading
from copy import deepcopy
from typing import Any, Dict, List, Optional, Sequence

from ..application.context import AdmissionRejected, ExecutionContext
from ..application.ports import ExecutionContextConsumer
from .conversations import MAX_LIST_LIMIT
from .errors import WorkbenchError, WorkbenchErrorCode
from .models import new_id
from .quotes import resolve_message_quote


def explicit_request_digest(text: str, config: Dict[str, Any],
                            skill_ids: Sequence[str], grants: Sequence[str], target: Optional[str],
                            quote_message_id: Optional[str] = None) -> str:
    identity = {"text": text, "config": config, "skill_ids": list(skill_ids),
                "attachment_grant_ids": list(grants), "target": target}
    if quote_message_id is not None:
        identity["quote_message_id"] = quote_message_id
    encoded = json.dumps(identity,
                         ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class _PagedHistoryInput(ExecutionContextConsumer):
    """Freeze the v2 prefix before acceptance; project in the accepted scope."""

    def __init__(self, repository: Any, conversation_id: str, text: str,
                 quoted_message: Optional[Dict[str, Any]]) -> None:
        self._repository = repository
        self._conversation_id = conversation_id
        self._text = text
        self._through = repository.capture_history_ordinal(conversation_id)
        self._quote = deepcopy(quoted_message)
        self._context: Optional[ExecutionContext] = None
        self._consumed = False

    def bind_execution_context(self, context: ExecutionContext) -> None:
        if not isinstance(context, ExecutionContext) or self._context is not None:
            raise ValueError("History input requires one request context")
        self._context = context

    def __iter__(self):
        from .service import _project_model_request_pages

        if self._context is None or self._consumed:
            raise ValueError("History input is unbound or already consumed")
        self._consumed = True
        scope = self._context.scope
        epoch = scope.epoch()

        def check() -> None:
            if not scope.accepts(epoch):
                raise AdmissionRejected("History projection scope ended")

        def history_pages():
            after = 0
            while True:
                check()
                page = self._repository.list_messages(
                    self._conversation_id, after_ordinal=after, through_ordinal=self._through)
                check()
                yield page
                if len(page) < MAX_LIST_LIMIT:
                    break
                after = page[-1].ordinal
                del page

        # The repository owns its existing executor/connection. This consumer
        # opens no physical reader and must not charge a fictitious RESOURCE.
        messages = _project_model_request_pages(history_pages(), self._text, self._quote)
        check()
        return iter(messages)


class RunApplicationService:
    def __init__(self, service: Any) -> None:
        self._service = service
        # Prevent two concurrent HTTP submissions redeeming the same grants
        # before their transaction's second idempotency check. No worker owns it.
        self._accept_lock = threading.RLock()

    def submit(self, conversation_id: str, text: str, *, idempotency_key: str = "",
               config_summary: Optional[Dict[str, Any]] = None,
               messages: Optional[List[Dict[str, Any]]] = None,
               skill_ids: Sequence[str] = (), attachment_grant_ids: Sequence[str] = (),
               target_grant_id: Optional[str] = None, quote_message_id: Optional[str] = None):
        if not isinstance(text, str):
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "消息正文必须是字符串")
        if not isinstance(skill_ids, (list, tuple)) or any(not isinstance(item, str) for item in skill_ids):
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "技能选择必须是字符串数组")
        if config_summary is not None and not isinstance(config_summary, dict):
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "显式配置必须是对象")
        if not isinstance(attachment_grant_ids, (list, tuple)) or any(not isinstance(item, str) for item in attachment_grant_ids):
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "附件选择必须是字符串数组")
        if target_grant_id is not None and not isinstance(target_grant_id, str):
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "目标选择必须是字符串")
        explicit = {field: config_summary[field] for field in ("action", "target")
                    if config_summary and field in config_summary}
        if any(value is not None and not isinstance(value, str) for value in explicit.values()):
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "显式操作与目标必须是字符串")
        # Legacy callers may include display-only global summary fields. They
        # are not per-request authority and never contribute to explicit identity.
        if quote_message_id is not None and (not isinstance(quote_message_id, str) or
                                              not quote_message_id or len(quote_message_id) > 128):
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "引用来源 ID 无效")
        digest = explicit_request_digest(text, explicit, skill_ids, attachment_grant_ids, target_grant_id,
                                         quote_message_id)
        key = idempotency_key or new_id()
        if not isinstance(key, str) or len(key) > 128:
            raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "幂等键无效")
        service = self._service
        with self._accept_lock:
            service._require_visible_conversation(conversation_id)
            existing = service.runs.get_run_by_idempotency_key(conversation_id, key)
            if existing is not None:
                if existing.request_digest != digest:
                    raise WorkbenchError(WorkbenchErrorCode.idempotency_conflict, "幂等键已用于不同请求内容")
                return existing
            quote = resolve_message_quote(service, conversation_id, quote_message_id)
            if quote is not None and messages is not None:
                messages = deepcopy(messages)
                current_user = next((item for item in reversed(messages) if item.get("role") == "user"), None)
                if current_user is None or current_user.get("content") != text:
                    raise WorkbenchError(WorkbenchErrorCode.invalid_argument, "引用必须绑定当前消息正文")
                current_user["quoted_message"] = deepcopy(quote)
            selected = []
            if attachment_grant_ids or target_grant_id:
                service.apply_grants_to_policy(conversation_id, attachment_grant_ids=attachment_grant_ids,
                                               target_grant_id=target_grant_id, selected_grants=selected)
            submitted_text = text
            if selected:
                attachment_lines = dict.fromkeys(
                    ("转换输出目录：" if grant.purpose == "conversion-target" else
                     "本地 VI 文件夹：" if grant.kind == "folder" else "本地文件：")
                    + json.dumps(grant.canonical_path.replace("\\", "/"), ensure_ascii=False)
                    for grant in selected
                )
                block = "\n\n本轮选择的附件（路径数据）：\n" + "\n".join(attachment_lines)
                if not submitted_text.endswith(block):
                    submitted_text += block
            configuration = service.settings.capture_run(conversation_id, list(skill_ids))
            summary = configuration.summary()
            for field in ("action", "target"):
                if field in explicit:
                    summary[field] = explicit[field]
            if messages is None:
                from .history_index_candidate import CandidateHistoryInput, CandidateHistoryStore
                if type(getattr(service, "_store", None)) is CandidateHistoryStore:
                    messages = CandidateHistoryInput(service._store, conversation_id, submitted_text, quote)
                else:
                    messages = _PagedHistoryInput(service.conversations, conversation_id, submitted_text, quote)
            elif quote is not None:
                current_user["content"] = submitted_text
            return service.engine.submit(
                conversation_id=conversation_id, idempotency_key=key, request_digest=digest,
                messages=messages, user_text=submitted_text, quoted_message=quote, config_summary=summary,
                run_configuration=configuration,
            )
