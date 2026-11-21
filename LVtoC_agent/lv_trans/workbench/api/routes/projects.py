"""Native source selection, independent project records and explicit new chats."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from ..schemas import (
    ProjectConversationResponse, ProjectCreateRequest, ProjectFolderResponse,
    ProjectListResponse, ProjectResponse, ProjectDetailResponse, ProjectUpdateRequest,
)


def build(state: Any) -> APIRouter:
    router = APIRouter()
    service = state.service

    @router.get("/projects")
    def list_projects() -> ProjectListResponse:
        return ProjectListResponse(items=service.projects.list())

    @router.post("/projects/folders")
    def select_project_folder() -> ProjectFolderResponse:
        return ProjectFolderResponse(**service.projects.select_folder())

    @router.delete("/projects/folders/{selection_id}")
    def discard_project_folder(selection_id: str) -> dict:
        service.projects.discard_selection(selection_id)
        return {"discarded": True}

    @router.post("/projects", status_code=201)
    def create_project(payload: ProjectCreateRequest) -> ProjectResponse:
        return ProjectResponse(**service.projects.create(payload.name, payload.selection_id))

    @router.get("/projects/{project_id}")
    def project_detail(project_id: str) -> ProjectDetailResponse:
        return ProjectDetailResponse(**service.projects.detail(project_id))

    @router.patch("/projects/{project_id}")
    def edit_project(project_id: str, payload: ProjectUpdateRequest) -> ProjectDetailResponse:
        return ProjectDetailResponse(**service.projects.update(project_id, payload.name, payload.selection_id,
                                                              payload.expected_revision))

    @router.post("/projects/{project_id}/conversations", status_code=201)
    def create_project_conversation(project_id: str) -> ProjectConversationResponse:
        return ProjectConversationResponse(**service.projects.create_conversation(project_id))

    return router
