"""settings 读写与 write-only secret（设计 §7.2 末段）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from ..schemas import (SecretWriteRequest, SettingsUpdateRequest, SettingsSnapshotResponse,
                       ModelDiscoveryResponse, SkillCatalogResponse, AgentSettingsUpdateRequest)
from ...model_discovery import discover_models
from ...errors import WorkbenchError, WorkbenchErrorCode


def build(state: Any) -> APIRouter:
    router = APIRouter()
    service = state.service

    @router.get("/agent/skills", response_model=SkillCatalogResponse)
    def get_skills() -> dict:
        from ....agent.skills import SkillRegistry
        return {"skills": SkillRegistry().catalog()}

    @router.get("/settings/chat/models", response_model=ModelDiscoveryResponse)
    def get_models(expected_revision: int = Query(..., ge=0)) -> dict:
        snapshot, key = service.settings.runtime_chat()
        if snapshot.revision != expected_revision:
            raise WorkbenchError(WorkbenchErrorCode.stale_revision, "聊天配置已变更，请刷新后重试")
        return dict(discover_models(snapshot.fields, key), revision=snapshot.revision)

    @router.get("/settings/{scope}", response_model=SettingsSnapshotResponse, response_model_exclude_unset=True)
    def get_settings(scope: str) -> dict:
        return service.get_settings(scope).to_dto()

    @router.patch("/settings/agent", response_model=SettingsSnapshotResponse, response_model_exclude_unset=True)
    def update_agent_settings(payload: AgentSettingsUpdateRequest) -> dict:
        # v1/v2-compatible extraction preserves explicitly supplied nulls for
        # domain rejection, while omitted partial fields retain their defaults.
        dump = getattr(payload.fields, "model_dump", payload.fields.dict)
        fields = dump(exclude_unset=True)
        return service.update_settings("agent", payload.expected_revision, fields).to_dto()

    @router.patch("/settings/{scope}", response_model=SettingsSnapshotResponse, response_model_exclude_unset=True)
    def update_settings(scope: str, payload: SettingsUpdateRequest) -> dict:
        snapshot = service.update_settings(
            scope, payload.expected_revision, payload.fields
        )
        return snapshot.to_dto()

    # 204 无响应体：不写返回注解。`from __future__ import annotations` 下
    # `-> None` 会被解析为 NoneType 并被当作 response_model，触发 204 断言。
    @router.put("/settings/{scope}/secret", status_code=204)
    def set_secret(scope: str, payload: SecretWriteRequest):
        service.set_settings_secret(scope, payload.value, payload.expected_revision)

    @router.delete("/settings/{scope}/secret", status_code=204)
    def clear_secret(scope: str, expected_revision: int = Query(..., ge=0)):
        service.clear_settings_secret(scope, expected_revision)

    return router
