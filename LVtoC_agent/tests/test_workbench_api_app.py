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


@pytest.mark.parametrize("outcome", ["queued_cancel", "initialization_failure", "enqueue_failure"])
def test_storage_idle_guard_is_released_on_early_run_exit(tmp_path, monkeypatch, outcome):
    from lv_trans.workbench.errors import WorkbenchError
    from lv_trans.workbench.storage import ManagedStorage
    storage = ManagedStorage(tmp_path / "runtime", maintenance_seconds=0)
    harness = ApiHarness(tmp_path / "storage.db", storage=storage)
    try:
        unit = storage.begin("old-request")
        unit.write_text(unit.path / "report.json", "{}")
        storage.finish(unit.unit_id)
        conversation = harness.service.create_conversation()
        def fail(*args, **kwargs):
            raise RuntimeError("synthetic setup failure")
        if outcome == "initialization_failure":
            monkeypatch.setattr(harness.service.engine, "_client_factory", fail)
        elif outcome == "enqueue_failure":
            monkeypatch.setattr(harness.scheduler, "submit", fail)
        if outcome == "queued_cancel":
            run = harness.service.send_message(conversation.id, "queued", idempotency_key="once")
            response = harness.client.post("/api/v1/storage/cleanup", headers=harness.headers())
            assert response.status_code == 200
            assert response.json()["pending"] and response.json()["freed_files"] == 0
            assert (unit.path / "report.json").exists()
            harness.service.cancel_run(conversation.id, run.request_id)
        else:
            with pytest.raises(WorkbenchError):
                harness.service.send_message(conversation.id, "failure", idempotency_key="once")
        response = harness.client.post("/api/v1/storage/cleanup", headers=harness.headers())
        assert response.status_code == 200 and response.json()["freed_files"] == 2
        assert not response.json()["pending"] and not unit.path.exists()
    finally:
        harness.close(); storage.close()


def test_run_admission_reports_actual_storage_quota(tmp_path, monkeypatch):
    from lv_trans.workbench.storage import ManagedStorage, StoragePolicy
    storage = ManagedStorage(tmp_path / "runtime", policy=StoragePolicy(active_max_units=1),
                             maintenance_seconds=0)
    harness = ApiHarness(tmp_path / "storage.db", storage=storage)
    try:
        blocker = storage.begin("existing-owner")
        monkeypatch.setattr(harness.service.engine, "_client_factory",
                            lambda: storage.begin("new-owner"))
        conversation = harness.service.create_conversation()
        base = "/api/v1/conversations/{}/runs".format(conversation.id)
        headers = harness.headers()
        response = harness.client.post(base, headers=headers,
                                       json={"message": "convert", "idempotency_key": "quota"})
        assert response.status_code == 413, response.text
        assert response.json()["error"]["code"] == "storage_quota"
        accepted = harness.client.get(base + "/by-idempotency-key", headers=headers,
                                      params={"idempotency_key": "quota"})
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["status"] == "failed"
        assert len(harness.service.list_messages(conversation.id)) == 1
        storage.finish(blocker.unit_id, discard=True)
        assert not blocker.path.exists()
    finally:
        harness.close()
        storage.close()


def test_storage_policy_cleanup_and_http_authority(tmp_path):
    from lv_trans.workbench.storage import ManagedStorage
    storage = ManagedStorage(tmp_path / "runtime", maintenance_seconds=0)
    harness = ApiHarness(tmp_path / "storage.db", storage=storage)
    try:
        headers = harness.headers()
        current = harness.client.get("/api/v1/storage", headers=headers)
        assert current.status_code == 200
        body = current.json()
        unit = storage.begin("synthetic")
        unit.write_text(unit.path / "sample.txt", "cache")
        storage.finish(unit.unit_id)
        assert harness.client.post("/api/v1/storage/cleanup", headers=harness.headers(token=False)).status_code == 401
        assert (unit.path / "sample.txt").exists()
        changed = {"expected_revision": body["revision"], "policy": dict(body["policy"], cache_max_files=100)}
        update = harness.client.patch("/api/v1/storage/policy", headers=headers, json=changed)
        assert update.status_code == 200 and update.json()["policy"]["cache_max_files"] == 100
        assert harness.client.patch("/api/v1/storage/policy", headers=headers, json=changed).status_code == 409
        bad = {"expected_revision": update.json()["revision"], "policy": dict(body["policy"], cache_max_files=True)}
        assert harness.client.patch("/api/v1/storage/policy", headers=headers, json=bad).status_code == 422
        result = harness.client.post("/api/v1/storage/cleanup", headers=headers)
        assert result.status_code == 200 and result.json()["freed_files"] == 2
        assert not unit.path.exists()
    finally:
        harness.close()
        storage.close()


def test_artifact_retention_is_context_bound_and_expiration_is_explicit(tmp_path):
    from lv_trans.workbench.storage import ManagedStorage
    storage = ManagedStorage(tmp_path / "runtime", maintenance_seconds=0)
    harness = ApiHarness(tmp_path / "storage.db", storage=storage)
    try:
        conversation = harness.service.create_conversation()
        other = harness.service.create_conversation()
        run = harness.service.send_message(conversation.id, "storage", idempotency_key="retention")
        unit = storage.begin(run.request_id)
        path = unit.path / "report.json"
        unit.write_text(path, "{}")
        artifact = harness.service.artifacts.register(run.request_id, output_root=str(unit.path),
            backend_path=str(path), target="", kind="report")
        storage.finish(unit.unit_id)
        base = "/api/v1/artifacts/" + artifact.artifact_id
        scope = dict(conversation_id=conversation.id, request_id=run.request_id)
        headers = harness.headers()
        assert harness.client.post(base + "/retain", params=dict(scope, conversation_id=other.id), headers=headers).status_code == 404
        response = harness.client.post(base + "/retain", params=scope, headers=headers)
        assert response.status_code == 200 and response.json()["storage_state"] == "retained"
        storage.collect(clear=True)
        assert path.exists()
        assert harness.client.post(base + "/release", params=scope, headers=headers).json()["storage_state"] == "cache"
        storage.collect(clear=True)
        assert harness.client.get(base + "/preview", params=scope, headers=headers).status_code == 410
        assert harness.client.post(base + "/retain", params=scope, headers=headers).status_code == 410
    finally:
        harness.close(); storage.close()


def test_first_accepted_message_renames_new_chat_without_model_call(tmp_path):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.service.create_conversation()
        response = harness.client.post("/api/v1/conversations/{}/runs".format(conversation.id),
            headers=harness.headers(), json={"message": "分析温度采集 VI", "idempotency_key": "first-title"})
        assert response.status_code == 201, response.text
        listed = harness.client.get("/api/v1/conversations", headers=harness.headers()).json()["items"]
        assert listed[0]["title"] == "分析温度采集 VI"
        assert harness.service.get_conversation(conversation.id).revision == conversation.revision
        assert len(harness.scheduler._entries) == 1
        # The scheduler has not executed a provider call to generate this title.
        assert not harness.scheduler._entries[0]["future"].done()
    finally:
        harness.close()


def test_capabilities_and_exchange_payload(tmp_path):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        response = harness.client.get(
            "/api/v1/capabilities", headers=harness.headers()
        )
        assert response.status_code == 200
        body = response.json()
        assert body["api_schema_version"] == 1
        assert body["db_schema_version"] == 2
        features = body["features"]
        assert features["pickers"] is True
        assert features["force_cancel"] is False
        # D3 未接 DPAPI secret_store：capability 如实为 false。
        assert features["chat_secret_write"] is False
        assert features["conversion_secret_write"] is False
    finally:
        harness.close()


@pytest.mark.parametrize("mode", ["auto", "plan", "edit", "manual"])
def test_policy_agent_mode_roundtrip_and_strict_authority_boundary(tmp_path, mode):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.service.create_conversation()
        base = "/api/v1/conversations/{}".format(conversation.id)
        response = harness.client.patch(base + "/policy", json={"expected_revision": 1, "agent_mode": mode}, headers=harness.headers())
        assert response.status_code == 200, response.text
        assert response.json()["agent_mode"] == mode
        assert harness.client.get(base, headers=harness.headers()).json()["agent_mode"] == mode
        for patch in ({"agent_mode": "unknown"}, {"conversion_target": "python"},
                      {"approved_vi_paths": ["D:/unapproved.vi"]}, {"vi_permission_mode": "unknown"}):
            result = harness.client.patch(base + "/policy", json=dict(patch, expected_revision=2), headers=harness.headers())
            assert result.status_code == 422
        assert harness.service.get_conversation_state(conversation.id).approved_vi_paths == ()
    finally:
        harness.close()


def test_agent_settings_and_metadata_only_skills_http(tmp_path):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        response = harness.client.get("/api/v1/agent/skills", headers=harness.headers())
        assert response.status_code == 200, response.text
        catalog = response.json()["skills"]
        assert len(catalog) == 5
        assert all(set(item) == {"id", "title", "description", "version", "digest", "allowed_tools", "phases", "fragment_budget"} for item in catalog)
        response = harness.client.patch("/api/v1/settings/agent", json={"expected_revision": 0,
            "fields": {"enabled_skill_ids": ["vi-inspection"], "max_tool_calls": 1}}, headers=harness.headers())
        assert response.status_code == 200, response.text
        assert response.json()["fields"]["enabled_skill_ids"] == ["vi-inspection"]
        assert response.json()["scope"] == "agent"
        for invalid in ({"max_tool_calls": "1"}, {"max_tool_calls": True}, {"max_agent_rounds": 25},
                        {"enabled_skill_ids": "vi-inspection"}, {"enabled_skill_ids": [3]}, {"unknown": 1}):
            rejected = harness.client.patch("/api/v1/settings/agent", json={"expected_revision": 1, "fields": invalid}, headers=harness.headers())
            assert rejected.status_code == 422, rejected.text
        assert harness.service.settings.get("agent").revision == 1
        # Validate the route contract without exposing OpenAPI over HTTP.
        definition = harness._raw_app.openapi()["paths"]["/api/v1/settings/agent"]["patch"]["requestBody"]["content"]["application/json"]["schema"]
        assert definition["$ref"].endswith("/AgentSettingsUpdateRequest")
        conversation = harness.service.create_conversation()
        url = "/api/v1/conversations/{}/runs".format(conversation.id)
        for ids in (["unknown"], ["analysis-plan"], ["vi-inspection", "vi-inspection"], ["vi-inspection"] * 6):
            result = harness.client.post(url, json={"message": "go", "skill_ids": ids}, headers=harness.headers())
            assert result.status_code == 400, result.text
        assert harness.service.list_messages(conversation.id) == []
        accepted = harness.client.post(url, json={"message": "go", "skill_ids": ["vi-inspection"]}, headers=harness.headers())
        assert accepted.status_code == 201, accepted.text
        assert accepted.json()["config_summary"]["skill_count"] == 1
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


def test_model_picker_accepts_parameters_with_double_revision_and_strict_boolean(tmp_path):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        snapshot = harness.service.settings.connections.snapshot()
        body = dict(id=snapshot["active_connection_id"], model=snapshot["active_model"],
            reasoning_effort="low", thinking_enabled=True,
            expected_revision=snapshot["revision"], expected_chat_revision=snapshot["chat_revision"])
        endpoint = "/api/v1/settings/chat/connections/select"
        response = harness.client.post(endpoint, headers=harness.headers(), json=body)
        assert response.status_code == 200, response.text
        assert harness.service.settings.get("chat").fields["reasoning_effort"] == "low"
        assert harness.service.settings.get("chat").fields["thinking_enabled"] is True
        assert harness.client.post(endpoint, headers=harness.headers(), json=body).status_code == 409
        current = response.json()
        invalid = dict(body, thinking_enabled="true", expected_revision=current["revision"],
                       expected_chat_revision=current["chat_revision"])
        assert harness.client.post(endpoint, headers=harness.headers(), json=invalid).status_code == 422
        assert harness.service.settings.connections.snapshot() == current
    finally:
        harness.close()


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_unapproved_explicit_target_is_accepted_for_runtime_permission_request(tmp_path, kind):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        selected = tmp_path / "desktop-copy"
        selected.mkdir()
        copy = selected / "same-name.vi"
        copy.write_text("selected copy", encoding="utf-8")
        target = tmp_path / "source-copy" / "same-name.vi"
        target.parent.mkdir()
        target.write_text("explicit target", encoding="utf-8")
        conversation = harness.service.create_conversation()
        grant = harness.service.grants.issue(conversation_id=conversation.id, purpose="composer-attachment",
            kind=kind, path=str(copy if kind == "file" else selected))
        body = dict(message=str(target) + "，解析这个VI", attachment_grant_ids=[grant.grant_id], idempotency_key="mismatch")
        endpoint = "/api/v1/conversations/{}/runs".format(conversation.id)
        response = harness.client.post(endpoint, headers=harness.headers(), json=body)
        assert response.status_code == 201, response.text
        execution = harness.service.get_execution(response.json()["request_id"])
        assert execution.run_configuration.vi_permission_mode == "ask"
        assert str(target.resolve()) not in execution.run_configuration.approved_paths
        assert str(target.parent.resolve()) not in execution.run_configuration.approved_folders
        assert str(target) in harness.service.list_messages(conversation.id)[0].payload["content"]
        assert harness.service.grants.get(grant.grant_id).consumed_at is not None
        replay = harness.client.post(endpoint, headers=harness.headers(), json=body)
        assert replay.status_code == 201 and replay.json()["request_id"] == response.json()["request_id"]
        assert len(harness.scheduler._entries) == 1
    finally:
        harness.close()


@pytest.mark.parametrize("mode", ["auto", "full"])
def test_attachment_preflight_preserves_explicit_elevated_permission_modes(tmp_path, mode):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        selected = tmp_path / "selected"
        selected.mkdir()
        target = tmp_path / "outside.vi"
        target.write_text("vi", encoding="utf-8")
        conversation = harness.service.create_conversation()
        response = harness.client.patch("/api/v1/conversations/{}/policy".format(conversation.id),
            headers=harness.headers(), json=dict(vi_permission_mode=mode, expected_revision=conversation.revision))
        assert response.status_code == 200
        grant = harness.service.grants.issue(conversation_id=conversation.id, purpose="composer-attachment",
            kind="folder", path=str(selected))
        response = harness.client.post("/api/v1/conversations/{}/runs".format(conversation.id), headers=harness.headers(),
            json=dict(message=str(target) + "，解析这个VI", attachment_grant_ids=[grant.grant_id], idempotency_key="elevated"))
        assert response.status_code == 201, response.text
        assert harness.service.grants.get(grant.grant_id).consumed_at is not None
    finally:
        harness.close()


def test_attachment_scope_error_remains_not_found_for_another_conversation(tmp_path):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.service.create_conversation()
        other = harness.service.create_conversation()
        target = tmp_path / "demo.vi"
        target.write_text("vi", encoding="utf-8")
        grant = harness.service.grants.issue(conversation_id=other.id, purpose="composer-attachment", kind="folder", path=str(tmp_path))
        response = harness.client.post("/api/v1/conversations/{}/runs".format(conversation.id), headers=harness.headers(),
            json=dict(message=str(target), attachment_grant_ids=[grant.grant_id], idempotency_key="foreign"))
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "grant_not_found"
        assert harness.service.grants.get(grant.grant_id).consumed_at is None
    finally:
        harness.close()


def test_submission_echo_idempotency_read_and_visibility(tmp_path):
    from lv_trans.workbench.models import CreateRunInput

    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.service.create_conversation()
        other = harness.service.create_conversation()
        base = "/api/v1/conversations/{}".format(conversation.id)
        payload = {"message": "echo", "idempotency_key": "stable-key"}
        created = harness.client.post(base + "/runs", json=payload, headers=harness.headers())
        assert created.status_code == 201
        user = created.json()["user_message"]
        assert user["payload"] == {"content": "echo", "role": "user"}
        assert user["request_id"] == created.json()["request_id"]
        repeated = harness.client.post(base + "/runs", json=payload, headers=harness.headers())
        assert repeated.status_code == 201
        assert repeated.json()["user_message"] == user
        assert repeated.json()["request_id"] == created.json()["request_id"]
        assert len(harness.service.list_messages(conversation.id)) == 1
        lookup = base + "/runs/by-idempotency-key?idempotency_key=stable-key"
        accepted = harness.client.get(lookup, headers=harness.headers())
        assert accepted.status_code == 200
        assert accepted.json() == repeated.json()
        unauthenticated = harness.client.get(lookup, headers=harness.headers(token=False))
        assert unauthenticated.status_code == 401
        missing = harness.client.get(base + "/runs/by-idempotency-key?idempotency_key=unknown", headers=harness.headers())
        assert missing.status_code == 200 and missing.json() is None
        wrong = harness.client.get(
            "/api/v1/conversations/{}/runs/by-idempotency-key?idempotency_key=stable-key".format(other.id),
            headers=harness.headers(),
        )
        assert wrong.status_code == 200 and wrong.json() is None
        conflict = harness.client.post(base + "/runs", json={**payload, "message": "changed"}, headers=harness.headers())
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "idempotency_conflict"
        harness.scheduler.run_next()
        completed = harness.client.get(lookup, headers=harness.headers())
        assert completed.json()["status"] == "completed"
        assert completed.json()["user_message"] == user
        # A persisted legacy/incomplete run without a user row is reported
        # honestly, not inferred from text or its digest.
        incomplete = harness.service.runs.create_run(CreateRunInput(
            conversation_id=other.id, idempotency_key="incomplete", request_digest="digest",
        ))
        partial = harness.client.get(
            "/api/v1/conversations/{}/runs/by-idempotency-key?idempotency_key=incomplete".format(other.id),
            headers=harness.headers(),
        )
        assert partial.json()["request_id"] == incomplete.record.request_id
        assert partial.json()["user_message"] is None
        harness.service.delete_conversation(conversation.id, conversation.revision)
        for path in (lookup, base + "/messages?latest=true", base + "/messages?before_ordinal=2", base + "/messages"):
            denied = harness.client.get(path, headers=harness.headers())
            assert denied.status_code == 404
            assert denied.json()["error"]["code"] == "conversation_not_found"
    finally:
        harness.close()


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_attachment_submission_echo_and_read_do_not_reconsume_grant(tmp_path, kind):
    import json
    from datetime import datetime, timedelta, timezone
    from lv_trans.workbench.service import ATTACHMENT_GRANT_PURPOSE

    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.service.create_conversation()
        selected = tmp_path
        if kind == "file":
            selected = tmp_path / "picked.vi"
            selected.write_text("vi", encoding="utf-8")
        grant = harness.service.grants.issue(
            conversation_id=conversation.id, purpose=ATTACHMENT_GRANT_PURPOSE,
            kind=kind, path=str(selected),
        )
        # Typing a message beyond the old five-minute TTL must not lose selection.
        later = datetime.now(timezone.utc) + timedelta(minutes=10)
        harness.service.grants._now = lambda: later
        base = "/api/v1/conversations/{}".format(conversation.id)
        payload = {"message": "附件", "idempotency_key": "attachment-key", "attachment_grant_ids": [grant.grant_id]}
        created = harness.client.post(base + "/runs", json=payload, headers=harness.headers())
        assert created.status_code == 201
        user = created.json()["user_message"]
        assert user["payload"]["content"] == (
            "附件\n\n本轮选择的附件（路径数据）：\n"
            + ("本地 VI 文件夹：" if kind == "folder" else "本地文件：")
            + json.dumps(grant.canonical_path.replace("\\", "/"), ensure_ascii=False)
        )
        state = harness.service.get_conversation_state(conversation.id)
        approved = state.approved_vi_folders if kind == "folder" else state.approved_vi_paths
        assert grant.canonical_path in approved
        assert user == harness.client.get(base + "/messages?latest=true", headers=harness.headers()).json()["items"][0]
        lookup = base + "/runs/by-idempotency-key?idempotency_key=attachment-key"
        assert harness.client.get(lookup, headers=harness.headers()).json()["user_message"] == user
        # Same accepted identity returns its original fact before touching grants.
        retry = harness.client.post(base + "/runs", json=payload, headers=harness.headers())
        assert retry.status_code == 201
        assert retry.json()["request_id"] == created.json()["request_id"]
        assert retry.json()["user_message"] == user
        different = dict(payload, idempotency_key="another-key")
        replay = harness.client.post(base + "/runs", json=different, headers=harness.headers())
        assert replay.status_code == 409
        assert replay.json()["error"]["code"] == "grant_already_consumed"
        assert harness.client.get(lookup, headers=harness.headers()).json()["user_message"] == user
        assert len(harness.service.list_messages(conversation.id)) == 1
    finally:
        harness.close()


def test_conversation_activity_batch_and_pending_fact(tmp_path, monkeypatch):
    from lv_trans.workbench.approvals import ApprovalKind
    from lv_trans.workbench.models import RunStatus

    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversations = [harness.service.create_conversation(str(index)) for index in range(55)]
        run = harness.service.send_message(conversations[0].id, "active", idempotency_key="active")
        approval = harness.service.approvals.create(
            conversation_id=conversations[0].id, request_id=run.request_id,
            kind=ApprovalKind.action, tool_name="inspect_vi", summary={},
        )
        counts = {"db": 0, "pending": 0}
        execute = harness.service._store.execute
        pending = harness.service.approvals.list_pending
        def counted_execute(operation):
            counts["db"] += 1
            return execute(operation)
        def counted_pending(*args, **kwargs):
            counts["pending"] += 1
            return pending(*args, **kwargs)
        monkeypatch.setattr(harness.service._store, "execute", counted_execute)
        monkeypatch.setattr(harness.service.approvals, "list_pending", counted_pending)
        response = harness.client.get("/api/v1/conversations?limit=100", headers=harness.headers())
        assert response.status_code == 200
        assert counts == {"db": 2, "pending": 1}  # constant reads, not per conversation
        items = response.json()["items"]
        active = next(item for item in items if item["id"] == conversations[0].id)
        assert active["active_run"] == {
            "request_id": run.request_id, "status": "queued", "phase": "", "last_sequence": run.last_sequence,
        }
        assert active["has_pending_approval"] is True
        assert all(item["active_run"] is None and not item["has_pending_approval"] for item in items if item != active)
        detail = harness.client.get("/api/v1/conversations/{}".format(conversations[0].id), headers=harness.headers())
        assert detail.json()["active_run"] == active["active_run"]
        assert detail.json()["has_pending_approval"] is True
        harness.service.approvals.release_all("shutdown")
        # Durable awaiting_approval alone is not evidence of a live waiter.
        harness.service.runs.set_status(run.request_id, RunStatus.running)
        harness.service.runs.set_status(run.request_id, RunStatus.awaiting_approval)
        detail = harness.client.get("/api/v1/conversations/{}".format(conversations[0].id), headers=harness.headers())
        assert detail.json()["active_run"]["status"] == "awaiting_approval"
        assert detail.json()["has_pending_approval"] is False
        harness.service.runs.set_status(run.request_id, RunStatus.failed)
        detail = harness.client.get("/api/v1/conversations/{}".format(conversations[0].id), headers=harness.headers())
        assert detail.json()["active_run"] is None
        first_page = harness.client.get("/api/v1/conversations?limit=50", headers=harness.headers()).json()
        assert first_page["next_cursor"]
        second_page = harness.client.get("/api/v1/conversations", params={"cursor": first_page["next_cursor"]}, headers=harness.headers()).json()
        assert len(first_page["items"]) == 50 and len(second_page["items"]) == 5
        assert len({item["id"] for item in first_page["items"] + second_page["items"]}) == 55
    finally:
        harness.close()


def test_messages_latest_before_wire_and_response_schema(tmp_path):
    from lv_trans.workbench.models import MessageKind, MessageRole

    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.service.create_conversation()
        base = "/api/v1/conversations/{}".format(conversation.id)
        for index in range(201):
            harness.service.conversations.append_message(
                conversation.id, request_id="history", role=MessageRole.user,
                kind=MessageKind.message, body={"content": str(index)},
            )
        latest = harness.client.get(base + "/messages?latest=true", headers=harness.headers())
        assert latest.status_code == 200
        assert [item["ordinal"] for item in latest.json()["items"]] == list(range(2, 202))
        assert latest.json()["next_before_ordinal"] == 2
        assert latest.json()["next_after_ordinal"] is None
        older = harness.client.get(base + "/messages?before_ordinal=2", headers=harness.headers()).json()
        assert [item["ordinal"] for item in older["items"]] == [1]
        assert older["next_before_ordinal"] is None
        default = harness.client.get(base + "/messages", headers=harness.headers()).json()
        assert [item["ordinal"] for item in default["items"]] == list(range(1, 201))
        assert default["next_after_ordinal"] == 200
        for query in ("latest=true&after_ordinal=0", "before_ordinal=2&after_ordinal=0", "latest=true&before_ordinal=2"):
            refused = harness.client.get(base + "/messages?" + query, headers=harness.headers())
            assert refused.status_code == 400
            assert refused.json()["error"]["code"] == "invalid_argument"
        schema = harness._raw_app.openapi()
        expected = [
            ("/api/v1/conversations", "get", "200", "ConversationListResponse"),
            ("/api/v1/conversations", "post", "201", "ConversationSummaryResponse"),
            ("/api/v1/conversations/{conversation_id}", "get", "200", "ConversationDetailResponse"),
            ("/api/v1/conversations/{conversation_id}", "patch", "200", "ConversationSummaryResponse"),
            ("/api/v1/conversations/{conversation_id}/messages", "get", "200", "MessageListResponse"),
            ("/api/v1/conversations/{conversation_id}/runs", "post", "201", "RunSubmissionResponse"),
            ("/api/v1/conversations/{conversation_id}/runs/{request_id}", "get", "200", "RunResponse"),
        ]
        for path, method, status, name in expected:
            result = schema["paths"][path][method]["responses"][status]["content"]["application/json"]["schema"]
            assert result["$ref"].endswith("/" + name)
    finally:
        harness.close()


@pytest.mark.parametrize("size_bytes", [12, 1024 * 1024 + 7])
def test_artifact_wire_dtos_and_openapi_are_path_free(tmp_path, size_bytes):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.service.create_conversation()
        run = harness.service.send_message(conversation.id, "artifact", idempotency_key="artifact")
        root = tmp_path / "private-output"
        root.mkdir()
        target = root / "result.py"
        target.write_bytes(b"x" * size_bytes)
        artifact = harness.service.artifacts.register(
            run.request_id, output_root=str(root), backend_path=str(target),
            target="python", kind="code", manifest={"proof": "private-proof-marker"},
        )
        scope = {"conversation_id": conversation.id, "request_id": run.request_id}
        base = "/api/v1/artifacts/{}".format(artifact.artifact_id)
        listed = harness.client.get(
            "/api/v1/conversations/{}/runs/{}/artifacts".format(conversation.id, run.request_id),
            headers=harness.headers(),
        )
        metadata = harness.client.get(base, params=scope, headers=harness.headers())
        preview = harness.client.get(base + "/preview", params=scope, headers=harness.headers())
        expected_metadata = {
            "artifact_id": artifact.artifact_id, "request_id": run.request_id,
            "target": "python", "kind": "code", "display_name": "result.py",
            "revision": 1, "updated_at": artifact.updated_at,
            "storage_state": "legacy",
        }
        for response in (listed, metadata, preview):
            assert response.status_code == 200
            for private in (
                str(root.resolve()), str(root.resolve()).replace("\\", "/"),
                "private-proof-marker", artifact.evidence["sha256"],
                "canonical_path", "backend_path", "output_root", "manifest", "evidence", "file://",
            ):
                assert private not in response.text
        assert metadata.json() == expected_metadata
        assert listed.json() == {"items": [expected_metadata]}
        assert preview.json() == {
            "artifact_id": artifact.artifact_id, "display_name": "result.py",
            "text": "x" * min(size_bytes, 1024 * 1024),
            "truncated": size_bytes > 1024 * 1024, "size_bytes": size_bytes, "revision": 1,
        }
        assert type(preview.json()["truncated"]) is bool
        assert type(preview.json()["size_bytes"]) is int
        schema = harness._raw_app.openapi()
        expected_schemas = [
            ("/api/v1/conversations/{conversation_id}/runs/{request_id}/artifacts", "ArtifactListResponse"),
            ("/api/v1/artifacts/{artifact_id}", "ArtifactResponse"),
            ("/api/v1/artifacts/{artifact_id}/preview", "ArtifactPreviewResponse"),
        ]
        for path, name in expected_schemas:
            wire_schema = schema["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
            assert wire_schema == {"$ref": "#/components/schemas/" + name}
            assert schema["components"]["schemas"][name]["additionalProperties"] is False
        definitions = schema["components"]["schemas"]
        assert set(definitions["ArtifactResponse"]["properties"]) == set(expected_metadata)
        assert set(definitions["ArtifactResponse"]["required"]) == set(expected_metadata)
        assert definitions["ArtifactListResponse"]["properties"] == {
            "items": {"type": "array", "items": {"$ref": "#/components/schemas/ArtifactResponse"}, "title": "Items"},
        }
        preview_properties = definitions["ArtifactPreviewResponse"]["properties"]
        assert set(preview_properties) == set(preview.json())
        assert set(definitions["ArtifactPreviewResponse"]["required"]) == set(preview.json())
        for key in ("size_bytes", "revision"):
            assert preview_properties[key]["type"] == "integer"
        assert preview_properties["truncated"]["type"] == "boolean"
        assert preview_properties["text"]["type"] == "string"
    finally:
        harness.close()


@pytest.mark.parametrize("endpoint", ["metadata", "list", "preview"])
def test_artifact_response_model_rejects_extra_backend_fields(tmp_path, monkeypatch, endpoint):
    from fastapi.exceptions import ResponseValidationError
    from lv_trans.workbench.artifacts import ArtifactPreview, ArtifactRecord

    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.service.create_conversation()
        run = harness.service.send_message(conversation.id, "artifact", idempotency_key="artifact")
        target = tmp_path / "result.py"
        target.write_bytes(b"x = 1\n")
        artifact = harness.service.artifacts.register(
            run.request_id, output_root=str(tmp_path), backend_path=str(target), target="python", kind="code",
        )
        model = ArtifactPreview if endpoint == "preview" else ArtifactRecord
        original = model.to_dto
        def leaking_dto(record):
            return dict(original(record), backend_path="private-path-must-not-be-wire-legal")
        monkeypatch.setattr(model, "to_dto", leaking_dto)
        if endpoint == "list":
            path = "/api/v1/conversations/{}/runs/{}/artifacts".format(conversation.id, run.request_id)
            scope = {}
        else:
            path = "/api/v1/artifacts/{}".format(artifact.artifact_id)
            if endpoint == "preview":
                path += "/preview"
            scope = {"conversation_id": conversation.id, "request_id": run.request_id}
        # Real TestClient invokes the declared response model, including each
        # list item. Extra server fields must fail, not silently become wire keys.
        with pytest.raises(ResponseValidationError) as exc_info:
            harness.client.get(path, params=scope, headers=harness.headers())
        assert any(error["loc"][-1] == "backend_path" for error in exc_info.value.errors())
    finally:
        harness.close()


def test_artifact_http_scope_and_preview_revalidation_are_unchanged(tmp_path):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.service.create_conversation()
        other = harness.service.create_conversation()
        run = harness.service.send_message(conversation.id, "artifact", idempotency_key="artifact")
        other_run = harness.service.send_message(other.id, "other", idempotency_key="other")
        target = tmp_path / "result.py"
        target.write_bytes(b"x = 1\n")
        artifact = harness.service.artifacts.register(
            run.request_id, output_root=str(tmp_path), backend_path=str(target), target="python", kind="code",
        )
        base = "/api/v1/artifacts/{}".format(artifact.artifact_id)
        scope = {"conversation_id": conversation.id, "request_id": run.request_id}
        list_path = "/api/v1/conversations/{}/runs/{}/artifacts".format(conversation.id, run.request_id)
        for suffix in ("", "/preview"):
            unauthorized = harness.client.get(base + suffix, params=scope, headers=harness.headers(token=False))
            assert unauthorized.status_code == 401
            assert unauthorized.json()["error"]["code"] == "unauthorized"
            wrong_conversation = harness.client.get(
                base + suffix, params={"conversation_id": other.id, "request_id": run.request_id},
                headers=harness.headers(),
            )
            assert wrong_conversation.status_code == 404
            assert wrong_conversation.json()["error"]["code"] == "run_not_found"
            wrong_run = harness.client.get(
                base + suffix, params={"conversation_id": other.id, "request_id": other_run.request_id},
                headers=harness.headers(),
            )
            assert wrong_run.status_code == 404
            assert wrong_run.json()["error"]["code"] == "artifact_not_found"
        assert harness.client.get(base + "/preview", params=scope, headers=harness.headers()).json()["text"] == "x = 1\n"
        target.write_bytes(b"tampered-content-must-not-be-returned\n")
        changed = harness.client.get(base + "/preview", params=scope, headers=harness.headers())
        assert changed.status_code == 409
        assert changed.json()["error"]["code"] == "artifact_changed"
        assert "tampered-content" not in changed.text
        assert str(tmp_path.resolve()) not in changed.text
        # Metadata/list are labels, not proof that the current file was verified.
        assert harness.client.get(base, params=scope, headers=harness.headers()).status_code == 200
        assert harness.client.get(list_path, headers=harness.headers()).json()["items"][0]["artifact_id"] == artifact.artifact_id
        target.unlink()
        missing = harness.client.get(base + "/preview", params=scope, headers=harness.headers())
        assert missing.status_code == 400
        assert missing.json()["error"]["code"] == "path_invalid"
        binary = tmp_path / "binary.bin"
        binary.write_bytes(b"\x00\x01")
        unsupported = harness.service.artifacts.register(
            run.request_id, output_root=str(tmp_path), backend_path=str(binary), target="", kind="data",
        )
        forbidden = harness.client.get(
            "/api/v1/artifacts/{}/preview".format(unsupported.artifact_id),
            params=scope, headers=harness.headers(),
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["error"]["code"] == "forbidden"
    finally:
        harness.close()


@pytest.mark.parametrize("endpoint", ["metadata", "list", "preview"])
def test_artifact_deleted_conversation_is_not_visible(tmp_path, endpoint):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.service.create_conversation()
        run = harness.service.send_message(conversation.id, "artifact", idempotency_key="artifact")
        target = tmp_path / "result.py"
        target.write_bytes(b"x = 1\n")
        artifact = harness.service.artifacts.register(
            run.request_id, output_root=str(tmp_path), backend_path=str(target), target="python", kind="code",
        )
        if endpoint == "list":
            path = "/api/v1/conversations/{}/runs/{}/artifacts".format(conversation.id, run.request_id)
            scope = {}
        else:
            path = "/api/v1/artifacts/{}".format(artifact.artifact_id)
            if endpoint == "preview":
                path += "/preview"
            scope = {"conversation_id": conversation.id, "request_id": run.request_id}
        assert harness.client.get(path, params=scope, headers=harness.headers()).status_code == 200
        assert harness.scheduler.run_next() is True
        harness.service.delete_conversation(conversation.id, conversation.revision)
        # Keep the valid file/hash unchanged: a deleted conversation must not
        # expose even a perfectly valid artifact through its old ID/run scope.
        deleted = harness.client.get(path, params=scope, headers=harness.headers())
        assert deleted.status_code == 404
        assert deleted.json()["error"]["code"] == "conversation_not_found"
    finally:
        harness.close()


@pytest.mark.parametrize("updates, expected_fields", [
    ([], {"status": "started"}),
    ([("tool.progress", {"phase": ""})], {"status": "progress", "phase": ""}),
    ([("tool.completed", {"ok": True})], {"status": "completed", "ok": True}),
    ([("tool.completed", {"ok": False})], {"status": "completed", "ok": False}),
    ([("tool.failed", {"error": ""})], {"status": "failed", "error": ""}),
    ([("tool.progress", {"phase": "extract"}), ("tool.failed", {"error": "failed"})],
     {"status": "failed", "phase": "extract", "error": "failed"}),
])
def test_run_tool_wire_preserves_sparse_fields_and_openapi_types(tmp_path, updates, expected_fields):
    from lv_trans.workbench.events import EventType

    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.service.create_conversation()
        base = "/api/v1/conversations/{}/runs".format(conversation.id)
        payload = {"message": "tool", "idempotency_key": "tool-wire"}
        submitted = harness.client.post(base, json=payload, headers=harness.headers())
        assert submitted.status_code == 201
        request_id = submitted.json()["request_id"]
        events = [(EventType.tool_started, {"tool_call_id": "call-1", "tool_name": "inspect_vi"})]
        events.extend((EventType(name), dict(fields, tool_call_id="call-1")) for name, fields in updates)
        harness.service.runs.append_events(request_id, events, expected_conversation_id=conversation.id)
        expected_tool = {"tool_call_id": "call-1", "tool_name": "inspect_vi", **expected_fields}
        record = harness.service.get_run(conversation.id, request_id)
        assert record.projection["tools"] == [expected_tool]
        fetched = harness.client.get(base + "/" + request_id, headers=harness.headers())
        accepted = harness.client.get(base + "/by-idempotency-key?idempotency_key=tool-wire", headers=harness.headers())
        repeated = harness.client.post(base, json=payload, headers=harness.headers())
        for response, status in ((fetched, 200), (accepted, 200), (repeated, 201)):
            assert response.status_code == status
            tool = response.json()["projection"]["tools"][0]
            assert tool == expected_tool  # No absent phase/ok/error is manufactured as null.
            for field in ("phase", "ok", "error"):
                if field in expected_fields:
                    assert type(tool[field]) is (bool if field == "ok" else str)
                else:
                    assert field not in tool
        assert fetched.json()["high_water"] == record.last_sequence
        schema = harness._raw_app.openapi()
        response_schema = schema["paths"]["/api/v1/conversations/{conversation_id}/runs/{request_id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        assert response_schema == {"$ref": "#/components/schemas/RunResponse"}
        definitions = schema["components"]["schemas"]
        assert definitions["RunResponse"]["properties"]["projection"] == {"$ref": "#/components/schemas/RunProjectionResponse"}
        assert definitions["RunProjectionResponse"]["properties"]["tools"]["items"] == {"$ref": "#/components/schemas/RunToolResponse"}
        tool_schema = definitions["RunToolResponse"]
        assert tool_schema["additionalProperties"] is False
        assert set(tool_schema["required"]) == {"tool_call_id", "tool_name", "status"}
        assert set(tool_schema["properties"]) == {"tool_call_id", "tool_name", "status", "phase", "ok", "error"}
        for field, kind in (("phase", "string"), ("ok", "boolean"), ("error", "string")):
            property_schema = tool_schema["properties"][field]
            # Pydantic v2 expresses nullable types as anyOf; v1 may omit null.
            choices = property_schema.get("anyOf", [property_schema])
            types = {choice.get("type") for choice in choices}
            assert kind in types
            assert types <= {kind, "null"}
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
