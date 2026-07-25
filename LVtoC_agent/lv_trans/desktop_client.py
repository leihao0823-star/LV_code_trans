"""Model-agnostic chat client and local persistence for the desktop app."""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Iterable, Iterator, List

from .ai.client import AiConfig


DEFAULT_SYSTEM_PROMPT = """你是 LV Agent，一个面向 LabVIEW 工程师的转换助手。
你帮助用户理解 VI 数据流，并把它可靠地迁移为 Python 或 C。
回答时优先保持 LabVIEW 的类型、执行顺序、循环、移位寄存器、状态机和错误线语义。
信息不足时明确指出缺失信息；不要假装读取或运行了用户没有提供的 VI。
使用清晰、紧凑的中文；代码放在带语言标记的 Markdown 代码块中。"""


def app_data_dir() -> Path:
    """Return a per-user writable directory without touching the repository."""
    root = os.environ.get("APPDATA")
    base = Path(root) if root else Path.home() / ".lv_agent"
    return base / "LVAgent"


@dataclass
class ModelSettings:
    """Runtime model settings. ``api_key`` is never persisted by this module."""

    provider: str = "GLM"
    base_url: str = "https://open.bigmodel.cn/api/paas/v4"
    model: str = "glm-5.2"
    api_key: str = ""
    timeout_seconds: int = 300
    temperature: float = 0.2
    system_prompt: str = DEFAULT_SYSTEM_PROMPT

    @classmethod
    def load(cls) -> "ModelSettings":
        """Load project/env defaults, then non-secret desktop preferences."""
        config = AiConfig.load()
        settings = cls(
            provider=(config.provider_hint or "通用兼容").upper(),
            base_url=config.base_url,
            model=config.model,
            api_key=config.api_key,
            timeout_seconds=config.timeout_seconds,
        )
        path = app_data_dir() / "settings.json"
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                for key in (
                    "provider",
                    "base_url",
                    "model",
                    "timeout_seconds",
                    "temperature",
                    "system_prompt",
                ):
                    if key in data:
                        setattr(settings, key, data[key])
            except (OSError, ValueError, TypeError):
                pass
        return settings

    def save_non_secret(self) -> Path:
        """Persist connection preferences while deliberately excluding the key."""
        path = app_data_dir() / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = asdict(self)
        data.pop("api_key", None)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return path


def normalize_chat_endpoint(base_url: str) -> str:
    """Accept either a provider root or a complete chat-completions URL."""
    value = base_url.strip().rstrip("/")
    if not value:
        raise ValueError("服务地址不能为空")
    if value.endswith("/chat/completions"):
        return value
    return value + "/chat/completions"


def _text_content(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def content_from_payload(payload: Dict[str, object]) -> str:
    """Extract text from common Chat Completions response shapes."""
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        choice = choices[0]
        if isinstance(choice, dict):
            delta = choice.get("delta")
            if isinstance(delta, dict):
                text = _text_content(delta.get("content"))
                if text:
                    return text
            message = choice.get("message")
            if isinstance(message, dict):
                text = _text_content(message.get("content"))
                if text:
                    return text
    return _text_content(payload.get("content"))


class CompatibleChatClient:
    """Streaming client for GLM and other Chat Completions-compatible models."""

    def __init__(self, settings: ModelSettings):
        self.settings = settings

    def stream(
        self,
        messages: Iterable[Dict[str, str]],
        stop_event: threading.Event,
    ) -> Iterator[str]:
        if not self.settings.api_key:
            raise RuntimeError("请先在模型设置中填写 API Key")
        endpoint = normalize_chat_endpoint(self.settings.base_url)
        payload = {
            "model": self.settings.model,
            "messages": [
                {"role": "system", "content": self.settings.system_prompt},
                *list(messages),
            ],
            "temperature": self.settings.temperature,
            "stream": True,
        }
        request = urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream, application/json",
                "Authorization": "Bearer " + self.settings.api_key,
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(request, timeout=self.settings.timeout_seconds) as response:
                content_type = response.headers.get("Content-Type", "").lower()
                if "text/event-stream" not in content_type:
                    body = json.loads(response.read().decode("utf-8"))
                    text = content_from_payload(body)
                    if text:
                        yield text
                    return

                for raw_line in response:
                    if stop_event.is_set():
                        return
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        text = content_from_payload(json.loads(data))
                    except (ValueError, TypeError):
                        continue
                    if text:
                        yield text
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:800]
            raise RuntimeError("模型服务返回 HTTP {}：{}".format(exc.code, detail)) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError("无法连接模型服务：{}".format(exc.reason)) from exc
        except TimeoutError as exc:
            raise RuntimeError("模型请求超时") from exc


def load_conversations() -> List[Dict[str, object]]:
    path = app_data_dir() / "conversations.json"
    if not path.exists():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, list) else []
    except (OSError, ValueError, TypeError):
        return []


def save_conversations(conversations: List[Dict[str, object]]) -> None:
    path = app_data_dir() / "conversations.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(conversations, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
