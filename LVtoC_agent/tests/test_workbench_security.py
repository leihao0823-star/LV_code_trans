"""API 安全基线测试（设计 §6.1–§6.3、§12 auth 行）。

依赖可选的 fastapi/httpx，缺失时整文件跳过；完整发布验证须安装依赖，
不能将此跳过作为安全验证通过。in-process httpx ASGI，无真实网络/模型/COM。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="可选 API 测试依赖 fastapi 不可用")
pytest.importorskip("httpx", reason="可选 API 测试依赖 httpx 不可用")

from workbench_api_support import HOST, ORIGIN, ApiHarness  # noqa: E402

SECURITY_HEADERS = {
    "cache-control": "no-store",
    "referrer-policy": "no-referrer",
    "x-content-type-options": "nosniff",
}


@pytest.fixture
def cold_harness(tmp_path):
    root = tmp_path / "spa"
    files = {
        "index.html": '<script type="module" src="/assets/index-abc.js"></script>',
        "assets/index-abc.js": 'import("./nested/chunk.js");',
        "assets/main.css": "body { color: black; }",
        "assets/nested/chunk.js": "export const ready = true;",
        "favicon.svg": "<svg></svg>",
        "og.png": "fixture-png",
        "other.js": "not-public",
        "assets/.hidden.js": "not-public",
        "assets/file.exe": "not-public",
        "api/index.html": "not-an-api",
    }
    for name, content in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    harness = ApiHarness(
        tmp_path / "cold.db", assets_root=root, exchange_immediately=False
    )
    harness.assets_root = root
    try:
        yield harness
    finally:
        harness.close()


def _exchange(harness, nonce=None):
    return harness.client.post(
        "/api/v1/session/exchange",
        json={"nonce": harness.nonce if nonce is None else nonce},
        headers={"Origin": ORIGIN},
    )


def test_anonymous_spa_loads_before_single_use_exchange(cold_harness):
    harness = cold_harness
    urls = (
        "/", "/index.html", "/assets/index-abc.js", "/assets/main.css",
        "/assets/nested/chunk.js", "/favicon.svg", "/og.png",
    )
    for url in urls:
        response = harness.client.get(url)
        assert response.status_code == 200, (url, response.text)
        policy = {}
        for directive in response.headers["content-security-policy"].split(";"):
            parts = directive.split()
            if parts:
                assert parts[0] not in policy
                policy[parts[0]] = set(parts[1:])
        assert set(policy) == {
            "default-src", "script-src", "connect-src", "style-src",
            "style-src-attr", "object-src", "base-uri", "frame-ancestors",
        }
        assert policy["style-src"] == {"'self'"}
        assert policy["style-src-attr"] == {"'unsafe-inline'"}
        assert policy["default-src"] == {"'self'"}
        assert policy["script-src"] == {"'self'", "'wasm-unsafe-eval'"}
        assert policy["connect-src"] == {"'self'"}
        for directive in ("object-src", "base-uri", "frame-ancestors"):
            assert policy[directive] == {"'none'"}
        for key, value in SECURITY_HEADERS.items():
            assert response.headers[key] == value
        assert harness.nonce not in response.text + str(response.headers)
    assert _exchange(harness, "x" * 43).status_code == 401
    exchange = _exchange(harness)
    assert exchange.status_code == 200
    harness.token = exchange.json()["token"]
    for url in urls:
        response = harness.client.get(url)
        assert harness.token not in response.text + str(response.headers)
    assert _exchange(harness).status_code == 401
    assert harness.client.get(
        "/api/v1/conversations", headers=harness.headers()
    ).status_code == 200


@pytest.mark.parametrize("url", [
    "/api", "/api/unknown", "/api/v1/unknown", "/api/index.html",
    "/api/v1/conversations", "/api/v1/settings/chat",
])
def test_static_exception_never_exempts_api(cold_harness, url):
    harness = cold_harness
    assert harness.client.get(url).status_code == 401
    harness.token = _exchange(harness).json()["token"]
    expected = 200 if url in ("/api/v1/conversations", "/api/v1/settings/chat") else 404
    assert harness.client.get(url, headers=harness.headers()).status_code == expected


@pytest.mark.parametrize("headers", [
    {"Host": "evil.example:8312"},
    {"Origin": "http://evil.example"},
    {"Origin": "null"},
])
def test_static_exception_keeps_host_and_origin_guards(cold_harness, headers):
    response = cold_harness.client.get("/", headers=headers)
    assert response.status_code == 403
    for key, value in SECURITY_HEADERS.items():
        assert response.headers[key] == value


def test_static_exception_keeps_peer_and_body_cap(tmp_path, cold_harness):
    harness = ApiHarness(
        tmp_path / "peer.db", assets_root=cold_harness.assets_root,
        peer=("192.168.1.5", 51000), exchange_immediately=False,
    )
    try:
        assert harness.client.get("/").status_code == 403
    finally:
        harness.close()
    response = cold_harness.client.request(
        "GET", "/", content=b"x" * (1024 * 1024 + 1)
    )
    assert response.status_code == 413


@pytest.mark.parametrize("method", ["HEAD", "POST", "OPTIONS", "PUT", "DELETE"])
def test_non_get_static_requires_bearer(cold_harness, method):
    response = cold_harness.client.request(method, "/", headers={"Origin": ORIGIN})
    assert response.status_code == 401
    if method in ("POST", "PUT", "DELETE"):
        assert cold_harness.client.request(method, "/").status_code == 403


@pytest.mark.parametrize("url", [
    "/other.js", "/assets/", "/assets/missing.js", "/assets/file.exe",
    "/assets/.hidden.js", "/assets/%2ehidden.js", "/assets/%2e%2e/index.html",
    "/assets/..%5cindex.html", "/assets%5cindex-abc.js", "/assets/C:%5cindex.html",
    "/assets/index-abc.js:stream", "/assets/%2e/index-abc.js",
    "/assets//index-abc.js",
])
def test_unsafe_or_missing_static_is_not_public(cold_harness, url):
    assert cold_harness.client.get(url).status_code == 401


def test_symlink_escape_is_not_public(tmp_path, cold_harness):
    outside = tmp_path / "outside.js"
    outside.write_text("outside-private", encoding="utf-8")
    link = cold_harness.assets_root / "assets" / "escape.js"
    try:
        link.symlink_to(outside)
    except OSError as error:
        pytest.skip("symlink creation unavailable: {}".format(error))
    assert cold_harness.client.get("/assets/escape.js").status_code == 401
    cold_harness.token = _exchange(cold_harness).json()["token"]
    assert cold_harness.client.get(
        "/assets/escape.js", headers=cold_harness.headers()
    ).status_code == 404


def test_static_reads_do_not_extend_nonce_ttl(cold_harness, monkeypatch):
    assert cold_harness.client.get("/").status_code == 200
    monkeypatch.setattr(
        cold_harness.auth, "_clock", lambda: cold_harness.auth._deadline + 1
    )
    response = _exchange(cold_harness)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "bootstrap_invalid"


def test_safe_resolve_rejects_escape_even_without_symlink_privilege(
    cold_harness, tmp_path, monkeypatch
):
    from pathlib import Path
    from lv_trans.workbench.api.static import is_public_spa_get

    root = cold_harness.assets_root.resolve()
    real_resolve = Path.resolve

    def resolve(path, *args, **kwargs):
        if path == root / "assets" / "outside.js":
            return tmp_path / "outside.js"
        return real_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert not is_public_spa_get(root, "/assets/outside.js", "GET")


def test_no_assets_root_has_no_static_auth_exception(tmp_path):
    harness = ApiHarness(tmp_path / "no-static.db", exchange_immediately=False)
    try:
        assert harness.client.get("/").status_code == 401
    finally:
        harness.close()


def test_health_open_without_token_and_no_details(tmp_path):
    harness = ApiHarness(tmp_path / "sec.db")
    try:
        # 健康检查免 token（§6.1）；无配置细节（§6.3）。
        response = harness.client.get("/api/v1/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        for key, value in SECURITY_HEADERS.items():
            assert response.headers.get(key) == value
        assert "provider" not in response.text and "model" not in response.text
    finally:
        harness.close()


def test_wrong_host_and_cross_origin_forbidden(tmp_path):
    harness = ApiHarness(tmp_path / "sec.db")
    try:
        forged = harness.client.get(
            "/api/v1/conversations",
            headers=harness.headers(host="evil.example:8312"),
        )
        assert forged.status_code == 403
        assert forged.json()["error"]["code"] == "forbidden"

        cross_headers = harness.headers()
        cross_headers["Origin"] = "http://evil.example"
        cross = harness.client.get("/api/v1/conversations", headers=cross_headers)
        assert cross.status_code == 403

        null_headers = harness.headers()
        null_headers["Origin"] = "null"
        null_origin = harness.client.get(
            "/api/v1/conversations", headers=null_headers
        )
        assert null_origin.status_code == 403
    finally:
        harness.close()


def test_non_loopback_peer_forbidden(tmp_path):
    # ASGI scope 的 client 模拟为局域网地址：中间件必须拒绝。
    harness = ApiHarness(tmp_path / "sec.db", peer=("192.168.1.5", 51000))
    try:
        response = harness.client.get(
            "/api/v1/health"  # 免 token 端点，隔离 peer 因素
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "forbidden"
    finally:
        harness.close()


def test_missing_or_wrong_token_unauthorized(tmp_path):
    harness = ApiHarness(tmp_path / "sec.db")
    try:
        missing = harness.client.get("/api/v1/conversations")
        assert missing.status_code == 401
        assert missing.json()["error"]["code"] == "unauthorized"

        wrong = harness.client.get(
            "/api/v1/conversations",
            headers={"Authorization": "Bearer not-the-token"},
        )
        assert wrong.status_code == 401
    finally:
        harness.close()


def test_unsafe_method_without_origin_forbidden(tmp_path):
    harness = ApiHarness(tmp_path / "sec.db")
    try:
        response = harness.client.post(
            "/api/v1/conversations", json={"title": "t"}, headers={}
        )
        assert response.status_code == 403
        assert "Origin" in response.json()["error"]["message"]
    finally:
        harness.close()


def test_nonce_reuse_and_wrong_nonce(tmp_path):
    harness = ApiHarness(tmp_path / "sec.db")
    try:
        reused = harness.client.post(
            "/api/v1/session/exchange",
            json={"nonce": harness.nonce},
            headers={"Origin": ORIGIN},
        )
        assert reused.status_code == 401
        assert reused.json()["error"]["code"] == "bootstrap_invalid"

        wrong = harness.client.post(
            "/api/v1/session/exchange",
            json={"nonce": "x" * 43},
            headers={"Origin": ORIGIN},
        )
        assert wrong.status_code == 401
        assert wrong.json()["error"]["code"] == "bootstrap_invalid"
    finally:
        harness.close()


def test_bearer_and_nonce_never_leak_in_responses(tmp_path):
    harness = ApiHarness(tmp_path / "sec.db")
    try:
        token = harness.token
        nonce = harness.nonce
        urls = [
            ("/api/v1/health", "GET", None),
            ("/api/v1/conversations", "GET", None),
            ("/api/v1/conversations/不存在", "GET", None),
            ("/api/v1/settings/chat", "GET", None),
            ("/api/v1/settings/不存在", "GET", None),
        ]
        for url, method, body in urls:
            response = harness.client.request(
                method,
                url,
                json=body,
                headers=harness.headers(),
            )
            assert token not in response.text, url
            assert nonce not in response.text, url
    finally:
        harness.close()


def test_request_body_cap_413(tmp_path):
    harness = ApiHarness(tmp_path / "sec.db")
    try:
        response = harness.client.post(
            "/api/v1/conversations",
            content=b"x" * (1024 * 1024 + 1),
            headers=harness.headers(),
        )
        assert response.status_code == 413
        assert response.json()["error"]["code"] == "request_too_large"
        assert response.json()["error"]["retryable"] is False
    finally:
        harness.close()
