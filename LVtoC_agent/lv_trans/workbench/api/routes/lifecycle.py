"""显式 shutdown（设计 §6.4、§7.2）：active run 时返回 conflict。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from ...errors import WorkbenchError, WorkbenchErrorCode
from ..schemas import ShutdownRequest


def build(state: Any) -> APIRouter:
    router = APIRouter()
    service = state.service

    @router.post("/lifecycle/shutdown")
    def shutdown(payload: ShutdownRequest) -> dict:
        active = service.engine.active_request_ids()
        if active:
            # §6.4：由用户选择等待或取消，不自动 force terminate。
            raise WorkbenchError(
                WorkbenchErrorCode.active_run_exists,
                "仍有运行中的请求，请先取消或等待完成",
                details={"request_ids": list(active)},
            )
        summary = service.shutdown(wait_timeout=payload.wait_timeout_seconds)
        return {
            "shutdown": True,
            "canceled": list(summary.canceled),
            "stuck": list(summary.stuck),
        }

    return router
