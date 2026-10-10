"""SettingsService 测试（设计 §7.2 末段、§12 settings 行）。

scope 分离、revision CAS、环境变量只读 provenance（值不返回）、secret
write-only 且 conversion capability=false 时如实失败。
"""

from __future__ import annotations

import pytest

from lv_trans.workbench.errors import WorkbenchError
from lv_trans.workbench.settings import SettingsService
from lv_trans.workbench.store import WorkbenchStore


@pytest.fixture(autouse=True)
def isolate_legacy_secret_lookup(tmp_path, monkeypatch):
    from lv_trans import desktop_client
    from lv_trans.llm import model_settings, secrets
    monkeypatch.setenv("APPDATA", str(tmp_path / "isolated-appdata"))
    def forbidden():
        pytest.fail("workbench must not access a global secret store")
    for module in (desktop_client, model_settings, secrets):
        monkeypatch.setattr(module, "get_secret_store", forbidden)
    monkeypatch.setattr(model_settings, "app_data_dir", lambda: tmp_path / "isolated-model-settings")


class FakeSecretStore:
    def __init__(self):
        self.values = {}
        self.cleared = []

    def load(self, scope):
        return self.values.get(scope)

    def save(self, scope, value):
        self.values[scope] = value

    def clear(self, scope):
        self.values.pop(scope, None)
        self.cleared.append(scope)


@pytest.fixture
def store(tmp_path):
    handle = WorkbenchStore(tmp_path / "wb.db")
    yield handle
    handle.close()


def test_initial_get_and_update_cas(store):
    service = SettingsService(store)
    chat = service.get("chat")
    assert chat.revision == 0
    assert set(chat.fields) == {"provider", "model", "base_url", "protocol", "reasoning_effort", "thinking_enabled"}
    assert chat.fields["provider"] == "GLM"
    assert chat.catalog["providers"]
    assert store.execute(lambda conn: conn.execute("SELECT count(*) FROM settings_metadata").fetchone()[0]) == 0
    assert chat.capabilities == {"secret_write": False}

    updated = service.update("chat", 0, {"provider": "glm", "model": "glm-5.3"})
    assert updated.revision == 1
    assert updated.fields["provider"] == "GLM"
    with pytest.raises(WorkbenchError) as exc_info:
        service.update("chat", 0, {"provider": "other"})
    assert exc_info.value.code.value == "stale_revision"
    assert service.get("chat").fields["provider"] == "GLM"


def test_agent_settings_are_typed_independent_and_cas(store):
    service = SettingsService(store, secret_store=FakeSecretStore())
    agent = service.get("agent")
    assert agent.revision == 0 and agent.fields["max_agent_rounds"] == 24
    assert isinstance(agent.fields["enabled_skill_ids"], list)
    updated = service.update("agent", 0, {"enabled_skill_ids": ["vi-inspection"],
        "supplemental_prompt": "test instructions", "max_agent_rounds": 2})
    assert updated.fields["enabled_skill_ids"] == ["vi-inspection"]
    assert updated.revision == 1 and service.get("chat").revision == 0
    assert not updated.has_secret and updated.capabilities == {"secret_write": False}
    with pytest.raises(WorkbenchError) as error:
        service.update("agent", 0, {"max_agent_rounds": 3})
    assert error.value.code.value == "stale_revision"


@pytest.mark.parametrize("patch", [
    {"enabled_skill_ids": "vi-inspection"}, {"enabled_skill_ids": ["unknown"]},
    {"enabled_skill_ids": ["vi-inspection", "vi-inspection"]}, {"enabled_skill_ids": [1]},
    {"max_agent_rounds": True}, {"max_agent_rounds": 0}, {"max_agent_rounds": 25},
    {"max_tool_calls": "32"}, {"max_tool_calls": 129}, {"context_budget_chars": 15999},
    {"context_budget_chars": 120001}, {"supplemental_prompt": "x" * 8193}, {"api_key": "fake-key"},
])
def test_agent_invalid_fields_never_write(store, patch):
    service = SettingsService(store)
    with pytest.raises(WorkbenchError):
        service.update("agent", 0, patch)
    assert service.get("agent").revision == 0
    assert store.execute(lambda conn: conn.execute("SELECT count(*) FROM settings_metadata").fetchone()[0]) == 0


def test_capture_run_freezes_all_scopes_and_secret_identity(store):
    from dataclasses import replace
    from lv_trans.workbench.conversations import ConversationRepository
    conversations = ConversationRepository(store)
    conversation = conversations.create("snapshot")
    secrets = FakeSecretStore()
    service = SettingsService(store, secret_store=secrets)
    service.set_secret("chat", "test-only-key")
    service.update("agent", 0, {"enabled_skill_ids": ["vi-inspection"], "supplemental_prompt": "PRIVATE"})
    state = conversations.get_state(conversation.id)
    conversations.save_state(conversation.id, state.revision, replace(state, agent_mode="plan", approved_vi_paths=("D:/allowed.vi",)))
    captured = service.capture_run(conversation.id, ["vi-inspection"])
    service.update("chat", 0, {"provider": "DeepSeek"})
    service.set_secret("chat", "other-key")
    service.update("agent", 1, {"enabled_skill_ids": [], "supplemental_prompt": "changed"})
    state = conversations.get_state(conversation.id)
    conversations.save_state(conversation.id, state.revision, replace(state, agent_mode="manual", approved_vi_paths=()))
    assert captured.agent_mode == "plan" and captured.approved_paths == ("D:/allowed.vi",)
    assert captured.chat_fields["provider"] == "GLM" and captured.api_key == "test-only-key"
    assert captured.agent_fields["supplemental_prompt"] == "PRIVATE"
    assert captured.agent_fields["enabled_skill_ids"] == ("vi-inspection",)
    assert captured.skills[0].id == "vi-inspection"
    from lv_trans.workbench.production import build_model_settings, MODEL_EXECUTION_FIELDS
    model = build_model_settings(dict(captured.chat_fields), captured.api_key)
    assert all(getattr(model, field) == captured.chat_fields[field] for field in MODEL_EXECUTION_FIELDS)
    assert captured.chat_fields["max_input_chars"] == 48000
    assert captured.chat_fields["max_output_tokens"] == 32768
    assert "max_input_chars" not in service.get("chat").fields
    with pytest.raises(TypeError):
        captured.agent_fields["max_agent_rounds"] = 9
    rendered = repr(captured) + str(captured.summary())
    assert all(private not in rendered for private in ("PRIVATE", "D:/allowed.vi", "test-only-key"))


def test_scope_isolation(store):
    service = SettingsService(store)
    service.update("chat", 0, {"provider": "glm"})
    service.update("conversion", 0, {"provider": "internal"})
    assert service.get("chat").revision == 1
    assert service.get("conversion").revision == 1
    with pytest.raises(WorkbenchError) as exc_info:
        service.get("desktop")
    assert exc_info.value.code.value == "invalid_argument"


def test_unknown_and_credential_fields_rejected(store):
    service = SettingsService(store)
    with pytest.raises(WorkbenchError) as exc_info:
        service.update("chat", 0, {"unknown_field": 1})
    assert exc_info.value.code.value == "invalid_argument"
    with pytest.raises(WorkbenchError) as exc_info:
        service.update("chat", 0, {"api_key": "sk-xxx"})
    assert exc_info.value.code.value == "invalid_argument"
    with pytest.raises(WorkbenchError):
        service.update("chat", 0, {"model": {"nested": True}})


def test_secret_write_only_via_adapter(store):
    secrets = FakeSecretStore()
    service = SettingsService(store, secret_store=secrets)
    service.set_secret("chat", "secret-value")
    snapshot = service.get("chat")
    assert snapshot.has_secret is True
    assert "secret-value" not in str(snapshot.to_dto())  # 值绝不出现在读侧
    identity = "GLM|https://open.bigmodel.cn"
    assert secrets.values[identity] == "secret-value"
    service.clear_secret("chat")
    assert service.get("chat").has_secret is False
    assert secrets.cleared == [identity]


def test_conversion_secret_write_refused(store):
    secrets = FakeSecretStore()
    service = SettingsService(store, secret_store=secrets)
    with pytest.raises(WorkbenchError) as exc_info:
        service.set_secret("conversion", "sk-xxx")
    assert exc_info.value.code.value == "secret_write_unsupported"
    with pytest.raises(WorkbenchError) as exc_info:
        service.clear_secret("conversion")
    assert exc_info.value.code.value == "secret_write_unsupported"
    capabilities = service.get("conversion").capabilities
    assert capabilities == {"secret_write": False}


def test_chat_without_adapter_refuses_secret(store):
    service = SettingsService(store)
    with pytest.raises(WorkbenchError) as exc_info:
        service.set_secret("chat", "x")
    assert exc_info.value.code.value == "secret_write_unsupported"
    assert service.get("chat").capabilities["secret_write"] is False


def test_env_provenance_readonly_no_values(store, monkeypatch):
    monkeypatch.setenv("LV_TEST_MODEL_URL", "http://internal/model")
    service = SettingsService(store, conversion_env={"base_url": "LV_TEST_MODEL_URL"})
    snapshot = service.get("conversion")
    assert snapshot.provenance == [
        {"field": "base_url", "source": "env", "name": "LV_TEST_MODEL_URL", "set": True}
    ]
    # 值不出现在任何响应面。
    assert "internal" not in str(snapshot.to_dto())
    with pytest.raises(WorkbenchError) as exc_info:
        service.update("conversion", 0, {"base_url": "http://other"})
    assert exc_info.value.code.value == "invalid_argument"
    unset = SettingsService(store, conversion_env={"model": "LV_TEST_MODEL"})
    assert unset.get("conversion").provenance[0]["set"] is False
    assert all(item["source"] != "env" for item in service.get("chat").provenance)


@pytest.mark.parametrize("patch", [
    {"provider": "unknown"}, {"model": ""}, {"model": "x" * 257},
    {"model": "gpt-5.2"}, {"protocol": "invalid"}, {"reasoning_effort": "extreme"},
    {"thinking_enabled": 1}, {"thinking_enabled": "false"},
    {"base_url": "ftp://localhost/v1"}, {"base_url": "https://evil.example/v1"},
    {"base_url": "https://api.openai.com/v1"},
    {"base_url": "http://user:pass@localhost/v1"},
    {"base_url": "http://localhost/v1?q=secret"}, {"base_url": "http://localhost/v1#key"},
    {"base_url": "http://localhost:bad/v1"}, {"base_url": "http://localhost/v1?"},
])
def test_chat_rejects_invalid_fields_without_writes(store, patch):
    service = SettingsService(store)
    with pytest.raises(WorkbenchError) as error:
        service.update("chat", 0, patch)
    assert error.value.code.value == "invalid_argument"
    assert service.get("chat").revision == 0


@pytest.mark.parametrize("endpoint", [
    "http://localhost:8321/v1", "http://192.168.1.2/v1", "http://169.254.1.1/v1",
    "http://[::1]:8123/v1", "https://open.bigmodel.cn/api/coding/paas/v4",
])
def test_chat_preserves_forwarders_and_coding(store, endpoint):
    service = SettingsService(store)
    snapshot = service.update("chat", 0, {"base_url": endpoint, "model": "custom-model"})
    assert snapshot.fields["base_url"] == endpoint
    assert snapshot.fields["model"] == "custom-model"


def test_provider_switch_and_partial_legacy_projection(store):
    import json
    store.transaction(lambda conn: conn.execute(
        "INSERT INTO settings_metadata(scope,revision,metadata_json,updated_at) VALUES(?,?,?,?)",
        ("chat", 3, json.dumps({"provider": "openai"}), "now")))
    service = SettingsService(store)
    original = service.get("chat")
    assert original.revision == 3
    assert original.fields["provider"] == "GPT"
    assert original.fields["model"] == "gpt-5.6-sol"
    assert original.fields["base_url"] == "https://api.openai.com/v1"
    changed = service.update("chat", 3, {"provider": "deepseek"})
    assert changed.fields["model"] == "deepseek-v4-flash"
    assert changed.fields["base_url"] == "https://api.deepseek.com"
    changed = service.update("chat", 4, {"provider": "glm"})
    assert changed.fields["model"] == "glm-5.3"
    saved = store.execute(lambda conn: conn.execute(
        "SELECT metadata_json FROM settings_metadata WHERE scope='chat'").fetchone()[0])
    assert json.loads(saved) == changed.fields


def test_provider_switch_preserves_custom_model_and_forwarder(store):
    service = SettingsService(store)
    service.update("chat", 0, {"model": "custom", "base_url": "http://localhost:9000/v1"})
    changed = service.update("chat", 1, {"provider": "GPT"})
    assert changed.fields["model"] == "custom"
    assert changed.fields["base_url"] == "http://localhost:9000/v1"


def test_secrets_provider_origin_isolation_and_cas(store):
    secrets = FakeSecretStore()
    service = SettingsService(store, secret_store=secrets)
    service.set_secret("chat", "glm-key", 0)
    service.update("chat", 0, {"provider": "GPT"})
    assert not service.get("chat").has_secret
    with pytest.raises(WorkbenchError) as error:
        service.set_secret("chat", "wrong-key", 0)
    assert error.value.code.value == "stale_revision"
    with pytest.raises(WorkbenchError):
        service.clear_secret("chat", 0)
    service.set_secret("chat", "gpt-key", 1)
    service.update("chat", 1, {"provider": "GLM"})
    assert service.runtime_chat()[1] == "glm-key"
    service.update("chat", 2, {"base_url": "http://localhost:9000/v1"})
    assert not service.get("chat").has_secret
    service.set_secret("chat", "forwarder", 3)
    service.update("chat", 3, {"base_url": "http://LOCALHOST:9000/other"})
    assert service.runtime_chat()[1] == "forwarder"
    assert all("key" not in str(value.to_dto()) for value in [service.get("chat")])


@pytest.fixture
def fake_dpapi(monkeypatch):
    from lv_trans.workbench import production
    def decrypt(value):
        if not value:
            return ""
        if not value.startswith("encrypted:"):
            raise ValueError("bad ciphertext")
        return value[len("encrypted:"):]
    monkeypatch.setattr(production, "protect_secret", lambda value: "encrypted:" + value)
    monkeypatch.setattr(production, "unprotect_secret", decrypt)
    return production


def test_legacy_migration_retains_original_and_never_resurrects(store, tmp_path, fake_dpapi):
    import json
    legacy = tmp_path / "workbench-chat-secret.bin"
    legacy.write_text("encrypted:old-key", encoding="utf-8")
    secrets = fake_dpapi.DpapiSecretStore(tmp_path)
    service = SettingsService(store, secret_store=secrets)
    assert service.runtime_chat()[1] == "old-key"
    service.update("chat", 0, {"provider": "GPT"})
    assert not service.get("chat").has_secret
    service.update("chat", 1, {"provider": "GLM"})
    service.clear_secret("chat", 2)
    restarted = SettingsService(store, secret_store=fake_dpapi.DpapiSecretStore(tmp_path))
    assert not restarted.get("chat").has_secret
    assert legacy.read_text(encoding="utf-8") == "encrypted:old-key"
    marker = json.loads((tmp_path / "workbench-chat-secret-migration.json").read_text())
    assert marker == {"identity": "GLM|https://open.bigmodel.cn", "status": "complete"}
    assert "old-key" not in str(marker)


@pytest.mark.parametrize("existing", [None, "new-key", ""])
def test_migration_uses_persisted_identity_without_overwriting_scoped_entry(store, tmp_path, fake_dpapi, existing):
    from lv_trans.workbench.model_settings import service_identity
    config = SettingsService(store).update("chat", 0, {"provider": "GPT", "base_url": "http://localhost:9999/v1"})
    identity = service_identity(config.fields)
    secrets = fake_dpapi.DpapiSecretStore(tmp_path)
    if existing is not None:
        secrets.save(identity, existing)
    legacy = tmp_path / "workbench-chat-secret.bin"
    legacy.write_text("encrypted:legacy", encoding="utf-8")
    service = SettingsService(store, secret_store=secrets)
    assert service.runtime_chat()[1] == ("legacy" if existing is None else existing)
    assert secrets.load("GLM|https://open.bigmodel.cn") is None
    assert legacy.read_text(encoding="utf-8") == "encrypted:legacy"


def test_failed_migration_retries_original_identity_after_switch_and_restart(store, tmp_path, fake_dpapi, monkeypatch):
    legacy = tmp_path / "workbench-chat-secret.bin"
    legacy.write_text("encrypted:old-key", encoding="utf-8")
    real_decrypt = fake_dpapi.unprotect_secret
    monkeypatch.setattr(fake_dpapi, "unprotect_secret", lambda _: (_ for _ in ()).throw(ValueError("temporary")))
    service = SettingsService(store, secret_store=fake_dpapi.DpapiSecretStore(tmp_path))
    service.update("chat", 0, {"provider": "GPT"})
    monkeypatch.setattr(fake_dpapi, "unprotect_secret", real_decrypt)
    restarted = SettingsService(store, secret_store=fake_dpapi.DpapiSecretStore(tmp_path))
    assert not restarted.get("chat").has_secret
    restarted.update("chat", 1, {"provider": "GLM"})
    assert restarted.runtime_chat()[1] == "old-key"
    assert legacy.exists()


def test_marker_failure_does_not_block_start_but_prevents_rebinding(store, tmp_path, fake_dpapi, monkeypatch):
    (tmp_path / "workbench-chat-secret.bin").write_text("encrypted:old-key", encoding="utf-8")
    secrets = fake_dpapi.DpapiSecretStore(tmp_path)
    real_write = secrets._write_marker
    monkeypatch.setattr(secrets, "_write_marker", lambda *args: (_ for _ in ()).throw(OSError("denied")))
    service = SettingsService(store, secret_store=secrets)
    assert not service.get("chat").has_secret
    with pytest.raises(WorkbenchError):
        service.update("chat", 0, {"provider": "GPT"})
    assert service.get("chat").revision == 0
    monkeypatch.setattr(secrets, "_write_marker", real_write)
    service.update("chat", 0, {"provider": "GPT"})
    assert not service.get("chat").has_secret
    assert secrets.load("GLM|https://open.bigmodel.cn") == "old-key"


def test_factory_uses_matching_configuration_and_key_on_every_run(store, fake_dpapi, monkeypatch):
    from lv_trans import desktop_client
    monkeypatch.setattr(desktop_client, "apply_known_model", lambda *a: pytest.fail("global secret store accessed"))
    monkeypatch.setattr(desktop_client, "get_secret_store", lambda: pytest.fail("global secret store accessed"))
    monkeypatch.setattr(fake_dpapi, "CompatibleChatClient", lambda settings, *, run_configuration: settings)
    service = SettingsService(store, secret_store=FakeSecretStore())
    factory = fake_dpapi.make_client_factory(settings_reader=lambda: service, secret_store=service._secret_store)
    service.set_secret("chat", "glm-key")
    from lv_trans.workbench.conversations import ConversationRepository
    conversation = ConversationRepository(store).create("factory")
    first_config = service.capture_run(conversation.id, [])
    service.update("chat", 0, {"provider": "DeepSeek"})
    service.set_secret("chat", "deepseek-key")
    second_config = service.capture_run(conversation.id, [])
    first = factory(first_config)
    second = factory(second_config)
    assert (first.provider, first.model, first.api_key) == ("GLM", "glm-5.3", "glm-key")
    assert (second.provider, second.model, second.base_url, second.api_key) == (
        "DeepSeek", "deepseek-v4-flash", "https://api.deepseek.com", "deepseek-key")


def test_secret_write_and_provider_change_are_serialized(store):
    import threading
    entered, release, switched = threading.Event(), threading.Event(), threading.Event()
    errors = []
    class BlockingSecrets(FakeSecretStore):
        def save(self, identity, value):
            entered.set()
            assert release.wait(5)
            super().save(identity, value)
    secrets = BlockingSecrets()
    service = SettingsService(store, secret_store=secrets)
    def writer():
        try:
            service.set_secret("chat", "old-key", 0)
        except Exception as error:
            errors.append(error)
    def switch():
        try:
            service.update("chat", 0, {"provider": "GPT"})
            switched.set()
        except Exception as error:
            errors.append(error)
    one, two = threading.Thread(target=writer), threading.Thread(target=switch)
    one.start()
    try:
        assert entered.wait(5)
        two.start()
        assert not switched.wait(.05)
    finally:
        release.set()
        one.join(5)
        if two.ident is not None:
            two.join(5)
    assert not errors
    assert switched.is_set()
    assert secrets.values == {"GLM|https://open.bigmodel.cn": "old-key"}
    assert not service.get("chat").has_secret
