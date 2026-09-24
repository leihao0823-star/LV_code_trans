"""Loopback 认证域（设计 §6.1/§6.2），纯标准库。

请求的 Host/Origin/peer/bearer 由调用方（fastapi 中间件或测试）提取为
字符串后传入；本模块不 import starlette/fastapi，语义可离线验证：

- 预绑定 ``127.0.0.1:0``：``expected_host`` 是启动后实际绑定的
  ``host:port``，exact 比较，不信任 forwarded 头；
- peer 必须是 loopback 地址；
- 带 Origin 的请求必须与服务 origin 完全一致（``null``/跨源拒绝）；
  unsafe 方法（POST/PUT/PATCH/DELETE）必须携带同源 Origin；
- bootstrap nonce 一次性、短时（默认 60 秒）、常数时间比较；交换成功
  返回仅在进程内存中的 bearer；
- bearer 校验失败是 401 语义（unauthorized），Origin/Host/peer 失败是
  403 语义（forbidden），bootstrap 交换失败是 bootstrap_invalid。
"""

from __future__ import annotations

import hmac
import ipaddress
import secrets
import threading
import time
from typing import Callable, Optional, Tuple

from ..errors import WorkbenchError, WorkbenchErrorCode

BOOTSTRAP_TTL_SECONDS = 60.0
NONCE_BYTES = 32  # 256-bit
TOKEN_BYTES = 32
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def peer_is_loopback(peer: str) -> bool:
    """``ip:port`` / ``[ipv6]:port`` / unix 形式的对端是否 loopback。"""

    if not isinstance(peer, str) or not peer:
        return False
    host = peer
    if peer.startswith("["):  # [::1]:port
        end = peer.find("]")
        host = peer[1:end] if end > 0 else peer
    else:
        colon = peer.rfind(":")
        if colon > 0:
            candidate = peer[:colon]
            if candidate.count(":") <= 1:  # 单冒号是端口分隔
                host = candidate
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class BootstrapAuth:
    """每次启动一个实例：一个 bearer + 一个一次性 nonce，只留内存。"""

    def __init__(
        self,
        *,
        launch_session: str,
        ttl_seconds: float = BOOTSTRAP_TTL_SECONDS,
        token_bytes: int = TOKEN_BYTES,
        now: Optional[Callable[[], float]] = None,
    ) -> None:
        if not launch_session:
            raise WorkbenchError(
                WorkbenchErrorCode.invalid_argument, "必须提供 launch session"
            )
        self.launch_session = launch_session
        self._token = secrets.token_urlsafe(token_bytes)
        self._nonce = secrets.token_urlsafe(NONCE_BYTES)
        self._deadline = (now or time.monotonic)() + ttl_seconds
        self._clock = now or time.monotonic
        self._used = False
        self._lock = threading.Lock()

    @property
    def bearer_token(self) -> str:
        """仅供 launcher 注入中间件与交换返回，绝不写日志/URL。"""

        return self._token

    def bootstrap_url(self, port: int) -> str:
        """``/#bootstrap=<nonce>``；nonce 放 fragment，不放 query（§6.2）。"""

        return "http://127.0.0.1:{port}/#bootstrap={nonce}".format(
            port=int(port), nonce=self._nonce
        )

    def exchange(self, nonce: str) -> Tuple[str, str]:
        """一次性交换：成功返回 (bearer, launch_session)。"""

        with self._lock:
            if self._used or self._clock() >= self._deadline:
                raise WorkbenchError(
                    WorkbenchErrorCode.bootstrap_invalid,
                    "bootstrap 凭证已使用或过期，请通过 launcher 重新打开",
                )
            if not isinstance(nonce, str) or not hmac.compare_digest(
                nonce, self._nonce
            ):
                # 常数时间比较；失败同样不给存在性信息。
                raise WorkbenchError(
                    WorkbenchErrorCode.bootstrap_invalid,
                    "bootstrap 凭证无效",
                )
            self._used = True
            return self._token, self.launch_session

    def verify_bearer(self, token: str) -> bool:
        if not isinstance(token, str) or not token:
            return False
        return hmac.compare_digest(token, self._token)


class RequestGuard:
    """每请求的 Host/Origin/peer/bearer 校验（§6.1）。"""

    def __init__(self, *, expected_host: str, service_origin: str) -> None:
        self._expected_host = expected_host
        self._service_origin = service_origin.rstrip("/")

    @property
    def service_origin(self) -> str:
        return self._service_origin

    def check(
        self,
        *,
        method: str,
        host: str,
        origin: str,
        peer: str,
        token: Optional[str] = None,
        require_token: bool = True,
    ) -> None:
        """不通过时抛 forbidden/unauthorized；exchange/health 由调用方放宽 token。"""

        if host != self._expected_host:
            raise WorkbenchError(
                WorkbenchErrorCode.forbidden, "Host 校验失败"
            )
        if not peer_is_loopback(peer):
            raise WorkbenchError(
                WorkbenchErrorCode.forbidden, "对端不是 loopback 地址"
            )
        if origin:
            if origin.rstrip("/") != self._service_origin:
                raise WorkbenchError(
                    WorkbenchErrorCode.forbidden, "跨源请求被拒绝"
                )
        elif (method or "").upper() in UNSAFE_METHODS:
            raise WorkbenchError(
                WorkbenchErrorCode.forbidden,
                "写操作必须携带同源 Origin",
            )
        if require_token and not token:
            raise WorkbenchError(
                WorkbenchErrorCode.unauthorized, "缺少 bearer 凭证"
            )

    def check_token(self, auth: BootstrapAuth, token: Optional[str]) -> None:
        if token is None or not auth.verify_bearer(token):
            raise WorkbenchError(
                WorkbenchErrorCode.unauthorized, "bearer 凭证无效"
            )
