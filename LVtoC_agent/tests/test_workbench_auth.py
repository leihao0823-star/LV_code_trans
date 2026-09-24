"""Loopback 认证域离线测试（设计 §6.1/§6.2、§12 auth 行核心语义）。

auth.py 是纯标准库：未安装 fastapi 也能直接验证 Host/peer/Origin 校验、
unsafe 方法 Origin 必填、bearer 401 语义、bootstrap nonce 一次性/短时/
常数时间、bootstrap URL 只用 fragment 不用 query。HTTP 层的组合验证见
test_workbench_security.py（依赖安装后自动生效）。
"""

from __future__ import annotations

import pytest

from lv_trans.workbench.api.auth import (
    BOOTSTRAP_TTL_SECONDS,
    BootstrapAuth,
    RequestGuard,
    peer_is_loopback,
)
from lv_trans.workbench.errors import WorkbenchError

HOST = "127.0.0.1:8312"
ORIGIN = "http://127.0.0.1:8312"


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now


def _code(exc_info):
    return exc_info.value.code.value


def _guard():
    return RequestGuard(expected_host=HOST, service_origin=ORIGIN)


def _nonce_of(auth, port=8312):
    url = auth.bootstrap_url(port)
    assert url.startswith("http://127.0.0.1:{}/#bootstrap=".format(port))
    return url.split("#bootstrap=", 1)[1]


# -- peer --------------------------------------------------------------------------


def test_peer_is_loopback_forms():
    assert peer_is_loopback("127.0.0.1:8080")
    assert peer_is_loopback("[::1]:8080")
    assert peer_is_loopback("127.0.0.1")
    assert not peer_is_loopback("192.168.1.5:80")
    assert not peer_is_loopback("10.0.0.1:80")
    assert not peer_is_loopback("testclient:50000")  # 非 IP 字面量即拒绝
    assert not peer_is_loopback("")
    assert not peer_is_loopback("::1:8080")  # 裸 IPv6 不带方括号无法解析


# -- RequestGuard -------------------------------------------------------------------


def test_guard_rejects_wrong_host():
    with pytest.raises(WorkbenchError) as exc_info:
        _guard().check(
            method="GET",
            host="evil.example:8312",
            origin="",
            peer="127.0.0.1:9",
            token="t",
        )
    assert _code(exc_info) == "forbidden"


def test_guard_rejects_non_loopback_peer():
    with pytest.raises(WorkbenchError) as exc_info:
        _guard().check(
            method="GET",
            host=HOST,
            origin="",
            peer="192.168.0.4:1234",
            token="t",
        )
    assert _code(exc_info) == "forbidden"


def test_guard_rejects_cross_and_null_origin():
    guard = _guard()
    for origin in ("http://evil.example", "null", "https://127.0.0.1:8312"):
        with pytest.raises(WorkbenchError) as exc_info:
            guard.check(
                method="GET",
                host=HOST,
                origin=origin,
                peer="127.0.0.1:9",
                token="t",
            )
        assert _code(exc_info) == "forbidden"


def test_guard_unsafe_method_requires_same_origin():
    guard = _guard()
    with pytest.raises(WorkbenchError) as exc_info:
        guard.check(
            method="POST", host=HOST, origin="", peer="127.0.0.1:9", token="t"
        )
    assert _code(exc_info) == "forbidden"
    # 同源 Origin + 其余条件满足时通过。
    guard.check(
        method="POST",
        host=HOST,
        origin=ORIGIN,
        peer="127.0.0.1:9",
        token="t",
    )
    # 安全方法不带 Origin 也允许（普通 GET）。
    guard.check(method="GET", host=HOST, origin="", peer="127.0.0.1:9", token="t")


def test_guard_missing_token_is_unauthorized():
    with pytest.raises(WorkbenchError) as exc_info:
        _guard().check(
            method="GET", host=HOST, origin="", peer="127.0.0.1:9", token=None
        )
    assert _code(exc_info) == "unauthorized"
    # exchange/health 由调用方放宽 require_token。
    _guard().check(
        method="POST",
        host=HOST,
        origin=ORIGIN,
        peer="127.0.0.1:9",
        token=None,
        require_token=False,
    )


def test_check_token_rejects_wrong_bearer():
    auth = BootstrapAuth(launch_session="s")
    with pytest.raises(WorkbenchError) as exc_info:
        _guard().check_token(auth, "wrong-token")
    assert _code(exc_info) == "unauthorized"
    with pytest.raises(WorkbenchError):
        _guard().check_token(auth, None)
    _guard().check_token(auth, auth.bearer_token)


# -- BootstrapAuth --------------------------------------------------------------------


def test_bootstrap_exchange_one_time_and_wrong_nonce():
    auth = BootstrapAuth(launch_session="sess-1")
    nonce = _nonce_of(auth)
    token, launch_session = auth.exchange(nonce)
    assert launch_session == "sess-1"
    assert token == auth.bearer_token
    with pytest.raises(WorkbenchError) as exc_info:  # 一次性
        auth.exchange(nonce)
    assert _code(exc_info) == "bootstrap_invalid"
    with pytest.raises(WorkbenchError) as exc_info:  # 错误 nonce
        auth.exchange("x" * len(nonce))
    assert _code(exc_info) == "bootstrap_invalid"


def test_bootstrap_expiry_with_injected_clock():
    clock = FakeClock()
    auth = BootstrapAuth(
        launch_session="s", ttl_seconds=BOOTSTRAP_TTL_SECONDS, now=clock
    )
    nonce = _nonce_of(auth)
    clock.now += BOOTSTRAP_TTL_SECONDS + 0.001
    with pytest.raises(WorkbenchError) as exc_info:
        auth.exchange(nonce)
    assert _code(exc_info) == "bootstrap_invalid"


def test_bootstrap_url_fragment_not_query():
    auth = BootstrapAuth(launch_session="s")
    url = auth.bootstrap_url(8312)
    assert "?" not in url  # nonce 不进 query（§6.2）
    assert "#bootstrap=" in url
    assert url.startswith("http://127.0.0.1:8312/")


def test_verify_bearer():
    auth = BootstrapAuth(launch_session="s")
    assert auth.verify_bearer(auth.bearer_token)
    assert not auth.verify_bearer("nope")
    assert not auth.verify_bearer("")
    assert not auth.verify_bearer(None)  # type: ignore[arg-type]


def test_bootstrap_requires_launch_session():
    with pytest.raises(WorkbenchError) as exc_info:
        BootstrapAuth(launch_session="")
    assert _code(exc_info) == "invalid_argument"
