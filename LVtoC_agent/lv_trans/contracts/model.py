"""Frozen non-secret execution profile and explicitly bound memory credentials."""
from __future__ import annotations

import math
import threading
from dataclasses import dataclass, fields
from typing import Any, Dict, Mapping
from urllib.parse import urlsplit

from ..agent.contracts import freeze, thaw
from ..llm.defaults import DEFAULT_MODEL_FIELDS


def credential_identity(provider: str, base_url: str) -> str:
    url = urlsplit(base_url)
    return "{}|{}://{}".format(provider, url.scheme, url.netloc)


@dataclass(frozen=True)
class FrozenModelProfile:
    provider: str = DEFAULT_MODEL_FIELDS["provider"]
    base_url: str = DEFAULT_MODEL_FIELDS["base_url"]
    model: str = DEFAULT_MODEL_FIELDS["model"]
    api_protocol: str = DEFAULT_MODEL_FIELDS["api_protocol"]
    timeout_seconds: int = DEFAULT_MODEL_FIELDS["timeout_seconds"]
    max_retries: int = DEFAULT_MODEL_FIELDS["max_retries"]
    temperature: float = DEFAULT_MODEL_FIELDS["temperature"]
    max_output_tokens: int = DEFAULT_MODEL_FIELDS["max_output_tokens"]
    max_output_chars: int = DEFAULT_MODEL_FIELDS["max_output_chars"]
    max_input_chars: int = DEFAULT_MODEL_FIELDS["max_input_chars"]
    thinking_enabled: bool = DEFAULT_MODEL_FIELDS["thinking_enabled"]
    show_thinking: bool = DEFAULT_MODEL_FIELDS["show_thinking"]
    agent_mode: str = DEFAULT_MODEL_FIELDS["agent_mode"]
    reasoning_effort: str = DEFAULT_MODEL_FIELDS["reasoning_effort"]
    system_prompt: str = DEFAULT_MODEL_FIELDS["system_prompt"]

    def __post_init__(self) -> None:
        for item in fields(self):
            object.__setattr__(self, item.name, freeze(getattr(self, item.name)))

    @classmethod
    def from_legacy_settings(cls, settings) -> "FrozenModelProfile":
        # Compatibility projection: do not apply new strict parser to old values.
        return cls(**{item.name: getattr(settings, item.name) for item in fields(cls)})

    @classmethod
    def from_chat_fields(cls, values: Mapping[str, Any], agent_mode: str = "auto") -> "FrozenModelProfile":
        captured = {name: values[name] for name in DEFAULT_MODEL_FIELDS if name in values}
        if "protocol" in values:
            captured["api_protocol"] = values["protocol"]
        captured["agent_mode"] = agent_mode
        return cls(**captured)

    @classmethod
    def from_dict(cls, values: Mapping[str, Any]) -> "FrozenModelProfile":
        names = set(DEFAULT_MODEL_FIELDS)
        if not isinstance(values, Mapping) or set(values) != names:
            raise ValueError("Model profile requires exactly the non-secret fields")
        for name in ("provider", "base_url", "model", "api_protocol", "agent_mode", "reasoning_effort", "system_prompt"):
            value = values[name]
            if not isinstance(value, str) or not value.strip() or "\x00" in value:
                raise ValueError("Invalid model profile string: " + name)
        for name in ("timeout_seconds", "max_output_tokens", "max_output_chars", "max_input_chars", "max_retries"):
            value = values[name]
            if type(value) is not int or value < (0 if name == "max_retries" else 1):
                raise ValueError("Invalid model profile integer: " + name)
        for name in ("thinking_enabled", "show_thinking"):
            if type(values[name]) is not bool:
                raise ValueError("Invalid model profile boolean: " + name)
        temperature = values["temperature"]
        if type(temperature) not in (int, float):
            raise ValueError("Invalid model profile temperature")
        try:
            finite = math.isfinite(temperature)
        except OverflowError:
            finite = False
        if not finite:
            raise ValueError("Invalid model profile temperature")
        if values["agent_mode"] not in ("manual", "edit", "plan", "auto") or values["api_protocol"] not in ("openai", "anthropic"):
            raise ValueError("Unknown model mode or protocol")
        from ..llm.contracts import EffortLevel
        EffortLevel(values["reasoning_effort"])
        url = urlsplit(values["base_url"])
        try:
            url.port
        except ValueError:
            raise ValueError("Invalid model endpoint") from None
        if (url.scheme not in ("http", "https") or not url.hostname or
                url.username is not None or url.password is not None or url.query or url.fragment or
                any(ord(char) <= 32 for char in values["base_url"]) or "\\" in values["base_url"]):
            raise ValueError("Invalid model endpoint")
        return cls(**dict(values))

    def to_dict(self) -> Dict[str, Any]:
        return {item.name: thaw(getattr(self, item.name)) for item in fields(self)}


class CredentialLease:
    """Execution memory only; close revokes this reference, not Python string copies."""
    __slots__ = ("_value", "_domain", "_provider", "_identity", "_lock")

    def __init__(self, value: str, *, domain: str, provider: str, service_identity: str) -> None:
        if not isinstance(value, str) or domain not in ("chat", "conversion"):
            raise ValueError("Invalid credential lease")
        if not isinstance(provider, str) or not provider or not isinstance(service_identity, str) or not service_identity:
            raise ValueError("Credential identity is required")
        self._value = value
        self._domain = domain
        self._provider = provider
        self._identity = service_identity
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return "CredentialLease(<execution-only>)"

    def reveal(self, *, domain: str, provider: str, service_identity: str) -> str:
        with self._lock:
            if self._value is None or (domain, provider, service_identity) != (self._domain, self._provider, self._identity):
                raise ValueError("Credential lease is closed or bound to another identity")
            return self._value

    def close(self) -> None:
        with self._lock:
            self._value = None
