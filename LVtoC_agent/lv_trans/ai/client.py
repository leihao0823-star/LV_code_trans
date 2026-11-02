"""Lightweight OpenAI- and Anthropic-compatible AI client."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional


_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_RESPONSE_READ_CHUNK_BYTES = 64 * 1024


from lv_trans.llm.gateway import CompatibilityProfile, ModelGateway, ModelRequest
from lv_trans.llm.http_session import HttpSession
from lv_trans.llm.conversion_profile import ConversionExecution, ConversionProfile, _ResponseTooLargeError


def _read_response_bytes(response) -> bytearray:
    return HttpSession.read_bytes(response, limit=_MAX_RESPONSE_BYTES,
        chunk_size=_RESPONSE_READ_CHUNK_BYTES, overflow_error=_ResponseTooLargeError)


class _ConversionAiSourceAdapter:
    """Legacy source operations, resolved from this module at each old stage."""

    @staticmethod
    def candidates(path):
        pkg_root = Path(__file__).resolve().parents[2]
        return [path, Path("ai_config.json"), Path("config/ai_config.json"),
                pkg_root / "config" / "ai_config.json", pkg_root / "ai_config.json"]

    @staticmethod
    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def getenv(name, *default):
        return os.environ.get(name, *default)

    @staticmethod
    def env(name):
        return os.environ[name]


@dataclass
class AiConfig:
    """OpenAI-compatible endpoint settings; env vars override file for CI secrets."""

    enabled: bool = False          # master switch; also requires api_key
    base_url: str = "https://api.openai.com/v1"  # any /v1-compatible host
    api_key: str = ""              # prefer LV_TRANS_AI_API_KEY over committing keys
    model: str = "gpt-4o-mini"
    timeout_seconds: int = 60
    max_retries: int = 2           # reserved for callers; client itself is single-shot
    provider_hint: str = "openai"  # model vendor; not sent on the wire
    api_protocol: str = "openai"  # openai chat-completions or anthropic messages

    @classmethod
    def load(cls, path: Path | None = None) -> "AiConfig":
        """Resolve flat LV Agent or nested Claude-Code-style environment settings."""

        from ..configuration import ConfigurationService
        return ConfigurationService.load_conversion_ai(cls, path, adapter=_ConversionAiSourceAdapter())

class AiClient:
    """
    Minimal chat-completions client; no provider framework.

    Kept stdlib-only so semantic / golden LLM hooks work without extra deps.
    """

    def __init__(self, config: AiConfig | None = None):
        self.config = config or AiConfig.load()
        self.call_count = 0
        self.success_count = 0
        self.fail_count = 0
        self.gateway = ModelGateway()
        self._bound_profile = None
        self.legacy_override = type(self).chat is not AiClient.chat

    @property
    def execution_config(self):
        """Captured execution fields for wire/cache consumers; legacy clients use config."""
        profile = getattr(self, '_bound_profile', None)
        return profile if profile is not None else self.config

    @property
    def enabled(self) -> bool:
        """True only when both flag and key are set — avoids silent empty calls."""
        profile = getattr(self, '_bound_profile', None)
        return (profile.enabled if profile is not None else
                self.config.enabled and bool(self.config.api_key))

    def chat(self, system: str, user: str, *, max_tokens: int | None = None) -> str:
        """Send one request using the configured OpenAI or Anthropic wire protocol.

        ``max_tokens`` 覆盖输出上限；None 时 anthropic 用 4096、openai 不发送该字段
        （保持各 provider 默认行为）。codegen LLM 路径传 8192 以容纳完整函数。
        """

        from ..configuration import ConfigurationService
        reentry = _check_ai_reentry(self)
        profile = (reentry.execution_profile if reentry is not None else
                   self._bound_profile if self._bound_profile is not None else
                   ConfigurationService.capture_conversion_ai(self.config))
        if not profile.enabled:
            raise RuntimeError("AI client not enabled — configure a model service token")
        execution = ConversionExecution(profile, system, user, max_tokens,
            limit=_MAX_RESPONSE_BYTES, chunk_size=_RESPONSE_READ_CHUNK_BYTES)
        current_gateway = reentry.gateway if reentry is not None else self.gateway
        turn = current_gateway.open_turn(ModelRequest(CompatibilityProfile.CONVERSION_CHAT_V1, execution))
        self.call_count += 1
        try:
            for event in turn.events():
                pass
            content = turn.result().raw_value
            _check_ai_reentry(self)
            self.success_count += 1
            return content
        except (urllib.error.URLError, KeyError, json.JSONDecodeError, TimeoutError, _ResponseTooLargeError) as exc:
            self.fail_count += 1
            raise RuntimeError(f"AI call failed: {exc}") from exc
        except Exception:
            self.fail_count += 1
            raise

    def bind_runtime_profile(self, profile=None):
        """Capture once after application policy; direct legacy calls remain mutable."""
        from ..configuration import ConfigurationService
        self._bound_profile = (profile if profile is not None else
                               ConfigurationService.capture_conversion_ai(self.config))
        gateway = getattr(self, 'gateway', None)
        resources = gateway.owner_resources if isinstance(gateway, ModelGateway) else None
        self.gateway = ModelGateway(owner_resources=resources)

    def chat_json(self, system: str, user: str, *, max_tokens: int | None = None) -> dict:
        """Like chat(), but strip markdown fences models often wrap around JSON.

        空响应或非法 JSON 返回 {}（不抛）：AI 是增强而非必需，解析失败应让
        调用方回退到规则语义，而非崩溃整个转换。
        """
        text = self.chat(system, user, max_tokens=max_tokens)
        text = text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
        if not text.strip():
            return {}
        try:
            result = json.loads(text)
        except (ValueError, TypeError):
            return {}
        return result if isinstance(result, dict) else {}


import threading as _ai_threading
_AI_REENTRY_LOCAL = _ai_threading.local()


def _check_ai_reentry(current_client):
    policy = getattr(_AI_REENTRY_LOCAL, 'policy', None)
    if policy is not None:
        if current_client is not policy.client:
            raise ValueError('AI reentry used another client')
        policy.check(policy.runtime, policy.application, policy.semantic_fn)
    return policy


from ..common.native_snapshot import capture_native_namespace as _capture_ai_reentry
from copyreg import _slotnames as _ai_slotnames
_ai_slotnames(AiClient)
_AI_REENTRY_NATIVE = _capture_ai_reentry({
    "__name__": __name__, "AiClient": AiClient,
    "ConversionExecution": ConversionExecution, "ConversionProfile": ConversionProfile,
    "ModelGateway": ModelGateway, "ModelRequest": ModelRequest,
    "CompatibilityProfile": CompatibilityProfile,
    "_MAX_RESPONSE_BYTES": _MAX_RESPONSE_BYTES,
    "_RESPONSE_READ_CHUNK_BYTES": _RESPONSE_READ_CHUNK_BYTES,
    "_check_ai_reentry": _check_ai_reentry, "_AI_REENTRY_LOCAL": _AI_REENTRY_LOCAL,
})
_AI_REENTRY_NATIVE = (globals(),) + _AI_REENTRY_NATIVE[1:]
_AI_REENTRY_PROPERTIES = tuple((AiClient, name, getattr(AiClient, name).fget,
                                getattr(AiClient, name).fget.__code__)
                               for name in ('enabled', 'execution_config'))
