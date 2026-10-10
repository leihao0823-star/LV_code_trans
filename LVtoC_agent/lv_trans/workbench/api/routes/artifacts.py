"""artifacts 列表/元数据/preview/reveal（设计 §8、§7.2）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from ...errors import WorkbenchError, WorkbenchErrorCode
from ..schemas import ArtifactListResponse, ArtifactPreviewResponse, ArtifactResponse


def build(state: Any) -> APIRouter:
    router = APIRouter()
    service = state.service

    @router.get(
        "/conversations/{conversation_id}/runs/{request_id}/artifacts",
        response_model=ArtifactListResponse,
    )
    def list_artifacts(conversation_id: str, request_id: str) -> dict:
        records = service.list_run_artifacts(conversation_id, request_id)
        return {"items": [record.to_dto() for record in records]}

    @router.get("/artifacts/{artifact_id}", response_model=ArtifactResponse)
    def get_artifact(
        artifact_id: str,
        conversation_id: str = Query(...),
        request_id: str = Query(...),
    ) -> dict:
        record = service.get_artifact(conversation_id, request_id, artifact_id)
        return record.to_dto()

    @router.get("/artifacts/{artifact_id}/preview", response_model=ArtifactPreviewResponse)
    def preview_artifact(
        artifact_id: str,
        conversation_id: str = Query(...),
        request_id: str = Query(...),
    ) -> dict:
        preview = service.preview_artifact(
            conversation_id, request_id, artifact_id
        )
        return preview.to_dto()

    @router.post("/artifacts/{artifact_id}/reveal")
    def reveal_artifact(
        artifact_id: str,
        conversation_id: str = Query(...),
        request_id: str = Query(...),
    ) -> dict:
        adapter = state.reveal_adapter
        if adapter is None:
            raise WorkbenchError(
                WorkbenchErrorCode.forbidden,
                "未配置目录打开适配器（D5 launcher 接线）",
            )
        service.reveal_artifact(
            conversation_id,
            request_id,
            artifact_id,
            adapter=adapter,
        )
        return {"revealed": True, "artifact_id": artifact_id}

    return router
