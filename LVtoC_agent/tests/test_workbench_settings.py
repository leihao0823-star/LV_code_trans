"""SettingsService 测试（设计 §7.2 末段、§12 settings 行）。

scope 分离、revision CAS、环境变量只读 provenance（值不返回）、secret
write-only 且 conversion capability=false 时如实失败。
"""

from __future__ import annotations

import pytest

from lv_trans.workbench.errors import WorkbenchError
from lv_trans.workbench.settings import SettingsService
from lv_trans.workbench.store import WorkbenchStore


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
    assert chat.fields == {}
    assert chat.capabilities == {"secret_write": False}

    updated = service.update("chat", 0, {"provider": "glm", "model": "glm-5.3"})
    assert updated.revision == 1
    assert updated.fields["provider"] == "glm"
    with pytest.raises(WorkbenchError) as exc_info:
        service.update("chat", 0, {"provider": "other"})
    assert exc_info.value.code.value == "stale_revision"
    assert service.get("chat").fields["provider"] == "glm"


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
    assert secrets.values["chat"] == "secret-value"
    service.clear_secret("chat")
    assert service.get("chat").has_secret is False
    assert secrets.cleared == ["chat"]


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
