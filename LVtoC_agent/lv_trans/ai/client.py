"""Lightweight OpenAI-compatible AI client (ChatGPT / Claude / DeepSeek / GLM)."""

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
    provider_hint: str = "openai"  # documentation only — not sent on the wire

    @classmethod
    def load(cls, path: Path | None = None) -> "AiConfig":
        """Resolve ai_config.json from cwd/pkg; fill secrets from env."""
        pkg_root = Path(__file__).resolve().parents[2]
        candidates = [
            path,
            Path("ai_config.json"),
            Path("config/ai_config.json"),
            pkg_root / "config" / "ai_config.json",
            pkg_root / "ai_config.json",
        ]
        for p in candidates:
            if p and p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
                cfg = cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
                if not cfg.api_key:
                    cfg.api_key = os.environ.get("LV_TRANS_AI_API_KEY", "")
                if os.environ.get("LV_TRANS_AI_BASE_URL"):
                    cfg.base_url = os.environ["LV_TRANS_AI_BASE_URL"]
                if os.environ.get("LV_TRANS_AI_MODEL"):
                    cfg.model = os.environ["LV_TRANS_AI_MODEL"]
                return cfg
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

    def chat(self, system: str, user: str) -> str:
        """POST /chat/completions; temperature fixed low for deterministic patches."""
        if not self.enabled:
            raise RuntimeError("AI client not enabled — set ai_config.json or LV_TRANS_AI_API_KEY")

        url = self.config.base_url.rstrip("/") + "/chat/completions"
        payload = {
            "model": self.config.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.1,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.config.api_key}",
            },
            method="POST",
        )
        self.call_count += 1
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout_seconds) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            content = body["choices"][0]["message"]["content"]
            self.success_count += 1
            return content
        except (urllib.error.URLError, KeyError, json.JSONDecodeError, TimeoutError) as exc:
            self.fail_count += 1
            raise RuntimeError(f"AI call failed: {exc}") from exc

    def chat_json(self, system: str, user: str) -> dict:
        """Like chat(), but strip markdown fences models often wrap around JSON.

        空响应或非法 JSON 返回 {}（不抛）：AI 是增强而非必需，解析失败应让
        调用方回退到规则语义，而非崩溃整个转换。
        """
        text = self.chat(system, user)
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
