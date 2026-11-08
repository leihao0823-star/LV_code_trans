"""FastAPI 应用装配（设计 §6/§7；D3 首版，依赖安装前不可运行）。

create_app 接收**已构造**的 facade/service 与 BootstrapAuth；schema-only
工厂（export_schema）用拒绝一切的 fake facade，不初始化 COM/真实配置/
DB/picker。安全基线在中间件统一执行：exact Host、loopback peer、同源
Origin（unsafe 方法必须携带）、bearer、请求体上限、no-store 响应头。
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from ..errors import WorkbenchError, WorkbenchErrorCode
from .auth import BootstrapAuth, RequestGuard

MAX_REQUEST_BODY_BYTES = 1024 * 1024  # §6.3：初始命令体 1 MiB
MAX_CONCURRENT_STREAMS = 8  # §6.3：每 launch 最多 8 个 stream

#: §7.1 状态码表：稳定错误码 → HTTP 状态。
STATUS_BY_CODE: Dict[WorkbenchErrorCode, int] = {
    WorkbenchErrorCode.invalid_argument: 400,
    WorkbenchErrorCode.invalid_event: 400,
    WorkbenchErrorCode.event_payload_invalid: 400,
    WorkbenchErrorCode.event_too_large: 413,
    WorkbenchErrorCode.request_too_large: 413,
    WorkbenchErrorCode.path_invalid: 400,
    WorkbenchErrorCode.unauthorized: 401,
    WorkbenchErrorCode.bootstrap_invalid: 401,
    WorkbenchErrorCode.forbidden: 403,
    WorkbenchErrorCode.conversation_not_found: 404,
    WorkbenchErrorCode.run_not_found: 404,
    WorkbenchErrorCode.approval_not_found: 404,
    WorkbenchErrorCode.grant_not_found: 404,
    WorkbenchErrorCode.artifact_not_found: 404,
    WorkbenchErrorCode.stale_revision: 409,
    WorkbenchErrorCode.active_run_exists: 409,
    WorkbenchErrorCode.idempotency_conflict: 409,
    WorkbenchErrorCode.invalid_transition: 409,
    WorkbenchErrorCode.run_already_terminal: 409,
    WorkbenchErrorCode.event_after_terminal: 409,
    WorkbenchErrorCode.approval_conflict: 409,
    WorkbenchErrorCode.grant_already_consumed: 409,
    WorkbenchErrorCode.attachment_path_mismatch: 409,
    WorkbenchErrorCode.artifact_changed: 409,
    WorkbenchErrorCode.artifact_expired: 410,
    WorkbenchErrorCode.storage_quota: 413,
    WorkbenchErrorCode.picker_canceled: 409,
    WorkbenchErrorCode.force_challenge_invalid: 409,
    WorkbenchErrorCode.secret_write_unsupported: 409,
    WorkbenchErrorCode.approval_unavailable: 410,
    WorkbenchErrorCode.grant_expired: 410,
    WorkbenchErrorCode.grant_path_changed: 410,
    WorkbenchErrorCode.cursor_invalid: 410,
    WorkbenchErrorCode.rate_limited: 429,
    WorkbenchErrorCode.workbench_closing: 503,
    WorkbenchErrorCode.store_closed: 503,
    WorkbenchErrorCode.database_busy: 503,
    WorkbenchErrorCode.picker_failed: 503,
    WorkbenchErrorCode.picker_closed: 503,
    WorkbenchErrorCode.db_schema_future: 503,
    WorkbenchErrorCode.schema_checksum_mismatch: 503,
    WorkbenchErrorCode.migration_invalid_source: 503,
    WorkbenchErrorCode.migration_future_source: 503,
    WorkbenchErrorCode.migration_recovery_pending: 503,
    WorkbenchErrorCode.migration_backup_failed: 503,
    WorkbenchErrorCode.migration_source_changed: 503,
    WorkbenchErrorCode.migration_too_large: 503,
    WorkbenchErrorCode.instance_locked: 503,
    WorkbenchErrorCode.internal: 500,
}

RETRYABLE_CODES = frozenset(
    {
        WorkbenchErrorCode.database_busy,
        WorkbenchErrorCode.workbench_closing,
        WorkbenchErrorCode.rate_limited,
        WorkbenchErrorCode.picker_closed,
        WorkbenchErrorCode.store_closed,
    }
)

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def error_response(error: WorkbenchError) -> JSONResponse:
    status = STATUS_BY_CODE.get(error.code, 500)
    request_id = error.details.get("request_id")
    body = {
        "error": {
            "code": error.code.value,
            "message": error.message,
            "retryable": error.code in RETRYABLE_CODES,
            "request_id": request_id if isinstance(request_id, str) else None,
        }
    }
    return JSONResponse(status_code=status, content=body, headers=SECURITY_HEADERS)


class StreamLimiter:
    """每 launch 的有界订阅数（§6.3）；满则 429 语义（rate_limited）。"""

    def __init__(self, limit: int = MAX_CONCURRENT_STREAMS) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        self._active = 0

    def acquire(self) -> None:
        with self._lock:
            if self._active >= self._limit:
                raise WorkbenchError(
                    WorkbenchErrorCode.rate_limited,
                    "并发 stream 数已达上限，请关闭部分流后重试",
                    details={"limit": self._limit},
                )
            self._active += 1

    def release(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)


class AppState:
    """路由共享依赖（service 由装配方注入，可为 fake）。"""

    def __init__(
        self,
        *,
        service: Any,
        auth: BootstrapAuth,
        guard: RequestGuard,
        stream_limiter: Optional[StreamLimiter] = None,
        reveal_adapter: Any = None,
    ) -> None:
        self.service = service
        self.auth = auth
        self.guard = guard
        self.stream_limiter = stream_limiter or StreamLimiter()
        self.reveal_adapter = reveal_adapter


def _bearer_token(request: Request) -> Optional[str]:
    header = request.headers.get("authorization", "")
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value:
        return None
    return value.strip()


def create_app(
    *,
    service: Any,
    auth: BootstrapAuth,
    expected_host: str,
    service_origin: str,
    reveal_adapter: Any = None,
    assets_root: Any = None,
) -> FastAPI:
    """装配 /api/v1 全端点 + 安全中间件；静态资源见 static.register_static。"""

    from .routes import register_routes
    from .static import is_public_spa_get

    static_root = Path(assets_root).resolve() if assets_root is not None else None
    guard = RequestGuard(expected_host=expected_host, service_origin=service_origin)
    state = AppState(
        service=service,
        auth=auth,
        guard=guard,
        reveal_adapter=reveal_adapter,
    )
    app = FastAPI(
        title="LV Agent Workbench API",
        version="1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,  # OpenAPI 只经 export_schema 显式导出
    )
    app.state.workbench = state

    @app.middleware("http")
    async def workbench_guard(request: Request, call_next: Any) -> Any:
        path = request.url.path
        is_exchange = path == "/api/v1/session/exchange" and request.method == "POST"
        is_health = path == "/api/v1/health" and request.method == "GET"
        client = request.client
        peer = "{}:{}".format(client[0], client[1]) if client else ""
        try:
            length = request.headers.get("content-length")
            if length and int(length) > MAX_REQUEST_BODY_BYTES:
                raise WorkbenchError(
                    WorkbenchErrorCode.request_too_large,
                    "请求体超过 {} 字节上限".format(MAX_REQUEST_BODY_BYTES),
                )
            public_static = static_root is not None and is_public_spa_get(
                static_root, path, request.method
            )
            require_token = not (is_exchange or is_health or public_static)
            guard.check(
                method=request.method,
                host=request.headers.get("host", ""),
                origin=request.headers.get("origin", ""),
                peer=peer,
                token=_bearer_token(request),
                require_token=require_token,
            )
            if require_token:
                # 静态例外只免 bearer，其余 Host/peer/Origin/body 守卫不变。
                guard.check_token(auth, _bearer_token(request))
        except WorkbenchError as error:
            return error_response(error)
        response = await call_next(request)
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        return response

    @app.exception_handler(WorkbenchError)
    async def workbench_error_handler(request: Request, error: WorkbenchError) -> Any:
        return error_response(error)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, error: RequestValidationError) -> Any:
        # Pydantic errors may embed input/body, including write-only secrets.
        # Never serialize the exception, individual errors, or submitted values.
        response = error_response(WorkbenchError(
            WorkbenchErrorCode.invalid_argument, "请求参数不符合接口要求"
        ))
        response.status_code = 422
        return response

    register_routes(app)
    if static_root is not None:
        from .static import register_static

        register_static(app, state=state, root=static_root)
    return app
