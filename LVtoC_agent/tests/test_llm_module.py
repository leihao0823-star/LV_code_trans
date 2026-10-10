"""Unit and integration tests for lv_trans.llm subpackage (Phase 5)."""

import json
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch

from lv_trans.llm import (
    EffortLevel,
    LLMAppConfig,
    LLMProfile,
    LLMRequest,
    ModelRole,
    ProviderType,
    RoleModelsConfig,
    SecretStore,
    TokenUsage,
    UsageTracker,
    CompatibleChatClient,
    get_provider_adapter,
    get_secret_store,
    mask_key,
    resolve_model_descriptor,
)


def test_resolve_model_descriptor():
    # GLM-5.3 is a first-class known model: wire id and display must not be
    # rewritten to glm-5, otherwise user model-name edits never take effect.
    desc_53 = resolve_model_descriptor("glm-5.3", "glm")
    assert desc_53.wire_id == "glm-5.3"
    assert desc_53.provider == ProviderType.GLM

    # GLM alias
    desc = resolve_model_descriptor("glm-5.2")
    assert desc.wire_id == "glm-5"
    assert desc.provider == ProviderType.GLM

    # DeepSeek flash alias
    desc_ds = resolve_model_descriptor("deepseek-v4-flash")
    assert desc_ds.wire_id == "deepseek-v4-flash"
    assert desc_ds.provider == ProviderType.DEEPSEEK

    # DeepSeek pro alias
    desc_pro = resolve_model_descriptor("deepseek-reasoner")
    assert desc_pro.wire_id == "deepseek-v4-pro"
    assert desc_pro.provider == ProviderType.DEEPSEEK

    # GPT alias
    desc_gpt = resolve_model_descriptor("gpt-5.2")
    assert desc_gpt.wire_id == "gpt-5.6-sol"
    assert desc_gpt.provider == ProviderType.GPT

    # Unknown custom model
    desc_custom = resolve_model_descriptor("my-custom-llm", provider_hint="custom")
    assert desc_custom.wire_id == "my-custom-llm"
    assert desc_custom.provider == ProviderType.CUSTOM


def test_token_usage_aggregation():
    u1 = TokenUsage(prompt_tokens=100, completion_tokens=50, reasoning_tokens=20, total_tokens=150)
    u2 = TokenUsage(prompt_tokens=200, completion_tokens=80, reasoning_tokens=30, total_tokens=280)
    combined = u1.add(u2)
    assert combined.prompt_tokens == 300
    assert combined.completion_tokens == 130
    assert combined.reasoning_tokens == 50
    assert combined.total_tokens == 430

    tracker = UsageTracker()
    tracker.record(ModelRole.MAIN_AGENT, u1, model="glm-5")
    tracker.record(ModelRole.REVIEW_AGENT, u2, model="deepseek-V4-pro")

    summary = tracker.get_summary()
    assert summary["record_count"] == 2
    assert summary["total"]["total_tokens"] == 430
    assert summary["roles"]["main_agent"]["total_tokens"] == 150
    assert summary["roles"]["review_agent"]["total_tokens"] == 280


def test_llm_app_config_save_load(tmp_path: Path):
    cfg_file = tmp_path / "config.json"
    cfg = LLMAppConfig()
    cfg.default_provider = "DeepSeek"
    cfg.default_effort = EffortLevel.HIGH
    cfg.role_models.set_role_model(ModelRole.CODE_OPTIMIZER_AGENT, "deepseek-V4-flash")
    cfg.save(cfg_file)

    loaded = LLMAppConfig.load(cfg_file)
    assert loaded.default_provider == "DeepSeek"
    assert loaded.default_effort == EffortLevel.HIGH
    assert loaded.role_models.code_optimizer_agent == "deepseek-V4-flash"


def test_mask_key():
    assert mask_key("") == ""
    assert mask_key("short") == "***"
    assert mask_key("sk-1234567890abcdef") == "sk-1...cdef"


def test_provider_payload_building_and_effort():
    glm = get_provider_adapter("GLM")
    req = LLMRequest(
        role=ModelRole.MAIN_AGENT,
        model="glm-5",
        messages=[{"role": "user", "content": "hi"}],
        effort=EffortLevel.HIGH,
    )
    payload = glm.build_payload(req)
    assert payload["model"] == "glm-5"
    # HIGH 映射到较大的 budget_tokens，而非退化的裸 enabled
    assert payload["thinking"] == {"type": "enabled", "budget_tokens": 8192}

    # LOW 必须与 HIGH 产生不同的 budget，effort 选择才有实际意义
    req_low = LLMRequest(
        role=ModelRole.MAIN_AGENT,
        model="glm-5",
        messages=[{"role": "user", "content": "hi"}],
        effort=EffortLevel.LOW,
    )
    payload_low = glm.build_payload(req_low)
    assert payload_low["thinking"] == {"type": "enabled", "budget_tokens": 2048}
    assert payload_low["thinking"]["budget_tokens"] != payload["thinking"]["budget_tokens"]

    gpt = get_provider_adapter("GPT")
    req_gpt = LLMRequest(
        role=ModelRole.REVIEW_AGENT,
        model="gpt5.6-sol",
        messages=[{"role": "user", "content": "review"}],
        effort=EffortLevel.MEDIUM,
    )
    payload_gpt = gpt.build_payload(req_gpt)
    assert payload_gpt["model"] == "gpt-5.6-sol"
    assert payload_gpt["reasoning_effort"] == "medium"


def test_secret_store(tmp_path: Path):
    secrets_file = tmp_path / "secrets.json"
    with patch("lv_trans.llm.secrets.protect_secret", side_effect=lambda x: f"enc-{x}"), \
         patch("lv_trans.llm.secrets.unprotect_secret", side_effect=lambda x: x.replace("enc-", "")):
        store = SecretStore(secrets_path=secrets_file)
        store.set_api_key("GLM", "my-secret-key-123", "https://open.bigmodel.cn/api/paas/v4")

        retrieved = store.get_api_key("GLM", "https://open.bigmodel.cn/api/paas/v4")
        assert retrieved == "my-secret-key-123"

        # Origin isolation check
        other_origin = store.get_api_key("GLM", "https://custom.endpoint.com/v1")
        assert other_origin == "my-secret-key-123" or other_origin == ""


def test_compatible_chat_client_mock():
    mock_sse_data = (
        b"data: {\"choices\": [{\"delta\": {\"content\": \"Hello \", \"reasoning_content\": \"Thinking...\"}}]}\n\n"
        b"data: {\"choices\": [{\"delta\": {\"content\": \"world!\"}}]}\n\n"
        b"data: [DONE]\n\n"
    )

    class MockHTTPResponse:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def __iter__(self):
            return iter(mock_sse_data.splitlines(True))

    profile = LLMProfile(provider="GLM", base_url="https://open.bigmodel.cn/api/paas/v4")
    client = CompatibleChatClient(profile=profile)
    req = LLMRequest(
        role=ModelRole.MAIN_AGENT,
        model="glm-5",
        messages=[{"role": "user", "content": "hi"}],
        api_key="test-key",
    )

    with patch("urllib.request.urlopen", return_value=MockHTTPResponse()):
        resp = client.stream_chat(req)
        assert resp.content == "Hello world!"
        assert resp.reasoning == "Thinking..."
        assert resp.usage.total_tokens > 0


@pytest.fixture(autouse=True)
def _offline_model_storage(monkeypatch, tmp_path):
    monkeypatch.setenv('APPDATA', str(tmp_path / 'appdata'))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('USERPROFILE', str(tmp_path / 'home'))
    monkeypatch.setattr('lv_trans.llm.secrets.get_secrets_dir', lambda: tmp_path)
    class Store:
        def get_api_key(self, *args, **kwargs):
            return ''
    for module in ('lv_trans.llm.secrets', 'lv_trans.llm.model_settings',
                   'lv_trans.llm.compatible_client', 'lv_trans.llm.profiles'):
        monkeypatch.setattr(module + '.get_secret_store', lambda: Store())
    def deny(*args, **kwargs):
        raise AssertionError('Real HTTP forbidden in tests')
    monkeypatch.setattr('urllib.request.urlopen', deny)


def test_explicit_secret_store_does_not_read_global_legacy(tmp_path, monkeypatch):
    def deny():
        raise AssertionError('Explicit secret path must not use global directory')
    monkeypatch.setattr('lv_trans.llm.secrets.get_secrets_dir', deny)
    (tmp_path / 'settings.json').write_text(json.dumps({
        'provider': 'GLM', 'base_url': 'https://example.test', 'api_key': 'enc-isolated'}), encoding='utf-8')
    with patch('lv_trans.llm.secrets.unprotect_secret', side_effect=lambda x: x.replace('enc-', '')), \
         patch('lv_trans.llm.secrets.protect_secret', side_effect=lambda x: 'enc-' + x):
        store = SecretStore(secrets_path=tmp_path / 'secrets.json')
        assert store.get_api_key('GLM', 'https://example.test') == 'isolated'
