"""API 功能面测试（设计 §7.1–§7.4、§12 SSE/settings 行）。

依赖可选的 fastapi/httpx，缺失时整文件跳过；完整发布验证须安装依赖，
不能将此跳过作为 API 验证通过。in-process httpx ASGI + 真实 WorkbenchService（fake
scheduler/client），无真实网络/模型/COM。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="可选 API 测试依赖 fastapi 不可用")
pytest.importorskip("httpx", reason="可选 API 测试依赖 httpx 不可用")

from workbench_api_support import ApiHarness  # noqa: E402


def test_capabilities_and_exchange_payload(tmp_path):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        response = harness.client.get(
            "/api/v1/capabilities", headers=harness.headers()
        )
        assert response.status_code == 200
        body = response.json()
        assert body["api_schema_version"] == 1
        assert body["db_schema_version"] == 1
        features = body["features"]
        assert features["pickers"] is True
        # D3 未接 DPAPI secret_store：capability 如实为 false。
        assert features["chat_secret_write"] is False
        assert features["conversion_secret_write"] is False
    finally:
        harness.close()


def test_conversations_crud_draft_and_messages(tmp_path):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        created = harness.client.post(
            "/api/v1/conversations",
            json={"title": "demo"},
            headers=harness.headers(),
        )
        assert created.status_code == 201
        conversation = created.json()
        conversation_id = conversation["id"]

        listed = harness.client.get(
            "/api/v1/conversations", headers=harness.headers()
        )
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()["items"]] == [
            conversation_id
        ]

        fetched = harness.client.get(
            "/api/v1/conversations/{}".format(conversation_id),
            headers=harness.headers(),
        )
        assert fetched.json()["draft_text"] == ""

        revision = fetched.json()["revision"]
        drafted = harness.client.patch(
            "/api/v1/conversations/{}/draft".format(conversation_id),
            json={"text": "写了一半", "expected_revision": revision},
            headers=harness.headers(),
        )
        assert drafted.status_code == 200
        # 旧 revision 再写：409 stale_revision（前端保留本地草稿）。
        stale = harness.client.patch(
            "/api/v1/conversations/{}/draft".format(conversation_id),
            json={"text": "冲突写入", "expected_revision": revision},
            headers=harness.headers(),
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "stale_revision"
        # draft 与 rename 共享 conversations 表 revision（同事务镜像）。
        revision = drafted.json()["revision"]

        renamed = harness.client.patch(
            "/api/v1/conversations/{}".format(conversation_id),
            json={"title": "改名", "expected_revision": revision},
            headers=harness.headers(),
        )
        assert renamed.status_code == 200
        assert renamed.json()["title"] == "改名"

        messages = harness.client.get(
            "/api/v1/conversations/{}/messages".format(conversation_id),
            headers=harness.headers(),
        )
        assert messages.status_code == 200
        assert messages.json()["items"] == []

        deleted = harness.client.delete(
            "/api/v1/conversations/{}?expected_revision={}".format(
                conversation_id, renamed.json()["revision"]
            ),
            headers=harness.headers(),
        )
        assert deleted.status_code == 200
        assert deleted.json() == {"deleted": True}
        missing = harness.client.get(
            "/api/v1/conversations/{}".format(conversation_id),
            headers=harness.headers(),
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "conversation_not_found"
    finally:
        harness.close()


def test_settings_typed_contract_and_secret_revision(tmp_path):
    from lv_trans.workbench.settings import SettingsService
    class Secrets:
        def __init__(self):
            self.values = {}
        def load(self, identity):
            return self.values.get(identity)
        def save(self, identity, value):
            self.values[identity] = value
        def clear(self, identity):
            self.values.pop(identity, None)
    harness = ApiHarness(tmp_path / "app.db")
    harness.service.settings = SettingsService(harness.service._store, secret_store=Secrets())
    try:
        snapshot = harness.client.get("/api/v1/settings/chat", headers=harness.headers()).json()
        assert snapshot["revision"] == 0
        assert snapshot["fields"]["provider"] == "GLM"
        assert len(snapshot["fields"]) == 6
        assert {p["name"] for p in snapshot["catalog"]["providers"]} == {"GLM", "GPT", "DeepSeek"}
        schema = harness._raw_app.openapi()
        for method in ("get", "patch"):
            response = schema["paths"]["/api/v1/settings/{scope}"][method]["responses"]["200"]
            assert response["content"]["application/json"]["schema"]["$ref"].endswith("/SettingsSnapshotResponse")
        result = harness.client.put("/api/v1/settings/chat/secret", headers=harness.headers(),
                                    json={"value": "glm-private-key", "expected_revision": 0})
        assert result.status_code == 204
        result = harness.client.patch("/api/v1/settings/chat", headers=harness.headers(),
                                      json={"fields": {"provider": "GPT"}, "expected_revision": 0})
        assert result.status_code == 200
        assert not result.json()["has_secret"]
        # HTTP secret mutations fail closed without the saved configuration
        # revision, even for older clients; validation never echoes input/body.
        missing_put = harness.client.put(
            "/api/v1/settings/chat/secret", headers=harness.headers(),
            json={"value": "missing-revision-private-key"},
        )
        missing_delete = harness.client.delete(
            "/api/v1/settings/chat/secret", headers=harness.headers(),
        )
        for response in (missing_put, missing_delete):
            assert response.status_code == 422
            assert response.json() == {"error": {
                "code": "invalid_argument", "message": "请求参数不符合接口要求",
                "retryable": False, "request_id": None,
            }}
            assert "missing-revision-private-key" not in response.text
        assert harness.service.settings._secret_store.values == {
            "GLM|https://open.bigmodel.cn": "glm-private-key"
        }
        secret_schema = schema["components"]["schemas"]["SecretWriteRequest"]
        assert "expected_revision" in secret_schema["required"]
        delete_parameters = schema["paths"]["/api/v1/settings/{scope}/secret"]["delete"]["parameters"]
        assert next(item for item in delete_parameters if item["name"] == "expected_revision")["required"]
        stale = harness.client.put("/api/v1/settings/chat/secret", headers=harness.headers(),
                                   json={"value": "do-not-expose", "expected_revision": 0})
        assert stale.status_code == 409
        assert "do-not-expose" not in stale.text
        stale = harness.client.delete("/api/v1/settings/chat/secret?expected_revision=0", headers=harness.headers())
        assert stale.status_code == 409
        invalid = harness.client.patch("/api/v1/settings/chat", headers=harness.headers(),
                                       json={"fields": {"model": "glm-5.3"}, "expected_revision": 1})
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "invalid_argument"
        snapshot = harness.client.get("/api/v1/settings/chat", headers=harness.headers())
        assert "glm-private-key" not in snapshot.text
        assert snapshot.json()["revision"] == 1
    finally:
        harness.close()


def test_settings_roundtrip_and_secret_refused(tmp_path):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        updated = harness.client.patch(
            "/api/v1/settings/chat",
            json={
                "expected_revision": 0,
                "fields": {"provider": "glm", "model": "glm-5.3"},
            },
            headers=harness.headers(),
        )
        assert updated.status_code == 200
        body = updated.json()
        assert body["revision"] == 1
        assert body["fields"]["model"] == "glm-5.3"

        stale = harness.client.patch(
            "/api/v1/settings/chat",
            json={"expected_revision": 0, "fields": {"model": "x"}},
            headers=harness.headers(),
        )
        assert stale.status_code == 409

        secret = harness.client.put(
            "/api/v1/settings/chat/secret",
            json={"value": "sk-should-not-stick", "expected_revision": 1},
            headers=harness.headers(),
        )
        # 未接 DPAPI adapter：如实 409，不假成功（§7.2）。
        assert secret.status_code == 409
        assert secret.json()["error"]["code"] == "secret_write_unsupported"
        snapshot = harness.client.get(
            "/api/v1/settings/chat", headers=harness.headers()
        )
        assert "sk-should-not-stick" not in snapshot.text
        assert snapshot.json()["has_secret"] is False
    finally:
        harness.close()


def test_run_create_execute_and_sse_terminal(tmp_path):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.client.post(
            "/api/v1/conversations",
            json={"title": "run"},
            headers=harness.headers(),
        ).json()
        created = harness.client.post(
            "/api/v1/conversations/{}/runs".format(conversation["id"]),
            json={"message": "跑一下", "idempotency_key": "k-1"},
            headers=harness.headers(),
        )
        assert created.status_code == 201
        run = created.json()
        request_id = run["request_id"]

        assert harness.scheduler.run_next() is True  # 同步执行到 terminal

        fetched = harness.client.get(
            "/api/v1/conversations/{}/runs/{}".format(
                conversation["id"], request_id
            ),
            headers=harness.headers(),
        )
        assert fetched.status_code == 200
        assert fetched.json()["status"] == "completed"
        assert fetched.json()["high_water"] >= 1

        # SSE：terminal run 重连 → ready + complete，CRLF，id <rid>:<seq>。
        with harness.client.stream(
            "GET",
            "/api/v1/conversations/{}/runs/{}/events".format(
                conversation["id"], request_id
            ),
            headers=harness.headers(origin=False),
        ) as stream:
            assert stream.status_code == 200
            assert stream.headers["content-type"].startswith(
                "text/event-stream"
            )
            blob = b""
            for chunk in stream.iter_bytes():
                blob += chunk
        text = blob.decode("utf-8")
        assert text.startswith("event: run.ready\r\n")
        assert "event: run.complete\r\n" in text
        assert "id: {}:".format(request_id) in text
        assert "\r\n\r\n" in text
        assert harness.token not in text  # bearer 不出现在流里
    finally:
        harness.close()


def test_error_dto_shape_and_404(tmp_path):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        response = harness.client.get(
            "/api/v1/conversations/不存在/runs/也不存在",
            headers=harness.headers(),
        )
        assert response.status_code == 404
        error = response.json()["error"]
        assert set(error) == {"code", "message", "retryable", "request_id"}
        assert error["code"] == "conversation_not_found"
        assert error["retryable"] is False
    finally:
        harness.close()
