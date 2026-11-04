"""§7.2 端点的路由装配；每个模块暴露 build(state) -> APIRouter。"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from .approvals import build as build_approvals
from .artifacts import build as build_artifacts
from .conversations import build as build_conversations
from .lifecycle import build as build_lifecycle
from .pickers import build as build_pickers
from .projects import build as build_projects
from .runs import build as build_runs
from .session import build as build_session
from .settings import build as build_settings
from .storage import build as build_storage

API_PREFIX = "/api/v1"


def register_routes(app: FastAPI) -> None:
    state = app.state.workbench
    for router in (
        build_session(state),
        build_conversations(state),
        build_runs(state),
        build_approvals(state),
        build_pickers(state),
        build_projects(state),
        build_artifacts(state),
        build_settings(state),
        build_storage(state),
        build_lifecycle(state),
    ):
        app.include_router(router, prefix=API_PREFIX)
