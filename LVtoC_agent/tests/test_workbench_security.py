"""API 安全基线测试（设计 §6.1–§6.3、§12 auth 行）。

依赖 fastapi/httpx——按“先写代码后安装”决策，依赖未装时整文件跳过，
安装后自动生效。in-process httpx ASGI，无真实网络/模型/COM。
"""

from __future__ import annotations

import pytest

pytest.importorskip(
    "fastapi", reason="D3 wire 层依赖未安装（用户决策：先写代码后安装）"
)
pytest.importorskip("httpx", reason="D3 HTTP 测试依赖未安装")

from workbench_api_support import HOST, ORIGIN, ApiHarness  # noqa: E402

SECURITY_HEADERS = {
    "cache-control": "no-store",
    "referrer-policy": "no-referrer",
    "x-content-type-options": "nosniff",
}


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
