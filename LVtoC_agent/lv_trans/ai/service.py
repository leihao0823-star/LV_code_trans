"""Shared AI client factory for pipeline stages (semantic + validation)."""

from __future__ import annotations

from .client import AiClient, AiConfig


def resolve_ai_client(
    client: AiClient | None = None,
    *,
    use_ai: bool | None = None,
) -> AiClient:
    """
    Return a configured AiClient.

    ``use_ai=False`` disables calls even when a config file exists.
    ``use_ai=None`` follows ``ai_config.json`` / ``LV_TRANS_AI_API_KEY``.
    """
    resolved = client or AiClient()
    if use_ai is False:
        resolved.config.enabled = False
    elif use_ai is True and resolved.config.api_key:
        resolved.config.enabled = True
    return resolved


def default_ai_config() -> AiConfig:
    """Load default config (glm-5.2 when using bundled glm example)."""
    return AiConfig.load()
