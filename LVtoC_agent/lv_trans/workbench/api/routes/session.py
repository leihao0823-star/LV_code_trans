"""session/exchange、health、capabilities（设计 §6.2/§7.2）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from ...errors import WorkbenchError, WorkbenchErrorCode
from ..schemas import (
    CapabilitiesResponse,
    ExchangeRequest,
    ExchangeResponse,
)


def build(state: Any) -> APIRouter:
    router = APIRouter()

    @router.post("/session/exchange")
    def exchange(payload: ExchangeRequest) -> ExchangeResponse:
        # Host/Origin/peer 已由中间件校验（unsafe 方法必须同源 Origin）。
        token, launch_session = state.auth.exchange(payload.nonce)
        return ExchangeResponse(
            token=token,
            launch_session=launch_session,
        )

    @router.get("/health")
    def health() -> dict:
        # §6.3：health 无配置详情。
        return {"status": "ok"}

    @router.get("/capabilities")
    def capabilities() -> CapabilitiesResponse:
        service = state.service
        chat = service.get_settings("chat")
        conversion = service.get_settings("conversion")
        return CapabilitiesResponse(
            features={
                "pickers": True,
                "grants": True,
                "approvals": True,
                "artifacts_preview": True,
                "force_cancel": False,
                "chat_secret_write": bool(chat.capabilities.get("secret_write")),
                "conversion_secret_write": bool(
                    conversion.capabilities.get("secret_write")
                ),
            }
        )

    return router
