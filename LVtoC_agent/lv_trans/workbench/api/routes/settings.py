"""settings 读写与 write-only secret（设计 §7.2 末段）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from ..schemas import SecretWriteRequest, SettingsUpdateRequest


def build(state: Any) -> APIRouter:
    router = APIRouter()
    service = state.service

    @router.get("/settings/{scope}")
    def get_settings(scope: str) -> dict:
        return service.get_settings(scope).to_dto()

    @router.patch("/settings/{scope}")
    def update_settings(scope: str, payload: SettingsUpdateRequest) -> dict:
        snapshot = service.update_settings(
            scope, payload.expected_revision, payload.fields
        )
        return snapshot.to_dto()

    # 204 无响应体：不写返回注解。`from __future__ import annotations` 下
    # `-> None` 会被解析为 NoneType 并被当作 response_model，触发 204 断言。
    @router.put("/settings/{scope}/secret", status_code=204)
    def set_secret(scope: str, payload: SecretWriteRequest):
        service.set_settings_secret(scope, payload.value)

    @router.delete("/settings/{scope}/secret", status_code=204)
    def clear_secret(scope: str):
        service.clear_settings_secret(scope)

    return router
