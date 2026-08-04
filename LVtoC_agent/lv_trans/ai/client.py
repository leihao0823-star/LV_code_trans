"""Lightweight OpenAI- and Anthropic-compatible AI client."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional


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

        pkg_root = Path(__file__).resolve().parents[2]
        candidates = [
            path,
            Path("ai_config.json"),
            Path("config/ai_config.json"),
            pkg_root / "config" / "ai_config.json",
            pkg_root / "ai_config.json",
        ]
        for candidate in candidates:
            if not candidate or not candidate.exists():
                continue
            data = json.loads(candidate.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("ai_config.json 顶层必须是 JSON 对象")
            flat = {
                key: value
                for key, value in data.items()
                if key in cls.__dataclass_fields__
            }
            cfg = cls(**flat)
            nested = data.get("env")
            nested_env = nested if isinstance(nested, dict) else {}
            nested_token = str(nested_env.get("ANTHROPIC_AUTH_TOKEN") or "")
            nested_base = str(nested_env.get("ANTHROPIC_BASE_URL") or "")
            nested_model = str(
                nested_env.get("ANTHROPIC_MODEL")
                or nested_env.get("ANTHROPIC_DEFAULT_SONNET_MODEL")
                or ""
            )
            if nested_token or nested_base or nested_model:
                cfg.api_protocol = "anthropic"
                cfg.api_key = nested_token or cfg.api_key
                cfg.base_url = nested_base or cfg.base_url
                cfg.model = nested_model or cfg.model
                cfg.provider_hint = (
                    "glm" if cfg.model.strip().lower().startswith("glm") else "anthropic"
                )
                if "enabled" not in data:
                    cfg.enabled = bool(cfg.api_key)

            anthropic_token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
            anthropic_base = os.environ.get("ANTHROPIC_BASE_URL", "")
            anthropic_model = os.environ.get("ANTHROPIC_MODEL", "")
            if anthropic_token or anthropic_base or anthropic_model:
                cfg.api_protocol = "anthropic"
                cfg.api_key = anthropic_token or cfg.api_key
                cfg.base_url = anthropic_base or cfg.base_url
                cfg.model = anthropic_model or cfg.model
                cfg.provider_hint = (
                    "glm" if cfg.model.strip().lower().startswith("glm") else "anthropic"
                )
                cfg.enabled = bool(cfg.api_key)

            if os.environ.get("LV_TRANS_AI_API_KEY"):
                cfg.api_key = os.environ["LV_TRANS_AI_API_KEY"]
                cfg.enabled = True
            if os.environ.get("LV_TRANS_AI_BASE_URL"):
                cfg.base_url = os.environ["LV_TRANS_AI_BASE_URL"]
            if os.environ.get("LV_TRANS_AI_MODEL"):
                cfg.model = os.environ["LV_TRANS_AI_MODEL"]
            if os.environ.get("LV_TRANS_AI_PROTOCOL"):
                cfg.api_protocol = os.environ["LV_TRANS_AI_PROTOCOL"].strip().lower()
            return cfg

        anthropic_token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
        if anthropic_token or os.environ.get("ANTHROPIC_BASE_URL"):
            model = os.environ.get("ANTHROPIC_MODEL", "glm-5.2")
            return cls(
                enabled=bool(anthropic_token),
                api_key=anthropic_token,
                base_url=os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
                model=model,
                provider_hint="glm" if model.lower().startswith("glm") else "anthropic",
                api_protocol="anthropic",
            )
        api_key = os.environ.get("LV_TRANS_AI_API_KEY", "")
        return cls(enabled=bool(api_key), api_key=api_key)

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

    @property
    def enabled(self) -> bool:
        """True only when both flag and key are set — avoids silent empty calls."""
        return self.config.enabled and bool(self.config.api_key)

    def chat(self, system: str, user: str, *, max_tokens: int | None = None) -> str:
        """Send one request using the configured OpenAI or Anthropic wire protocol.

        ``max_tokens`` 覆盖输出上限；None 时 anthropic 用 4096、openai 不发送该字段
        （保持各 provider 默认行为）。codegen LLM 路径传 8192 以容纳完整函数。
        """

        if not self.enabled:
            raise RuntimeError("AI client not enabled — configure a model service token")
        anthropic = self.config.api_protocol.strip().lower() == "anthropic"
        if anthropic:
            root = self.config.base_url.strip().rstrip("/")
            url = root if root.endswith("/v1/messages") else (
                root + "/messages" if root.endswith("/v1") else root + "/v1/messages"
            )
            payload = {
                "model": self.config.model,
                "system": system,
                "messages": [{"role": "user", "content": user}],
                "max_tokens": max_tokens or 4096,
                "temperature": 0.1,
            }
            headers = {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self.config.api_key,
                "anthropic-version": "2023-06-01",
            }
        else:
            url = self.config.base_url.rstrip("/") + "/chat/completions"
            payload = {
                "model": self.config.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "temperature": 0.1,
            }
            if max_tokens:
                payload["max_tokens"] = max_tokens
            headers = {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self.config.api_key,
            }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        self.call_count += 1
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout_seconds) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            if anthropic:
                blocks = body.get("content", []) if isinstance(body, dict) else []
                content = "".join(
                    str(block.get("text", ""))
                    for block in blocks
                    if isinstance(block, dict) and block.get("type") == "text"
                )
            else:
                content = body["choices"][0]["message"]["content"]
            self.success_count += 1
            return content
        except (urllib.error.URLError, KeyError, json.JSONDecodeError, TimeoutError) as exc:
            self.fail_count += 1
            raise RuntimeError(f"AI call failed: {exc}") from exc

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
