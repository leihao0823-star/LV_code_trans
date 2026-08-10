"""Compatible OpenAI-style HTTP client with SSE streaming, reasoning, tools, and token tracking."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from lv_trans.llm.config import LLMAppConfig
from lv_trans.llm.contracts import (
    EffortLevel,
    LLMRequest,
    LLMResponse,
    ModelRole,
    TokenUsage,
)
from lv_trans.llm.profiles import LLMProfile, create_profile_from_config
from lv_trans.llm.providers import get_provider_adapter
from lv_trans.llm.secrets import get_secret_store
from lv_trans.llm.usage import get_usage_tracker

logger = logging.getLogger(__name__)


class CompatibleChatClient:
    """Model-agnostic OpenAI-compatible streaming client."""

    def __init__(
        self,
        profile: Optional[LLMProfile] = None,
        config: Optional[LLMAppConfig] = None,
    ):
        if profile is not None:
            self.profile = profile
        else:
            cfg = config or LLMAppConfig.load()
            self.profile = create_profile_from_config(cfg)

        self.adapter = get_provider_adapter(self.profile.provider)
        self._canceled = False

    def cancel(self) -> None:
        self._canceled = True

    @property
    def is_canceled(self) -> bool:
        return self._canceled

    def stream_chat(
        self,
        request: LLMRequest,
        on_chunk: Optional[Callable[[str], None]] = None,
        on_thinking: Optional[Callable[[str], None]] = None,
        on_tool: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[Any] = None,
    ) -> LLMResponse:
        self._canceled = False
        base_url = request.base_url or self.profile.base_url
        provider_name = request.provider_override or self.profile.provider
        adapter = get_provider_adapter(provider_name)

        api_key = request.api_key
        if not api_key:
            store = get_secret_store()
            api_key = store.get_api_key(provider_name, base_url)

        endpoint = f"{base_url.rstrip('/')}/chat/completions"
        payload = adapter.build_payload(request, stream=True)
        headers = adapter.build_headers(api_key)

        req_data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        http_req = urllib.request.Request(endpoint, data=req_data, headers=headers, method="POST")

        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        tool_call_deltas: Dict[int, Dict[str, Any]] = {}
        finish_reason = "stop"
        usage = TokenUsage()

        try:
            with urllib.request.urlopen(http_req, timeout=120) as resp:
                buffer = ""
                for line_bytes in resp:
                    if self._canceled or (cancel_event and cancel_event.is_set()):
                        self._canceled = True
                        break

                    line = line_bytes.decode("utf-8", errors="replace")
                    buffer += line
                    while "\n" in buffer:
                        line_str, buffer = buffer.split("\n", 1)
                        line_str = line_str.strip()
                        if not line_str or line_str.startswith(":"):
                            continue
                        if line_str.startswith("data: "):
                            data_str = line_str[6:].strip()
                            if data_str == "[DONE]":
                                break

                            try:
                                chunk_json = json.loads(data_str)
                            except Exception:
                                continue

                            # Extract usage if present in chunk
                            if "usage" in chunk_json and chunk_json["usage"]:
                                usage = adapter.parse_usage(chunk_json["usage"])

                            choices = chunk_json.get("choices")
                            if not choices or not isinstance(choices, list):
                                continue

                            choice = choices[0]
                            if choice.get("finish_reason"):
                                finish_reason = choice["finish_reason"]

                            delta = choice.get("delta", {})
                            chunk_c, chunk_r, chunk_tools = adapter.parse_sse_delta(delta)

                            if chunk_c:
                                content_parts.append(chunk_c)
                                if on_chunk:
                                    on_chunk(chunk_c)

                            if chunk_r:
                                reasoning_parts.append(chunk_r)
                                if on_thinking:
                                    on_thinking(chunk_r)

                            if chunk_tools:
                                for tool_call in chunk_tools:
                                    idx = tool_call.get("index", 0)
                                    if idx not in tool_call_deltas:
                                        tool_call_deltas[idx] = {
                                            "id": tool_call.get("id", ""),
                                            "type": tool_call.get("type", "function"),
                                            "function": {"name": "", "arguments": ""},
                                        }
                                    fn = tool_call.get("function", {})
                                    if fn.get("name"):
                                        tool_call_deltas[idx]["function"]["name"] += fn["name"]
                                    if fn.get("arguments"):
                                        arg_chunk = fn["arguments"]
                                        tool_call_deltas[idx]["function"]["arguments"] += arg_chunk
                                        if on_tool:
                                            on_tool(arg_chunk)

        except Exception as exc:
            if self._canceled or (cancel_event and cancel_event.is_set()):
                finish_reason = "canceled"
            else:
                logger.error(f"HTTP streaming error from {endpoint}: {exc}")
                raise

        # If usage wasn't reported by API, estimate it based on characters
        full_content = "".join(content_parts)
        full_reasoning = "".join(reasoning_parts)
        if usage.total_tokens == 0:
            prompt_chars = sum(len(str(m.get("content", ""))) for m in request.messages)
            completion_chars = len(full_content)
            reasoning_chars = len(full_reasoning)
            usage = TokenUsage(
                prompt_tokens=max(1, prompt_chars // 4),
                completion_tokens=max(1, completion_chars // 4),
                reasoning_tokens=reasoning_chars // 4,
                total_tokens=max(2, (prompt_chars + completion_chars + reasoning_chars) // 4),
                estimated=True,
            )

        # Record usage in tracker
        tracker = get_usage_tracker()
        tracker.record(
            role=request.role,
            usage=usage,
            model=request.model,
        )

        tool_calls_list = [tool_call_deltas[k] for k in sorted(tool_call_deltas.keys())]

        return LLMResponse(
            content=full_content,
            reasoning=full_reasoning,
            tool_calls=tool_calls_list,
            usage=usage,
            finish_reason=finish_reason,
        )

    def chat(self, request: LLMRequest) -> LLMResponse:
        return self.stream_chat(request)
