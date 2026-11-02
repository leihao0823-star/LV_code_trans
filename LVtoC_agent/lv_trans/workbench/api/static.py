"""最小静态资源服务（设计 §6.1/§6.3）：traversal/dotfile 拒绝 + CSP。

Host/Origin/peer 由 app 中间件统一校验；仅实际安全 SPA GET 可在 bearer
建立前加载。资源根固定为装配的发行目录，不暴露 file:// URL。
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

# 内置 Oniguruma 编译 WASM，Shiki 用样式属性着色；JS eval/inline 与内联样式块仍不允许。
STATIC_CSP = (
    "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; connect-src 'self';"
    " style-src 'self'; style-src-attr 'unsafe-inline';"
    " object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)


def _safe_resolve(root: Path, relative: str) -> Path:
    if (
        not relative
        or relative.startswith("/")
        or any(char in relative for char in ("\\", ":", "\x00"))
    ):
        raise HTTPException(status_code=404)
    # 在 Path 归一化前拒绝 dot 段；同时拒绝 Windows 分隔符、drive 与 ADS。
    parts = relative.split("/")
    candidate = Path(relative)
    if any(not part or part.startswith(".") for part in parts):
        # dotfile/相对段一律拒绝；防止 .git、隐藏配置与 traversal。
        raise HTTPException(status_code=404)
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError:
        raise HTTPException(status_code=404)
    return resolved


def is_public_spa_get(root: Path, path: str, method: str) -> bool:
    """仅固定 Vite 发行结构内实际存在的安全文件免 bearer；不作 history fallback。"""

    if method != "GET":
        return False
    if path in ("/", "/index.html"):
        relative = "index.html"
    elif path in ("/favicon.svg", "/og.png") or path.startswith("/assets/"):
        relative = path[1:]
    else:
        return False
    try:
        target = _safe_resolve(root, relative)
        return target.suffix.lower() in CONTENT_TYPES and target.is_file()
    except (HTTPException, OSError, ValueError, RuntimeError):
        # 损坏链接、越界、非法路径均不能获得认证例外。
        return False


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
        if path == "api" or path.startswith("api/"):
            raise HTTPException(status_code=404)
        return _serve(root_path, path)
