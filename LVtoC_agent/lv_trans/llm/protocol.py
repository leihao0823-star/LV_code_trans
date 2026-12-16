"""OpenAI and Anthropic wire conversion, separate from provider policy."""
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

from lv_trans.llm.message_context import _MAX_TOOL_ARGUMENT_CHARS

class _RequestCanceled(RuntimeError):
    pass


class MissingModelCredential(RuntimeError):
    """The selected provider requires a credential before opening a connection."""


class ProviderRequestError(RuntimeError):
    """Keep provider HTTP failures distinct from local tool/runtime errors."""

    def __init__(self, status_code: int, detail: str, *, message: str = ""):
        self.status_code = status_code
        self.detail = detail[:800]
        super().__init__(message or "模型服务返回 HTTP {}：{}".format(status_code, self.detail))


class ProviderContextError(ProviderRequestError):
    """The endpoint explicitly refused the prompt before returning a stream."""


def _native_tools_unsupported(error: BaseException, tools: Any) -> bool:
    if not tools or not isinstance(error, ProviderRequestError):
        return False
    if error.status_code not in (400, 422):
        return False
    detail = error.detail.lower()
    # Malformed schemas/messages and invalid models are not a capability fallback.
    if re.search(r"schema|context|invalid.model|model.not.found|invalid.message|quota|api.key", detail):
        return False
    return bool(
        re.search(r"\btools?\b|tool_choice|function.?calling", detail)
        and re.search(r"not support|unsupported|not available|unknown (?:parameter|field)|unrecognized", detail)
    )
def normalize_chat_endpoint(base_url: str) -> str:
    """Accept either a provider root or a complete chat-completions URL."""
    value = base_url.strip().rstrip("/")
    if not value:
        raise ValueError("服务地址不能为空")
    if value.endswith("/chat/completions"):
        return value
    return value + "/chat/completions"


def normalize_anthropic_endpoint(base_url: str) -> str:
    """Accept an Anthropic gateway root, ``/v1`` root, or complete Messages URL."""

    value = base_url.strip().rstrip("/")
    if not value:
        raise ValueError("服务地址不能为空")
    if value.endswith("/v1/messages"):
        return value
    if value.endswith("/v1"):
        return value + "/messages"
    return value + "/v1/messages"


def _map_anthropic_stop_reason(value: object) -> str:
    reason = str(value or "")
    return {
        "max_tokens": "length",
        "tool_use": "tool_calls",
    }.get(reason, reason)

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


def assistant_message_from_payload(payload: Dict[str, object]) -> Dict[str, object]:
    """Extract a complete OpenAI or Anthropic assistant message."""

    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        choice = choices[0]
        if isinstance(choice, dict):
            message = choice.get("message")
            if isinstance(message, dict):
                result: Dict[str, object] = {
                    "role": "assistant",
                    "content": _text_content(message.get("content")),
                }
                if choice.get('finish_reason'):
                    result['finish_reason'] = str(choice['finish_reason'])
                if isinstance(message.get("tool_calls"), list):
                    result["tool_calls"] = message["tool_calls"]
                reasoning = _text_content(message.get("reasoning_content"))
                if reasoning:
                    result["reasoning_content"] = reasoning
                return result

    blocks = payload.get("content")
    if isinstance(blocks, list):
        text_parts: List[str] = []
        reasoning_parts: List[str] = []
        tool_calls: List[Dict[str, object]] = []
        for index, block in enumerate(blocks):
            if not isinstance(block, dict):
                continue
            block_type = str(block.get("type") or "")
            if block_type == "text":
                text_parts.append(str(block.get("text") or ""))
            elif block_type == "thinking":
                reasoning_parts.append(str(block.get("thinking") or ""))
            elif block_type == "tool_use":
                raw_input = block.get("input")
                arguments = raw_input if isinstance(raw_input, dict) else {}
                tool_calls.append(
                    {
                        "id": str(block.get("id") or "anthropic_tool_{}".format(index)),
                        "type": "function",
                        "function": {
                            "name": str(block.get("name") or ""),
                            "arguments": json.dumps(arguments, ensure_ascii=False),
                        },
                    }
                )
        result = {"role": "assistant", "content": "".join(text_parts)}
        if reasoning_parts:
            result["reasoning_content"] = "".join(reasoning_parts)
        if tool_calls:
            result["tool_calls"] = tool_calls
        finish_reason = _map_anthropic_stop_reason(payload.get("stop_reason"))
        if finish_reason:
            result["finish_reason"] = finish_reason
        return result
    return {"role": "assistant", "content": content_from_payload(payload)}

@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Dict[str, Any]


def tool_calls_from_message(message: Dict[str, object]) -> List[ToolCall]:
    """Parse OpenAI-compatible function tool calls from an assistant message."""

    raw_calls = message.get("tool_calls")
    if not isinstance(raw_calls, list):
        return []
    calls: List[ToolCall] = []
    for index, raw in enumerate(raw_calls):
        if not isinstance(raw, dict):
            continue
        function = raw.get("function")
        if not isinstance(function, dict):
            continue
        name = str(function.get("name", "")).strip()
        if not name:
            continue
        arguments = function.get("arguments", {})
        if isinstance(arguments, str):
            decoded = json.loads(arguments or "{}")
        else:
            decoded = arguments
        if not isinstance(decoded, dict):
            raise ValueError("工具 {} 的 arguments 必须是 JSON 对象".format(name))
        calls.append(
            ToolCall(
                id=str(raw.get("id") or "desktop_tool_call_{}".format(index)),
                name=name,
                arguments=decoded,
            )
        )
    return calls
def _anthropic_tool_schemas(
    tools: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, object]]:
    converted: List[Dict[str, object]] = []
    for schema in tools or []:
        function = schema.get("function") if isinstance(schema, dict) else None
        if not isinstance(function, dict):
            continue
        name = str(function.get("name") or "").strip()
        if not name:
            continue
        input_schema = function.get("parameters")
        if not isinstance(input_schema, dict):
            input_schema = {"type": "object", "properties": {}}
        converted.append(
            {
                "name": name,
                "description": str(function.get("description") or ""),
                "input_schema": input_schema,
            }
        )
    return converted


def _anthropic_messages(
    messages: Iterable[Dict[str, object]],
) -> tuple[str, List[Dict[str, object]]]:
    """Convert internal OpenAI-shaped history to Anthropic content blocks."""

    system_parts: List[str] = []
    converted: List[Dict[str, object]] = []
    for message in messages:
        role = str(message.get("role") or "user")
        content = str(message.get("content") or "")
        if role == "system":
            if content:
                system_parts.append(content)
            continue
        if role == "tool":
            block: Dict[str, object] = {
                "type": "tool_result",
                "tool_use_id": str(message.get("tool_call_id") or ""),
                "content": content,
            }
            if converted and bool(converted[-1].get("_tool_results_only")):
                blocks = converted[-1].get("content")
                if isinstance(blocks, list):
                    blocks.append(block)
            else:
                converted.append(
                    {
                        "role": "user",
                        "content": [block],
                        "_tool_results_only": True,
                    }
                )
            continue
        if role == "assistant":
            blocks: List[Dict[str, object]] = []
            if content:
                blocks.append({"type": "text", "text": content})
            for call in tool_calls_from_message(message):
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.id,
                        "name": call.name,
                        "input": call.arguments,
                    }
                )
            if blocks:
                converted.append({"role": "assistant", "content": blocks})
            continue

        text_block = {"type": "text", "text": content}
        if converted and bool(converted[-1].get("_tool_results_only")):
            blocks = converted[-1].get("content")
            if isinstance(blocks, list) and content:
                blocks.append(text_block)
            converted[-1].pop("_tool_results_only", None)
        else:
            converted.append({"role": "user", "content": [text_block]})

    for message in converted:
        message.pop("_tool_results_only", None)
    return "\n\n".join(system_parts), converted


def _anthropic_stream_values(
    chunk: Dict[str, object],
    tool_parts: Dict[int, Dict[str, Any]],
) -> tuple[str, str, str]:
    """Consume one Anthropic SSE object into the client's internal message shape."""

    text = ""
    reasoning = ""
    finish_reason = ""
    event_type = str(chunk.get("type") or "")
    if event_type == "error":
        error = chunk.get("error")
        detail = error.get("message") if isinstance(error, dict) else error
        raise RuntimeError("模型服务返回错误：{}".format(detail or "unknown error"))
    if event_type == "content_block_start":
        try:
            index = int(chunk.get("index", 0))
        except (TypeError, ValueError):
            index = 0
        block = chunk.get("content_block")
        if isinstance(block, dict):
            block_type = str(block.get("type") or "")
            if block_type == "text":
                text = str(block.get("text") or "")
            elif block_type == "thinking":
                reasoning = str(block.get("thinking") or "")
            elif block_type == "tool_use":
                raw_input = block.get("input")
                arguments = (
                    json.dumps(raw_input, ensure_ascii=False)
                    if isinstance(raw_input, dict) and raw_input
                    else ""
                )
                tool_parts[index] = {
                    "id": str(block.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": str(block.get("name") or ""),
                        "arguments": arguments,
                    },
                }
    elif event_type == "content_block_delta":
        try:
            index = int(chunk.get("index", 0))
        except (TypeError, ValueError):
            index = 0
        delta = chunk.get("delta")
        if isinstance(delta, dict):
            delta_type = str(delta.get("type") or "")
            if delta_type == "text_delta":
                text = str(delta.get("text") or "")
            elif delta_type == "thinking_delta":
                reasoning = str(delta.get("thinking") or "")
            elif delta_type == "input_json_delta":
                partial = str(delta.get("partial_json") or "")
                entry = tool_parts.setdefault(
                    index,
                    {
                        "id": "",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                current = str(entry["function"].get("arguments") or "")
                if len(current) + len(partial) > _MAX_TOOL_ARGUMENT_CHARS:
                    raise RuntimeError("模型返回的工具参数过长，已安全停止")
                entry["function"]["arguments"] = current + partial
    elif event_type == "message_delta":
        delta = chunk.get("delta")
        if isinstance(delta, dict):
            finish_reason = _map_anthropic_stop_reason(delta.get("stop_reason"))
    return text, reasoning, finish_reason


@dataclass(frozen=True)
class StreamDelta:
    text: str = ''
    reasoning: str = ''
    tool_deltas: Tuple[Dict[str, Any], ...] = ()
    finish_reason: str = ''


class AssistantTurn(dict):
    """Normalized turn, never a vendor payload; dict access preserves legacy API."""

    @classmethod
    def from_message(cls, message):
        value = cls(role='assistant', content=str(message.get('content') or ''))
        for field in ('reasoning_content', 'tool_calls', 'finish_reason', 'truncated'):
            if field in message:
                value[field] = message[field]
        return value

    @property
    def calls(self):
        return tuple(tool_calls_from_message(self))


class OpenAIWireAdapter:
    def decode(self, chunk, tool_parts):
        choices = chunk.get('choices') if isinstance(chunk, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return StreamDelta()
        choice = choices[0]
        delta = choice.get('delta') or {}
        if not isinstance(delta, dict):
            return StreamDelta(finish_reason=str(choice.get('finish_reason') or ''))
        calls = delta.get('tool_calls') or []
        return StreamDelta(text=_text_content(delta.get('content')),
                           reasoning=_text_content(delta.get('reasoning_content') or delta.get('reasoning')),
                           tool_deltas=tuple(item for item in calls if isinstance(item, dict)),
                           finish_reason=str(choice.get('finish_reason') or ''))


class AnthropicWireAdapter:
    def decode(self, chunk, tool_parts):
        if not isinstance(chunk, dict):
            return StreamDelta()
        text, reasoning, finish = _anthropic_stream_values(chunk, tool_parts)
        return StreamDelta(text=text, reasoning=reasoning, finish_reason=finish)


def wire_adapter(protocol):
    if protocol == 'openai':
        return OpenAIWireAdapter()
    if protocol == 'anthropic':
        return AnthropicWireAdapter()
    raise ValueError('Unsupported API protocol')
