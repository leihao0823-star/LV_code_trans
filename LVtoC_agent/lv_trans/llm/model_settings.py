"""Chat settings and presets without a desktop-client dependency."""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

import ipaddress
from lv_trans.desktop.action_policy import AgentMode
from lv_trans.desktop_secrets import protect_secret, unprotect_secret
from lv_trans.llm.contracts import EffortLevel, ProviderType, resolve_model_descriptor
from lv_trans.llm.secrets import get_secret_store


from lv_trans.llm.defaults import (
    DEFAULT_SYSTEM_PROMPT, GLM_PAAS_BASE_URL, GLM_CODING_BASE_URL,
    MODEL_PROVIDER_PRESETS, ModelProviderPreset, normalize_model_provider,
    model_provider_preset, _strip_chat_completions_suffix,
    _is_internal_forwarding_base_url, canonical_provider_base_url,
)
from lv_trans.contracts.model import FrozenModelProfile


class _LegacyChatSourceAdapter:
    """Resolve each existing module-global helper at its original call stage."""

    @staticmethod
    def path(directory):
        return (Path(directory) if directory is not None else app_data_dir()) / "settings.json"

    @staticmethod
    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def preset(provider, base_url):
        return model_provider_preset(provider, base_url)

    @staticmethod
    def canonical_url(provider, base_url):
        return canonical_provider_base_url(provider, base_url)

    @staticmethod
    def unprotect(value):
        return unprotect_secret(value)

    @staticmethod
    def secret_store():
        return get_secret_store()

    @staticmethod
    def parse_mode(value):
        return AgentMode.parse(value).value

    @staticmethod
    def parse_effort(value):
        return EffortLevel.parse(value).value


def display_model_name(model_name: str, provider: str = "") -> str:
    """Return a friendly known-model label while preserving custom names."""

    descriptor = resolve_model_descriptor(model_name, provider.lower())
    return descriptor.display_name


def apply_known_model(settings: "ModelSettings", model_name: str, *, secret_store=None) -> "ModelSettings":
    """Atomically switch endpoint, wire model, and provider-specific API key."""

    descriptor = resolve_model_descriptor(model_name, settings.provider.lower())
    provider_names = {
        ProviderType.GLM: "GLM",
        ProviderType.DEEPSEEK: "DeepSeek",
        ProviderType.GPT: "GPT",
    }
    provider_name = provider_names.get(descriptor.provider)
    if provider_name is None:
        raise ValueError("未知内置模型：{}".format(model_name))
    preset = model_provider_preset(provider_name)
    # 内网转发地址（私网 IP / localhost）必须保留：直接写 preset.base_url 会把
    # 三方代理端点悄悄改回官方地址，代理签发的 key 打到官方端点即 401。
    # 其余地址（含旧提供商官方端点——URL 检测会把 bigmodel.cn 判回 GLM）一律
    # 跟随新预设，保证切换提供商时端点同步切换。
    old_url = (settings.base_url or "").strip()
    if _is_internal_forwarding_base_url(old_url):
        final_base_url = _strip_chat_completions_suffix(old_url)
    elif preset.name == "GLM" and "coding/paas" in old_url.lower():
        final_base_url = GLM_CODING_BASE_URL
    else:
        final_base_url = preset.base_url
    same_provider = normalize_model_provider(
        settings.provider,
        settings.base_url,
    ) == preset.name
    api_key = settings.api_key if same_provider else ""
    if not api_key and secret_store is not None:
        try:
            api_key = secret_store.get_api_key(
                preset.name,
                final_base_url,
            )
        except Exception:
            api_key = ""
    settings.provider = preset.name
    settings.base_url = final_base_url
    settings.model = descriptor.wire_id
    settings.api_key = api_key
    return settings


def app_data_dir() -> Path:
    """Return a per-user writable directory without touching the repository."""
    root = os.environ.get("APPDATA")
    base = Path(root) if root else Path.home() / ".lv_agent"
    return base / "LVAgent"


@dataclass
class ModelSettings:
    """Runtime model settings with a Windows-DPAPI-protected local API key."""

    provider: str = FrozenModelProfile.provider
    base_url: str = FrozenModelProfile.base_url
    model: str = FrozenModelProfile.model
    api_key: str = ""
    api_protocol: str = FrozenModelProfile.api_protocol
    timeout_seconds: int = FrozenModelProfile.timeout_seconds
    max_retries: int = FrozenModelProfile.max_retries  # 重试次数；针对路由转接服务的瞬时连接重置（WinError 10054）
    temperature: float = FrozenModelProfile.temperature
    # GLM 系模型输出上限 128K，4096 会让长回答反复 finish_reason=length；
    # 32K 单轮约两万汉字，兼顾 300s 流式超时，不直接顶满模型上限。
    max_output_tokens: int = FrozenModelProfile.max_output_tokens
    max_output_chars: int = FrozenModelProfile.max_output_chars
    max_input_chars: int = FrozenModelProfile.max_input_chars
    thinking_enabled: bool = FrozenModelProfile.thinking_enabled
    show_thinking: bool = FrozenModelProfile.show_thinking
    agent_mode: str = FrozenModelProfile.agent_mode
    reasoning_effort: str = FrozenModelProfile.reasoning_effort
    system_prompt: str = FrozenModelProfile.system_prompt

    @classmethod
    def load(cls, *, directory=None, secret_store=None) -> "ModelSettings":
        """Load desktop preferences from settings.json (single source of truth).

        The desktop app reads exclusively from %APPDATA%/LVAgent/settings.json.
        The project-level ai_config.json / AiConfig is intentionally NOT consulted
        here — it serves a separate concern (CLI/semantic codegen via AiClient)
        and mixing the two caused field-mismatch 401s (e.g. an internal forwarder
        URL leaking into the api_key field). When settings.json is absent, the
        dataclass defaults provide a safe GLM baseline and the user configures
        the connection via the desktop UI.
        """
        from ..configuration import ConfigurationService
        return ConfigurationService.load_chat(
            cls, directory=directory, secret_store=secret_store, adapter=_LegacyChatSourceAdapter(),
        )

    def save_local(self, *, directory=None, secret_store=None) -> Path:
        """Persist preferences and a current-user DPAPI-encrypted API key."""

        path = (Path(directory) if directory is not None else app_data_dir()) / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.agent_mode = AgentMode.parse(self.agent_mode).value
        self.reasoning_effort = EffortLevel.parse(
            self.reasoning_effort
        ).value
        data = asdict(self)
        preset = model_provider_preset(self.provider, self.base_url)
        data["provider"] = preset.name
        data["base_url"] = canonical_provider_base_url(preset.name, self.base_url)
        data.pop("api_key", None)
        if self.api_key:
            data["api_key_encrypted"] = protect_secret(self.api_key)
            try:
                store = secret_store if secret_store is not None else get_secret_store()
                store.set_api_key(self.provider, self.api_key, self.base_url)
            except Exception:
                pass
        text = json.dumps(data, ensure_ascii=False, indent=2)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
        return path

    def save_non_secret(self) -> Path:
        """Backward-compatible alias for the desktop settings writer."""

        return self.save_local()
