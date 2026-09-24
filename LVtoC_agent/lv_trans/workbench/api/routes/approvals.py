"""approvals 列表与决策（设计 §7.2、§4.3）。"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter

from ...approvals import ApprovalDecision
from ...errors import WorkbenchError, WorkbenchErrorCode
from ..schemas import ApprovalDecisionRequest


def build(state: Any) -> APIRouter:
    router = APIRouter()
    service = state.service

    @router.get(
        "/conversations/{conversation_id}/runs/{request_id}/approvals"
    )
    def pending_approvals(conversation_id: str, request_id: str) -> dict:
        snapshots = service.pending_approvals(conversation_id, request_id)
        return {"items": [asdict(item) for item in snapshots]}

    @router.post("/approvals/{approval_id}/decision")
    def decide(approval_id: str, payload: ApprovalDecisionRequest) -> dict:
        try:
            decision = ApprovalDecision(payload.decision)
        except ValueError as error:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument,
                "决策必须是 approved/denied",
                details={"decision": payload.decision},
            ) from error
        snapshot = service.decide_approval(
            approval_id,
            decision,
            conversation_id=payload.conversation_id,
            request_id=payload.request_id,
        )
        return {"approval_id": approval_id, "state": snapshot.state}

    return router
