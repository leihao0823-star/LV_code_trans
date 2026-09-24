"""pickers 与 grants redeem（设计 §7.2、§4.4）。

POST /pickers 是同步等待语义：请求挂起直到主线程 picker loop 完成一次
服务（用户选择/取消），端点运行在线程池里不阻塞事件循环。调用方只提交
kind/purpose/conversation，不传任意路径。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from ...errors import WorkbenchError, WorkbenchErrorCode
from ..schemas import GrantRedeemRequest, PickerRequestModel


def build(state: Any) -> APIRouter:
    router = APIRouter()
    service = state.service

    @router.post("/pickers")
    def request_picker(payload: PickerRequestModel) -> dict:
        if payload.kind not in ("file", "folder"):
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument,
                "picker kind 必须是 file/folder",
                details={"kind": payload.kind},
            )
        result = service.request_picker(
            kind=payload.kind,
            purpose=payload.purpose,
            conversation_id=payload.conversation_id,
            timeout_seconds=600.0,
        )
        return {
            "grant_id": result.grant_id,
            "kind": result.kind,
            "display_name": result.display_name,
        }

    @router.post("/grants/{grant_id}/redeem")
    def redeem_grant(grant_id: str, payload: GrantRedeemRequest) -> dict:
        record = service.redeem_grant(
            grant_id,
            conversation_id=payload.conversation_id,
            purpose=payload.purpose,
        )
        return {
            "grant_id": record.grant_id,
            "kind": record.kind,
            "display_name": record.display_name,
            # 授权给当前会话用途的 canonical 路径（用户自己选择的路径）。
            "canonical_path": record.canonical_path,
        }

    return router
