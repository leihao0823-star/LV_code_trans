# Domain split from test_desktop_agent.py; original test bodies and final helper bindings retained.
from __future__ import annotations

import sys

from pathlib import Path

from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.batch.orchestrator import BatchResult

from lv_trans.bridge import labview_bitness

from lv_trans.bridge.client import (
    BlockingDialogError,
    OperationCanceledError,
    run_vi_async_with_polling,
    run_vi_with_timeout,
)

from lv_trans.common.exceptions import (
    ComDisconnectedError,
    ComTimeoutError,
    ExtractError,
    ExtractErrorCode,
)

from lv_trans.common.logger import set_log_file

from lv_trans.desktop_client import (
    CompatibleChatClient,
    MODEL_PROVIDER_PRESETS,
    ModelSettings,
    approval_candidate_vi_paths,
    assistant_message_from_payload,
    compact_messages,
    content_from_payload,
    fallback_conversion_target,
    labview_instability_reason,
    model_provider_preset,
    normalize_anthropic_endpoint,
    normalize_chat_endpoint,
    normalize_model_provider,
    persisted_tool_memory,
    remembered_subvi_paths,
    recently_operated_folder_paths,
    recently_operated_vi_paths,
    requests_complete_vi_analysis,
    tool_calls_from_message,
    upsert_persisted_tool_memory,
)

from lv_trans.desktop_client import (
    _CONTINUATION_TAIL_CHARS,
    _SECTION_STUB_HEADER,
    _collect_artifact_paths,
    _continuation_bridge_message,
    _fit_messages_to_budget,
    _is_refetchable_section,
    agent_may_analyze_discovered_subvis,
    agent_may_self_read,
    pending_subvi_reads,
)

from lv_trans.desktop_client import announces_pending_tool_work

from lv_trans.desktop_client import vi_access_instruction

from lv_trans.desktop_runtime import (
    desktop_runtime_problem,
    missing_desktop_modules,
)

from lv_trans.desktop_tools import (
    DesktopToolRegistry,
    discover_existing_subvi_paths,
    extract_vi_folder_paths,
    extract_vi_paths,
    requested_conversion_target,
    tool_result_text,
)

from lv_trans.desktop_tools import (
    VI_PERMISSION_ASK,
    VI_PERMISSION_AUTO,
    VI_PERMISSION_FULL,
    DesktopToolRegistry,
)

from lv_trans.desktop_tools import (
    VI_PERMISSION_AUTO,
    DesktopToolRegistry,
    _compact_model_value,
    build_pseudocode_outline,
    tool_result_text,
)

from lv_trans.desktop_tools import DesktopToolRegistry, VI_PERMISSION_AUTO

from lv_trans.desktop_tools import discover_existing_subvi_paths

from tempfile import TemporaryDirectory

from types import SimpleNamespace

from unittest.mock import patch

import json

import os

import pytest

import struct

import threading

import time

def test_normalize_chat_endpoint_accepts_glm_root_and_complete_url():
    assert normalize_chat_endpoint("https://open.bigmodel.cn/api/paas/v4") == (
        "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    )
    complete = "https://example.test/v1/chat/completions"
    assert normalize_chat_endpoint(complete) == complete

def test_model_provider_presets_use_canonical_official_endpoints():
    assert tuple(MODEL_PROVIDER_PRESETS) == ("GLM", "GPT", "DeepSeek")
    assert model_provider_preset("GLM").base_url == (
        "https://open.bigmodel.cn/api/paas/v4"
    )
    assert model_provider_preset("OpenAI").base_url == "https://api.openai.com/v1"
    assert model_provider_preset("DeepSeek").base_url == "https://api.deepseek.com"
    assert model_provider_preset("DeepSeek").default_model == "deepseek-v4-flash"
    assert normalize_model_provider(
        "通用兼容",
        "https://api.openai.com/v1",
    ) == "GPT"

def test_glm_coding_plan_endpoint_is_preserved():
    from lv_trans.desktop_client import canonical_provider_base_url

    coding = "https://open.bigmodel.cn/api/coding/paas/v4/chat/completions"
    assert canonical_provider_base_url("GLM", coding) == (
        "https://open.bigmodel.cn/api/coding/paas/v4"
    )
    assert canonical_provider_base_url(
        "GLM",
        "https://open.bigmodel.cn/api/paas/v4",
    ) == "https://open.bigmodel.cn/api/paas/v4"
    assert canonical_provider_base_url(
        "GLM",
        "https://user-controlled.invalid/v1",
    ) == "https://open.bigmodel.cn/api/paas/v4"

def test_internal_forwarding_endpoint_is_preserved():
    from lv_trans.desktop_client import canonical_provider_base_url

    internal = "http://192.168.20.3:7000/chat/completions"
    assert canonical_provider_base_url("GLM", internal) == "http://192.168.20.3:7000"
    assert canonical_provider_base_url("GPT", "http://localhost:7000/") == (
        "http://localhost:7000"
    )
    assert canonical_provider_base_url(
        "GLM", "https://user-controlled.invalid/v1"
    ) == "https://open.bigmodel.cn/api/paas/v4"

def test_nested_anthropic_env_config_selects_messages_protocol():
    from lv_trans.ai.client import AiConfig

    with TemporaryDirectory() as folder, patch.dict("os.environ", {}, clear=True):
        path = Path(folder) / "ai_config.json"
        path.write_text(
            json.dumps(
                {
                    "env": {
                        "ANTHROPIC_AUTH_TOKEN": "gateway-token",
                        "ANTHROPIC_BASE_URL": "http://192.168.20.3:7000",
                        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.2",
                        "ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-5.2",
                        "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-5.2",
                        "ANTHROPIC_MODEL": "glm-5.2",
                        "ANTHROPIC_REASONING_MODEL": "glm-5.2",
                    }
                }
            ),
            encoding="utf-8",
        )
        loaded = AiConfig.load(path)

    assert loaded.enabled is True
    assert loaded.provider_hint == "glm"
    assert loaded.api_protocol == "anthropic"
    assert loaded.base_url == "http://192.168.20.3:7000"
    assert loaded.model == "glm-5.2"
    assert loaded.api_key == "gateway-token"
    assert normalize_anthropic_endpoint(loaded.base_url) == (
        "http://192.168.20.3:7000/v1/messages"
    )

def test_model_settings_load_keeps_internal_forwarder_from_settings():
    from lv_trans.desktop_client import ModelSettings, protect_secret

    with TemporaryDirectory() as folder:
        settings_path = Path(folder) / "settings.json"
        settings_path.write_text(
            json.dumps(
                {
                    "provider": "GLM",
                    "base_url": "http://192.168.20.3:7000",
                    "model": "glm-5.2",
                    "api_key_encrypted": protect_secret("internal-key"),
                }
            ),
            encoding="utf-8",
        )
        with patch(
            "lv_trans.desktop_client.app_data_dir",
            return_value=Path(folder),
        ):
            loaded = ModelSettings.load()

    assert loaded.provider == "GLM"
    assert loaded.base_url == "http://192.168.20.3:7000"
    assert normalize_chat_endpoint(loaded.base_url) == (
        "http://192.168.20.3:7000/chat/completions"
    )
    assert loaded.api_key == "internal-key"

def test_model_settings_load_keeps_coding_endpoint_from_settings():
    from lv_trans.desktop_client import ModelSettings, protect_secret

    with TemporaryDirectory() as folder:
        settings_path = Path(folder) / "settings.json"
        settings_path.write_text(
            json.dumps(
                {
                    "provider": "GLM",
                    "base_url": "https://open.bigmodel.cn/api/coding/paas/v4/chat/completions",
                    "model": "glm-5.2",
                    "api_key_encrypted": protect_secret("coding-key"),
                }
            ),
            encoding="utf-8",
        )
        with patch(
            "lv_trans.desktop_client.app_data_dir",
            return_value=Path(folder),
        ):
            loaded = ModelSettings.load()

    assert loaded.base_url == "https://open.bigmodel.cn/api/coding/paas/v4"
    assert loaded.api_key == "coding-key"

def test_desktop_settings_ignore_stored_user_defined_service_address():
    with TemporaryDirectory() as folder:
        settings = ModelSettings(
            provider="DeepSeek",
            base_url="https://user-controlled.invalid/v1",
            model="deepseek-v4-pro",
        )
        with patch(
            "lv_trans.desktop_client.app_data_dir",
            return_value=Path(folder),
        ):
            path = settings.save_local()
            loaded = ModelSettings.load()

        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["base_url"] == "https://api.deepseek.com"
        assert loaded.provider == "DeepSeek"
        assert loaded.base_url == "https://api.deepseek.com"
        assert loaded.model == "deepseek-v4-pro"

dg = pytest.importorskip(
    "lv_trans.bridge.dialog_guard",
    reason="dialog_guard uses ctypes.windll (Windows only)",
)

@pytest.fixture(autouse=True)
def _isolate_model_io(monkeypatch, tmp_path):
    """No test may use user settings, credentials, or a real model endpoint."""
    class Store:
        def get_api_key(self, *args, **kwargs):
            return ''
        def set_api_key(self, *args, **kwargs):
            pass
    for module in ('lv_trans.llm.secrets', 'lv_trans.llm.model_settings',
                   'lv_trans.desktop_client'):
        monkeypatch.setattr(module + '.get_secret_store', lambda: Store())
    for module in ('lv_trans.llm.model_settings', 'lv_trans.desktop_client'):
        monkeypatch.setattr(module + '.app_data_dir', lambda: tmp_path / 'settings')
    def deny_network(*args, **kwargs):
        raise AssertionError('Real network access forbidden in offline tests')
    monkeypatch.setattr('urllib.request.urlopen', deny_network)

pytestmark = pytest.mark.integration
