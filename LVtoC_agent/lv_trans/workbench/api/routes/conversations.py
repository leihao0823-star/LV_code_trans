"""conversations CRUD / messages / draft / policy（设计 §7.2）。"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, List, Optional

from fastapi import APIRouter, Query

from ...errors import WorkbenchError, WorkbenchErrorCode
from ...models import VI_PERMISSION_MODES, ConversationState
from ..schemas import (
    ConversationCreateRequest,
    ConversationListResponse,
    ConversationRenameRequest,
    DraftUpdateRequest,
    PolicyUpdateRequest,
)


def _state_or_404(service: Any, conversation_id: str) -> ConversationState:
    state = service.get_conversation_state(conversation_id)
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
        return ConversationListResponse(
            items=[asdict(item) for item in items], next_cursor=next_cursor
        )

    @router.post("/conversations", status_code=201)
    def create_conversation(payload: ConversationCreateRequest) -> dict:
        return asdict(service.create_conversation(payload.title))

    @router.get("/conversations/{conversation_id}")
    def get_conversation(conversation_id: str) -> dict:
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
        payload["vi_permission_mode"] = current.vi_permission_mode
        return payload

    @router.patch("/conversations/{conversation_id}")
    def rename_conversation(
        conversation_id: str, payload: ConversationRenameRequest
    ) -> dict:
        return asdict(
            service.rename_conversation(
                conversation_id, payload.title, payload.expected_revision
            )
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
        after_ordinal: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=200),
    ) -> dict:
        # 404 语义：必须真的校验返回值——丢弃返回值会让已删除会话仍 200。
        _state_or_404(service, conversation_id)
        records = service.list_messages(
            conversation_id, after_ordinal=after_ordinal, limit=limit
        )
        return {
            "items": [asdict(item) for item in records],
            "next_after_ordinal": (
                records[-1].ordinal if len(records) == limit else None
            ),
        }

    @router.patch("/conversations/{conversation_id}/draft")
    def update_draft(conversation_id: str, payload: DraftUpdateRequest) -> dict:
        current = _state_or_404(service, conversation_id)
        updated = ConversationState(
            **{
                **current.__dict__,
                "draft_text": payload.text,
            }
        )
        saved = service.save_conversation_state(
            conversation_id, payload.expected_revision, updated
        )
        return {"revision": saved.revision, "saved": True}

    @router.patch("/conversations/{conversation_id}/policy")
    def update_policy(conversation_id: str, payload: PolicyUpdateRequest) -> dict:
        current = _state_or_404(service, conversation_id)
        mode = current.vi_permission_mode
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
            **{**current.__dict__, "vi_permission_mode": mode}
        )
        saved = service.save_conversation_state(
            conversation_id, payload.expected_revision, updated
        )
        return {"revision": saved.revision, "vi_permission_mode": mode}

    return router
