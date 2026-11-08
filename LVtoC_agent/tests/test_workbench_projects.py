"""Independent project selection/persistence and explicit conversation creation."""
import threading

import pytest

pytestmark = pytest.mark.integration

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from workbench_api_support import ApiHarness


def _select(harness, folder):
    harness.service.picker._runner = lambda _request: str(folder)
    outcome = {}
    thread = threading.Thread(target=lambda: outcome.setdefault("response", harness.client.post(
        "/api/v1/projects/folders", headers=harness.headers())))
    thread.start()
    assert harness.service.serve_picker_one(timeout_seconds=2)
    thread.join(5)
    assert not thread.is_alive()
    response = outcome["response"]
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"selection_id", "display_name"}
    return response.json()


def _create(harness, folder):
    selected = _select(harness, folder)
    response = harness.client.post("/api/v1/projects", headers=harness.headers(),
                                   json={"name": selected["display_name"], "selection_id": selected["selection_id"]})
    assert response.status_code == 201, response.text
    return response.json(), selected


def test_project_creation_never_creates_conversation_and_survives_restart(tmp_path):
    folder = tmp_path / "MotorControl"
    folder.mkdir()
    db = tmp_path / "app.db"
    harness = ApiHarness(db)
    try:
        project, selected = _create(harness, folder)
        assert project["name"] == "MotorControl" and project["conversation_ids"] == []
        assert harness.service.list_conversations()[0] == []
        assert not harness.service.grants._grants
        assert str(folder) not in str(project)
        reused = harness.client.post("/api/v1/projects", headers=harness.headers(),
                                     json={"name": "Again", "selection_id": selected["selection_id"]})
        assert reused.status_code == 410
    finally:
        harness.close()
    harness = ApiHarness(db)
    try:
        items = harness.client.get("/api/v1/projects", headers=harness.headers()).json()["items"]
        assert items == [project]
        assert harness.service.list_conversations()[0] == []
        for _ in range(2):
            response = harness.client.post("/api/v1/projects/{}/conversations".format(project["id"]), headers=harness.headers())
            assert response.status_code == 201, response.text
            body = response.json()
            assert body["conversation"]["title"] == "新对话"
            grant = harness.service.grants.get(body["attachment"]["grant_id"])
            assert grant.conversation_id == body["conversation"]["id"]
            assert grant.purpose == "composer-attachment" and grant.canonical_path == str(folder.resolve())
            state = harness.service.get_conversation_state(grant.conversation_id)
            assert state.approved_vi_folders == (str(folder.resolve()),)
            assert state.vi_permission_mode == "auto"
        listed = harness.client.get("/api/v1/projects", headers=harness.headers()).json()["items"][0]
        assert len(listed["conversation_ids"]) == 2
    finally:
        harness.close()


def test_project_attachment_can_be_sent_after_editing_delay(tmp_path):
    from datetime import datetime, timedelta, timezone

    harness = ApiHarness(tmp_path / "app.db")
    try:
        project, _ = _create(harness, tmp_path)
        created = harness.client.post(
            "/api/v1/projects/{}/conversations".format(project["id"]), headers=harness.headers())
        assert created.status_code == 201
        body = created.json()
        conversation_id = body["conversation"]["id"]
        grant_id = body["attachment"]["grant_id"]
        later = datetime.now(timezone.utc) + timedelta(minutes=10)
        harness.service.grants._now = lambda: later
        assert harness.service.grants.purge_expired() == 0
        assert harness.service.get_conversation_state(conversation_id).approved_vi_folders == (str(tmp_path.resolve()),)
        response = harness.client.post(
            "/api/v1/conversations/{}/runs".format(conversation_id), headers=harness.headers(),
            json={"message": "解析项目中的 VI", "attachment_grant_ids": [grant_id],
                  "idempotency_key": "delayed-project"})
        assert response.status_code == 201, response.text
        assert str(tmp_path.resolve()) in harness.service.get_conversation_state(conversation_id).approved_vi_folders
        assert "本地 VI 文件夹：" in response.json()["user_message"]["payload"]["content"]
        assert harness.service.grants.get(grant_id).consumed_at is not None
    finally:
        harness.close()


def test_project_selection_cancel_expiry_and_path_inputs_do_not_create_chats(tmp_path, monkeypatch):
    from lv_trans.workbench import projects
    harness = ApiHarness(tmp_path / "app.db")
    try:
        selected = _select(harness, tmp_path)
        assert harness.client.delete("/api/v1/projects/folders/" + selected["selection_id"], headers=harness.headers()).status_code == 200
        for selection_id in (selected["selection_id"], "invented"):
            assert harness.client.post("/api/v1/projects", headers=harness.headers(), json={"name":"Project", "selection_id":selection_id}).status_code == 410
        selected = _select(harness, tmp_path)
        with monkeypatch.context() as patch:
            patch.setattr(projects.time, "monotonic", lambda: 10 ** 20)
            assert harness.client.post("/api/v1/projects", headers=harness.headers(), json={"name":"Project", "selection_id":selected["selection_id"]}).status_code == 410
        assert harness.client.post("/api/v1/projects", headers=harness.headers(), json={"name":"Project", "selection_id":"x", "canonical_path":str(tmp_path)}).status_code == 422
        assert harness.service.list_conversations()[0] == []
    finally:
        harness.close()


def test_missing_project_source_refuses_chat_and_deleted_chat_keeps_project(tmp_path):
    folder = tmp_path / "Source"
    folder.mkdir()
    harness = ApiHarness(tmp_path / "app.db")
    try:
        project, _ = _create(harness, folder)
        folder.rmdir()
        endpoint = "/api/v1/projects/{}/conversations".format(project["id"])
        assert harness.client.post(endpoint, headers=harness.headers()).status_code == 410
        assert harness.service.list_conversations()[0] == []
        folder.mkdir()
        body = harness.client.post(endpoint, headers=harness.headers()).json()
        conv = body["conversation"]
        harness.service.delete_conversation(conv["id"], conv["revision"])
        assert harness.client.get("/api/v1/projects", headers=harness.headers()).json()["items"] == [project]
    finally:
        harness.close()


def test_project_picker_result_cannot_survive_service_close(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from lv_trans.workbench.errors import WorkbenchError
    harness = ApiHarness(tmp_path / "app.db")
    try:
        def late_result(**_kwargs):
            harness.service.projects.close()
            return SimpleNamespace(canonical_path=str(tmp_path), display_name="Source")
        monkeypatch.setattr(harness.service, "request_picker", late_result)
        with pytest.raises(WorkbenchError) as error:
            harness.service.projects.select_folder()
        assert error.value.code.value == "workbench_closing"
        assert not harness.service.projects._selections
        assert harness.service.list_conversations()[0] == []
    finally:
        harness.close()


def test_project_policy_is_read_only_authority_for_existing_and_new_chats(tmp_path):
    import json
    from lv_trans.workbench.projects import PROJECT_SCOPE_PREFIX

    harness = ApiHarness(tmp_path / "app.db")
    try:
        project, _ = _create(harness, tmp_path)
        endpoint = "/api/v1/projects/{}/conversations".format(project["id"])
        ids = [harness.client.post(endpoint, headers=harness.headers()).json()["conversation"]["id"] for _ in range(2)]
        scope = PROJECT_SCOPE_PREFIX + project["id"]
        def document():
            return harness.service._store.execute(lambda c: c.execute(
                "SELECT metadata_json FROM settings_metadata WHERE scope = ?", (scope,)).fetchone()[0])
        before = document()
        for identity in ids:
            detail = harness.client.get("/api/v1/conversations/" + identity, headers=harness.headers()).json()
            assert detail["project_id"] == project["id"] and detail["vi_permission_mode"] == "auto"
            captured = harness.service.settings.capture_run(identity, [])
            assert captured.vi_permission_mode == "auto"
            assert str(tmp_path.resolve()) in captured.approved_folders
        sibling = harness.service.get_conversation(ids[1])
        rejected = harness.client.patch("/api/v1/conversations/{}/policy".format(ids[0]), headers=harness.headers(),
            json={"expected_revision": 1, "vi_permission_mode": "ask"})
        assert rejected.status_code == 403
        assert document() == before and harness.service.get_conversation(ids[1]) == sibling
        # A project with an explicitly configured ASK policy remains ASK for all chats.
        configured = dict(json.loads(before), vi_permission_mode="ask")
        harness.service._store.transaction(lambda c: c.execute(
            "UPDATE settings_metadata SET metadata_json = ? WHERE scope = ?", (json.dumps(configured), scope)))
        for identity in ids:
            assert harness.service.get_conversation_state(identity).vi_permission_mode == "ask"
            assert harness.service.settings.capture_run(identity, []).vi_permission_mode == "ask"
        # Older project records use the documented default, without rewriting metadata.
        configured.pop("vi_permission_mode")
        harness.service._store.transaction(lambda c: c.execute(
            "UPDATE settings_metadata SET metadata_json = ? WHERE scope = ?", (json.dumps(configured), scope)))
        before = document()
        assert harness.service.settings.capture_run(ids[0], []).vi_permission_mode == "auto"
        assert document() == before
    finally:
        harness.close()
