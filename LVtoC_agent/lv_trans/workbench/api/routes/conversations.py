"""conversations CRUD / messages / draft / policy（设计 §7.2）。"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, List, Optional

from fastapi import APIRouter, Query

from ...errors import WorkbenchError, WorkbenchErrorCode
from ...models import VI_PERMISSION_MODES, ConversationState
from ...quotes import resolve_message_quote
from ..schemas import (
    ConversationCreateRequest,
    ConversationDetailResponse,
    ConversationListResponse,
    ConversationRenameRequest,
    ConversationSummaryResponse,
    DraftUpdateRequest,
    MessageListResponse,
    PolicyUpdateRequest,
)


def _state_or_404(service: Any, conversation_id: str) -> ConversationState:
    summary = service.get_conversation(conversation_id)
    state = service.get_conversation_state(conversation_id) if summary is not None else None
    if state is None:
        raise WorkbenchError(
            WorkbenchErrorCode.conversation_not_found,
            "会话不存在",
            details={"conversation_id": conversation_id},
        )
    return state


def build(state: Any) -> APIRouter:
    router = APIRouter()
    service = state.service

    @router.get("/conversations")
    def list_conversations(
        limit: int = Query(default=50, ge=1, le=200),
        cursor: Optional[str] = None,
    ) -> ConversationListResponse:
        items, next_cursor = service.list_conversations(
            limit=limit, cursor=cursor
        )
        activity = service.conversation_activity([item.id for item in items])
        return ConversationListResponse(
            items=[{**asdict(item), **activity[item.id]} for item in items],
            next_cursor=next_cursor,
        )

    @router.post("/conversations", status_code=201)
    def create_conversation(payload: ConversationCreateRequest) -> ConversationSummaryResponse:
        return ConversationSummaryResponse(**asdict(service.create_conversation(payload.title)))

    @router.get("/conversations/{conversation_id}")
    def get_conversation(conversation_id: str) -> ConversationDetailResponse:
        summary = service.get_conversation(conversation_id)
        if summary is None:
            raise WorkbenchError(
                WorkbenchErrorCode.conversation_not_found,
                "会话不存在",
                details={"conversation_id": conversation_id},
            )
        current = _state_or_404(service, conversation_id)
        payload = asdict(summary)
        payload["draft_text"] = current.draft_text
        payload["draft_quote"] = current.draft_quote
        payload["agent_mode"] = current.agent_mode
        payload["vi_permission_mode"] = current.vi_permission_mode
        payload["project_id"] = current.legacy_extras.get("workspace_project_id")
        payload.update(service.conversation_activity([conversation_id])[conversation_id])
        return ConversationDetailResponse(**payload)

    @router.patch("/conversations/{conversation_id}")
    def rename_conversation(
        conversation_id: str, payload: ConversationRenameRequest
    ) -> ConversationSummaryResponse:
        summary = service.rename_conversation(
            conversation_id, payload.title, payload.expected_revision
        )
        return ConversationSummaryResponse(
            **{**asdict(summary), **service.conversation_activity([conversation_id])[conversation_id]}
        )

    @router.delete("/conversations/{conversation_id}")
    def delete_conversation(
        conversation_id: str,
        expected_revision: int = Query(..., ge=0),
    ) -> dict:
        service.delete_conversation(conversation_id, expected_revision)
        return {"deleted": True}

    @router.get("/conversations/{conversation_id}/messages")
    def list_messages(
        conversation_id: str,
        after_ordinal: Optional[int] = Query(default=None, ge=0),
        before_ordinal: Optional[int] = Query(default=None, ge=1),
        latest: bool = False,
        limit: int = Query(default=200, ge=1, le=200),
    ) -> MessageListResponse:
        records, next_after, next_before = service.list_message_page(
            conversation_id, after_ordinal=after_ordinal,
            before_ordinal=before_ordinal, latest=latest, limit=limit,
        )
        return MessageListResponse(
            items=[asdict(item) for item in records],
            next_after_ordinal=next_after,
            next_before_ordinal=next_before,
        )

    @router.patch("/conversations/{conversation_id}/draft")
    def update_draft(conversation_id: str, payload: DraftUpdateRequest) -> dict:
        current = _state_or_404(service, conversation_id)
        fields_set = getattr(payload, "model_fields_set", None)
        if fields_set is None:  # Pydantic v1 compatibility.
            fields_set = payload.__fields_set__
        quote = (resolve_message_quote(service, conversation_id, payload.quote_message_id)
                 if "quote_message_id" in fields_set else current.draft_quote)
        updated = ConversationState(
            **{**current.__dict__, "draft_text": payload.text, "draft_quote": quote}
        )
        saved = service.save_conversation_state(
            conversation_id, payload.expected_revision, updated
        )
        return {"revision": saved.revision, "saved": True}

    @router.patch("/conversations/{conversation_id}/policy")
    def update_policy(conversation_id: str, payload: PolicyUpdateRequest) -> dict:
        current = _state_or_404(service, conversation_id)
        mode = current.vi_permission_mode
        if (current.legacy_extras.get("workspace_project_id")
                and payload.vi_permission_mode is not None and payload.vi_permission_mode != mode):
            raise WorkbenchError(WorkbenchErrorCode.forbidden, "项目对话继承项目 VI 权限，不能从单个对话覆盖")
        if payload.vi_permission_mode is not None:
            if payload.vi_permission_mode not in VI_PERMISSION_MODES:
                raise WorkbenchError(
                    WorkbenchErrorCode.invalid_argument,
                    "未知 VI 权限模式",
                    details={"value": payload.vi_permission_mode},
                )
            mode = payload.vi_permission_mode
        # 只改策略：approved 路径/文件夹只能经 grant/picker 增加，不接受
        # 本端点任意写入（§7.2 约束）。
        updated = ConversationState(
            **{**current.__dict__, "vi_permission_mode": mode,
               "agent_mode": payload.agent_mode if payload.agent_mode is not None else current.agent_mode}
        )
        saved = service.save_conversation_state(
            conversation_id, payload.expected_revision, updated
        )
        return {"revision": saved.revision, "vi_permission_mode": mode, "agent_mode": saved.agent_mode}

    return router
