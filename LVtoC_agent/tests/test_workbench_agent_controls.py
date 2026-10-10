"""Agent controls regressions; fake providers and temporary files only."""
import io
import json
from unittest.mock import Mock

import pytest

from lv_trans.workbench.model_discovery import discover_models, _NoRedirect
from lv_trans.workbench.model_settings import default_fields
pytest.importorskip("fastapi", reason="可选 API 测试依赖 fastapi 不可用")
pytest.importorskip("httpx", reason="可选 API 测试依赖 httpx 不可用")
from workbench_api_support import ApiHarness


def test_max_effort_api_persists_and_is_exposed_in_catalog(tmp_path):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        response = harness.client.patch("/api/v1/settings/chat",
            json={"expected_revision": 0, "fields": {"reasoning_effort": "max", "thinking_enabled": True}},
            headers=harness.headers())
        assert response.status_code == 200, response.text
        assert response.json()["revision"] == 1
        assert response.json()["fields"]["reasoning_effort"] == "max"
        saved = harness.client.get("/api/v1/settings/chat", headers=harness.headers()).json()
        assert saved["fields"]["reasoning_effort"] == "max"
        assert saved["catalog"]["reasoning_efforts"] == ["off", "low", "medium", "high", "xhigh", "max"]
        stale = harness.client.patch("/api/v1/settings/chat",
            json={"expected_revision": 0, "fields": {"reasoning_effort": "low"}}, headers=harness.headers())
        assert stale.status_code == 409
        assert harness.client.get("/api/v1/settings/chat", headers=harness.headers()).json()["fields"]["reasoning_effort"] == "max"
    finally:
        harness.close()


def test_selected_vi_reaches_model_and_persisted_history(tmp_path):
    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.service.create_conversation("attachment")
        vi = tmp_path / "测量 file.vi"
        vi.write_bytes(b"offline fixture, not a real VI")
        grant = harness.service.grants.issue(conversation_id=conversation.id,
            purpose="composer-attachment", kind="file", path=str(vi))
        response = harness.client.post("/api/v1/conversations/{}/runs".format(conversation.id),
            json={"message": "解析这个vi", "attachment_grant_ids": [grant.grant_id]}, headers=harness.headers())
        assert response.status_code == 201, response.text
        execution = harness.service.get_execution(response.json()["request_id"])
        client = execution.client
        harness.scheduler.run_next()
        content = client.calls[0][-1]["content"]
        assert "解析这个vi" in content
        assert vi.as_posix() in content
        from lv_trans.desktop_tools import extract_vi_paths
        assert vi.as_posix() in extract_vi_paths(content)
        persisted = harness.service.list_messages(conversation.id)
        assert persisted[0].payload["content"] == content
        assert str(vi.resolve()) in harness.service.get_conversation_state(conversation.id).approved_vi_paths
        # A new turn without attachments must not reintroduce every authorized path.
        harness.service.send_message(conversation.id, "继续")
        history = harness.service.list_messages(conversation.id)
        assert history[-1].payload["content"] == "继续"
        replay = harness.client.post("/api/v1/conversations/{}/runs".format(conversation.id),
            json={"message": "解析这个vi", "attachment_grant_ids": [grant.grant_id]}, headers=harness.headers())
        assert replay.status_code != 201
    finally:
        harness.close()


def test_concurrent_same_key_consumes_grant_and_accepts_once(tmp_path):
    import threading
    harness = ApiHarness(tmp_path / "app.db")
    conversation = harness.service.create_conversation("concurrent")
    grant = harness.service.grants.issue(conversation_id=conversation.id,
        purpose="composer-attachment", kind="folder", path=str(tmp_path))
    barrier = threading.Barrier(4)
    accepted, errors = [], []
    def submit():
        try:
            barrier.wait()
            accepted.append(harness.service.send_message(conversation.id, "go", idempotency_key="same",
                attachment_grant_ids=[grant.grant_id]))
        except Exception as error:
            errors.append(error)
    threads = [threading.Thread(target=submit) for _ in range(4)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        assert not errors and len(accepted) == 4
        assert len({run.request_id for run in accepted}) == 1
        assert len(harness.service.list_messages(conversation.id)) == 1
        assert harness.service._store.execute(lambda conn: conn.execute("SELECT count(*) FROM run_acceptances").fetchone()[0]) == 1
        assert len(harness.scheduler._entries) == 1
    finally:
        harness.close()


def test_folder_attachment_uses_agent_preread_marker(tmp_path):
    from lv_trans.desktop_tools import extract_vi_folder_paths
    harness = ApiHarness(tmp_path / "app.db")
    try:
        conversation = harness.service.create_conversation("folder")
        grant = harness.service.grants.issue(conversation_id=conversation.id,
            purpose="composer-attachment", kind="folder", path=str(tmp_path))
        response = harness.client.post("/api/v1/conversations/{}/runs".format(conversation.id),
            json={"message": "解析这个文件夹", "attachment_grant_ids": [grant.grant_id]}, headers=harness.headers())
        assert response.status_code == 201, response.text
        client = harness.service.get_execution(response.json()["request_id"]).client
        harness.scheduler.run_next()
        content = client.calls[0][-1]["content"]
        assert extract_vi_folder_paths(content) == [tmp_path.as_posix()]
    finally:
        harness.close()


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_model_discovery_auth_and_unknown_capabilities(monkeypatch, protocol):
    from lv_trans.workbench import model_discovery as module
    opener = Mock()
    opener.open.return_value = io.BytesIO(json.dumps({"data": [{"id": "custom-model"}, {"id": "custom-model"}]}).encode())
    monkeypatch.setattr(module, "build_opener", Mock(return_value=opener))
    fields = dict(default_fields(), protocol=protocol)
    result = discover_models(fields, "fake-test-only-key")
    assert result["source"] == "remote"
    assert len(result["models"]) == 1
    assert result["models"][0]["capabilities_known"] is False
    request = opener.open.call_args.args[0]
    assert request.full_url == fields["base_url"] + "/models"
    headers = {k.lower(): v for k, v in request.header_items()}
    if protocol == "anthropic":
        assert headers["x-api-key"] == "fake-test-only-key"
        assert "authorization" not in headers
    else:
        assert headers["authorization"] == "Bearer fake-test-only-key"
    assert "fake-test-only-key" not in json.dumps(result)


@pytest.mark.parametrize("payload", [b"invalid", b'{"data": []}', b'{"data": [], "has_more": true}', b'x' * (1024 * 1024 + 1)], ids=["invalid-json", "empty", "partial", "oversized"])
def test_model_discovery_safe_fallback(monkeypatch, payload):
    from lv_trans.workbench import model_discovery as module
    opener = Mock()
    opener.open.return_value = io.BytesIO(payload)
    monkeypatch.setattr(module, "build_opener", Mock(return_value=opener))
    result = discover_models(default_fields(), "fake-secret")
    assert result["source"] == "catalog"
    assert result["models"]
    assert result["notice"]
    assert "fake-secret" not in json.dumps(result)


def test_discovery_redirects_never_forward_credentials():
    assert _NoRedirect().redirect_request(None, None, 302, "redirect", {}, "https://other.example") is None


def test_model_discovery_api_revision_guard(tmp_path, monkeypatch):
    from lv_trans.workbench.api.routes import settings
    discovery = Mock(return_value={"models": [], "source": "remote", "notice": ""})
    monkeypatch.setattr(settings, "discover_models", discovery)
    harness = ApiHarness(tmp_path / "app.db")
    try:
        url = "/api/v1/settings/chat/models"
        assert harness.client.get(url, headers=harness.headers()).status_code == 422
        assert harness.client.get(url + "?expected_revision=1", headers=harness.headers()).status_code == 409
        discovery.assert_not_called()
        response = harness.client.get(url + "?expected_revision=0", headers=harness.headers())
        assert response.status_code == 200
        assert response.json()["revision"] == 0
        discovery.assert_called_once()
    finally:
        harness.close()
