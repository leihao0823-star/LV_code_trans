"""Authenticated storage policy, bounded collection and explicit retention."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from ..schemas import (ArtifactResponse, StorageCleanupResponse,
                       StoragePolicyRequest, StorageSnapshotResponse)


def build(state: Any) -> APIRouter:
    router = APIRouter()
    service = state.service

    @router.get("/storage", response_model=StorageSnapshotResponse)
    def snapshot() -> dict:
        return service.storage_snapshot()

    @router.patch("/storage/policy", response_model=StorageSnapshotResponse)
    def policy(payload: StoragePolicyRequest) -> dict:
        dump = getattr(payload.policy, "model_dump", payload.policy.dict)
        return service.update_storage_policy(dump(), payload.expected_revision)

    @router.post("/storage/cleanup", response_model=StorageCleanupResponse)
    def cleanup() -> dict:
        return service.clean_storage()

    @router.post("/artifacts/{artifact_id}/retain", response_model=ArtifactResponse)
    def retain(artifact_id: str, conversation_id: str = Query(...), request_id: str = Query(...)) -> dict:
        return service.retain_artifact(conversation_id, request_id, artifact_id)

    @router.post("/artifacts/{artifact_id}/release", response_model=ArtifactResponse)
    def release(artifact_id: str, conversation_id: str = Query(...), request_id: str = Query(...)) -> dict:
        return service.retain_artifact(conversation_id, request_id, artifact_id, retained=False)

    return router
