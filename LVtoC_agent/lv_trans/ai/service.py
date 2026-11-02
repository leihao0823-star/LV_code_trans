"""Shared AI client factory for pipeline stages (semantic + validation)."""

from __future__ import annotations

from copy import copy
from dataclasses import dataclass

from .client import AiClient, AiConfig


@dataclass(frozen=True)
class AiRuntime:
    """One request's policy snapshot, separate from credential availability."""

    requested: bool | None
    available: bool
    effective: bool
    client: AiClient


def resolve_ai_runtime(
    client: AiClient | None = None,
    *,
    use_ai: bool | None = None,
) -> AiRuntime:
    """Resolve policy without modifying the caller's client or configuration.

    False always disables calls; None follows conversion-side configuration;
    True requests enabling only when credentials are available. Copy the client
    rather than reconstructing it so injected subclasses retain their behavior.
    The client remains mutable for request-local call accounting.
    """
    resolved = copy(client) if client is not None else AiClient()
    execution_context = (resolved.gateway.execution_context if isinstance(resolved, AiClient)
                         and hasattr(resolved, 'gateway') else None)
    resolved.config = copy(resolved.config)
    captured = getattr(resolved, '_bound_profile', None) if isinstance(resolved, AiClient) else None
    if captured is not None:
        captured.apply_view(resolved.config)
    available = bool(resolved.config.api_key)
    requested_enabled = resolved.config.enabled if use_ai is None else use_ai
    effective = bool(requested_enabled and available)
    from ..configuration import ConfigurationService
    ConfigurationService.apply_conversion_policy(resolved.config, effective, profile=captured)
    if isinstance(resolved, AiClient):
        resolved.bind_runtime_profile(captured.with_enabled(effective) if captured is not None else None)
        if execution_context is not None:
            resolved.gateway.bind_execution_context(execution_context)
    return AiRuntime(
        requested=use_ai,
        available=available,
        effective=effective,
        client=resolved,
    )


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
    return resolve_ai_runtime(client, use_ai=use_ai).client


def default_ai_config() -> AiConfig:
    """Load default config (glm-5.2 when using bundled glm example)."""
    return AiConfig.load()
