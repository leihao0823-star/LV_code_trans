"""Authoritative, non-secret workbench chat configuration and catalog."""
from __future__ import annotations

from typing import Any, Dict, Optional
from urllib.parse import urlsplit, urlunsplit

from ..llm.defaults import (
    MODEL_PROVIDER_PRESETS, DEFAULT_MODEL_FIELDS, GLM_CODING_BASE_URL,
    _is_internal_forwarding_base_url,
)
from ..llm.contracts import KNOWN_MODELS, EffortLevel, ProviderType, resolve_model_descriptor
from .errors import WorkbenchError, WorkbenchErrorCode

PROTOCOLS = ("openai", "anthropic")
EFFORTS = tuple(item.value for item in EffortLevel)
PROVIDERS = {"glm": "GLM", "zhipu": "GLM", "bigmodel": "GLM", "智谱": "GLM",
             "gpt": "GPT", "openai": "GPT", "chatgpt": "GPT",
             "deepseek": "DeepSeek", "深度求索": "DeepSeek", "custom": "Custom"}


def invalid(field: str) -> None:
    raise WorkbenchError(WorkbenchErrorCode.invalid_argument,
                         "无效或矛盾的聊天配置字段：{}".format(field), details={"field": field})


def canonical_provider(value: Any) -> str:
    if not isinstance(value, str) or value.strip().lower() not in PROVIDERS:
        invalid("provider")
    return PROVIDERS[value.strip().lower()]


def default_fields(provider: str = "GLM") -> Dict[str, Any]:
    if provider == "Custom":
        return {"provider": provider, "model": "custom-model", "base_url": "http://127.0.0.1:11434/v1",
                "protocol": "openai", "reasoning_effort": "off", "thinking_enabled": False}
    preset = MODEL_PROVIDER_PRESETS[provider]
    return {"provider": provider, "model": resolve_model_descriptor(preset.default_model).wire_id,
            "base_url": preset.base_url, "protocol": DEFAULT_MODEL_FIELDS["api_protocol"],
            "reasoning_effort": DEFAULT_MODEL_FIELDS["reasoning_effort"],
            "thinking_enabled": DEFAULT_MODEL_FIELDS["thinking_enabled"]}


def normalize_url(provider: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        invalid("base_url")
    value = value.strip().rstrip("/")
    if any(ord(char) <= 32 for char in value) or "\\" in value or "?" in value or "#" in value:
        invalid("base_url")
    try:
        parsed = urlsplit(value)
        port = parsed.port
        host = parsed.hostname
        if parsed.scheme not in ("http", "https") or not host or parsed.username is not None or parsed.password is not None:
            invalid("base_url")
    except ValueError:
        invalid("base_url")
    if value.endswith("/chat/completions"):
        parsed = urlsplit(value[:-len("/chat/completions")].rstrip("/"))
    host = host.lower()
    authority = "[{}]".format(host) if ":" in host else host
    if port is not None and port != (443 if parsed.scheme == "https" else 80):
        authority += ":{}".format(port)
    normalized = urlunsplit((parsed.scheme, authority, parsed.path.rstrip("/"), "", ""))
    if provider == "Custom" or _is_internal_forwarding_base_url(normalized):
        return normalized
    allowed = [MODEL_PROVIDER_PRESETS[provider].base_url]
    if provider == "GLM":
        allowed.append(GLM_CODING_BASE_URL)
    if normalized not in allowed:
        invalid("base_url")
    return normalized


def canonical_fields(fields: Dict[str, Any], current: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Project partial records, or apply a patch with provider-switch semantics."""
    provider = canonical_provider(fields.get("provider", (current or {}).get("provider", "GLM")))
    result = default_fields(provider)
    if current:
        result.update(current)
        if provider != current["provider"]:
            if "base_url" not in fields and not _is_internal_forwarding_base_url(current["base_url"]):
                result["base_url"] = default_fields(provider)["base_url"]
            descriptor = resolve_model_descriptor(current["model"])
            if "model" not in fields and descriptor.provider != ProviderType.CUSTOM:
                result["model"] = default_fields(provider)["model"]
    result.update(fields)
    result["provider"] = provider
    model = result["model"]
    if not isinstance(model, str) or not model.strip() or len(model) > 256 or any(ord(c) < 32 for c in model):
        invalid("model")
    if provider == "DeepSeek" and model.strip().lower() == "deepseek-v4-flash":
        model = "deepseek-flash"
    descriptor = resolve_model_descriptor(model.strip())
    if provider != "Custom" and descriptor.provider != ProviderType.CUSTOM and descriptor.provider.value != provider.lower():
        invalid("model")
    result["model"] = model.strip() if provider == "Custom" else descriptor.wire_id
    result["base_url"] = normalize_url(provider, result["base_url"])
    if result["protocol"] not in PROTOCOLS:
        invalid("protocol")
    if result["reasoning_effort"] not in EFFORTS:
        invalid("reasoning_effort")
    if type(result["thinking_enabled"]) is not bool:
        invalid("thinking_enabled")
    return result


def service_identity(fields: Dict[str, Any]) -> str:
    canonical = canonical_fields(fields)
    url = urlsplit(canonical["base_url"])
    return "{}|{}://{}".format(canonical["provider"], url.scheme, url.netloc)


def chat_catalog() -> Dict[str, Any]:
    return {
        "providers": [{"name": name, "base_url": preset.base_url,
                       "default_model": default_fields(name)["model"], "protocols": list(PROTOCOLS)}
                      for name, preset in MODEL_PROVIDER_PRESETS.items()],
        "models": [{"display_name": model.display_name, "wire_id": model.wire_id,
                    "provider": canonical_provider(model.provider.value),
                    "supported_efforts": [effort.value for effort in model.supported_efforts],
                    "supports_thinking": model.supports_thinking, "supports_tools": model.supports_tools,
                    "capabilities_known": True}
                   for model in KNOWN_MODELS.values() if model.wire_id != "deepseek-v4-flash"],
        "protocols": list(PROTOCOLS), "reasoning_efforts": list(EFFORTS),
    }
