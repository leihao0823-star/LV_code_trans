"""Offline request-policy and shared-client isolation regressions."""

from dataclasses import FrozenInstanceError, asdict

import pytest

from lv_trans.ai.client import AiClient, AiConfig
from lv_trans.ai.service import resolve_ai_client, resolve_ai_runtime


@pytest.fixture(autouse=True)
def forbid_network_and_default_settings(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Unexpected network or settings access")

    monkeypatch.setattr("urllib.request.urlopen", forbidden)
    monkeypatch.setattr(AiConfig, "load", forbidden)


@pytest.mark.parametrize("requested", [False, None, True])
@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("credentials", [False, True])
def test_runtime_policy_matrix(requested, configured, credentials):
    config = AiConfig(enabled=configured, api_key="test-token" if credentials else "")
    shared = AiClient(config)
    before = asdict(config)

    runtime = resolve_ai_runtime(shared, use_ai=requested)

    expected = credentials and (configured if requested is None else requested)
    assert runtime.requested is requested
    assert runtime.available is credentials
    assert runtime.effective is expected
    assert runtime.client.enabled is expected
    assert runtime.client.config.enabled is expected
    assert runtime.client is not shared
    assert runtime.client.config is not config
    assert asdict(config) == before
    assert shared.call_count == 0
    with pytest.raises(FrozenInstanceError):
        runtime.effective = not expected
    if not expected:
        with pytest.raises(RuntimeError, match="not enabled"):
            runtime.client.chat("system", "user")
        assert runtime.client.call_count == 0


def test_disabled_request_does_not_poison_later_requests():
    shared = AiClient(AiConfig(enabled=True, api_key="test-token"))
    disabled = resolve_ai_runtime(shared, use_ai=False)
    default = resolve_ai_runtime(shared)
    enabled = resolve_ai_runtime(shared, use_ai=True)

    assert not disabled.effective
    assert default.effective
    assert enabled.effective
    assert shared.enabled
    disabled.client.config.api_key = ""
    disabled.client.call_count += 1
    assert shared.config.api_key == "test-token"
    assert default.client.config.api_key == "test-token"
    assert enabled.client.config.api_key == "test-token"
    assert shared.call_count == default.client.call_count == enabled.client.call_count == 0


def test_injected_subclass_behavior_is_preserved():
    class FakeClient(AiClient):
        def chat(self, system, user, *, max_tokens=None):
            self.call_count += 1
            return "fake response"

    shared = FakeClient(AiConfig(enabled=False, api_key="test-token"))
    runtime = resolve_ai_runtime(shared, use_ai=True)
    assert isinstance(runtime.client, FakeClient)
    assert runtime.client.chat("system", "user") == "fake response"
    assert runtime.client.call_count == 1
    assert shared.call_count == 0
    assert shared.config.enabled is False


@pytest.mark.parametrize("requested", [False, None, True])
def test_default_config_is_loaded_once_and_not_modified(monkeypatch, requested):
    config = AiConfig(enabled=True, api_key="test-token")
    loads = []

    def load():
        loads.append(True)
        return config

    monkeypatch.setattr(AiConfig, "load", load)
    runtime = resolve_ai_runtime(use_ai=requested)
    assert loads == [True]
    assert runtime.client.config is not config
    assert config.enabled is True
    assert runtime.effective is (requested is not False)


def test_compatibility_wrapper_returns_request_local_disabled_client():
    shared = AiClient(AiConfig(enabled=True, api_key="test-token"))
    resolved = resolve_ai_client(shared, use_ai=False)
    assert isinstance(resolved, AiClient)
    assert resolved is not shared
    assert not resolved.enabled
    assert shared.enabled
    with pytest.raises(RuntimeError, match="not enabled"):
        resolved.chat_json("system", "user")
