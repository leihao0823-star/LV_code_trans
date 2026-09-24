"""最小静态资源服务（设计 §6.1/§6.3）：traversal/dotfile 拒绝 + CSP。

Host/Origin/peer/bearer 由 app 中间件统一校验（静态同属服务边界）。资源
根固定为发行包内目录；不提供任意文件根，不暴露 file:// URL。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}

STATIC_CSP = (
    "default-src 'self'; script-src 'self'; connect-src 'self';"
    " object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)


def _safe_resolve(root: Path, relative: str) -> Path:
    if not relative or relative.startswith(("/", "\\")):
        raise HTTPException(status_code=404)
    candidate = Path(relative)
    parts = candidate.parts
    if any(part in ("..", ".") or part.startswith(".") for part in parts):
        # dotfile/相对段一律拒绝；防止 .git、隐藏配置与 traversal。
        raise HTTPException(status_code=404)
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError:
        raise HTTPException(status_code=404)
    return resolved


def _serve(root: Path, relative: str) -> FileResponse:
    target = _safe_resolve(root, relative)
    if not target.is_file():
        raise HTTPException(status_code=404)
    suffix = target.suffix.lower()
    if suffix not in CONTENT_TYPES:
        raise HTTPException(status_code=404)
    return FileResponse(
        target,
        media_type=CONTENT_TYPES[suffix],
        headers={"Content-Security-Policy": STATIC_CSP},
    )


def register_static(app: FastAPI, *, state: Any, root: Any) -> None:
    root_path = Path(root)

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return _serve(root_path, "index.html")

    @app.get("/{path:path}", include_in_schema=False)
    def static_files(path: str) -> FileResponse:
        return _serve(root_path, path)
