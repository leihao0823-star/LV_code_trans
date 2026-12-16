"""Chat wire policy and parser; HTTP resources belong to HttpSession."""
from __future__ import annotations

from contextlib import nullcontext

import copy
import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional

from lv_trans.common.logger import log_event
from lv_trans.llm.contracts import EffortLevel, ProviderType, TokenUsage, resolve_model_descriptor
from lv_trans.llm.defaults import is_loopback_model_url
from lv_trans.llm.providers import get_provider_adapter
from lv_trans.llm.message_context import (_MAX_TOOL_ARGUMENT_CHARS, _trim_middle,
    _output_truncated_notice, compact_messages)
from lv_trans.llm.protocol import (_RequestCanceled, MissingModelCredential, ProviderContextError, ProviderRequestError,
    normalize_chat_endpoint, normalize_anthropic_endpoint, _anthropic_messages,
    _anthropic_tool_schemas, assistant_message_from_payload, AssistantTurn)
from lv_trans.llm.gateway import ModelEvent
from lv_trans.application.context import LedgerScope
from lv_trans.contracts.budgets import estimate_context_chars


class ChatWireProfile:
    @staticmethod
    def _is_transient_network_error(exc: BaseException) -> bool:
        """连接重置 / 中断 / 超时等可重试的瞬时网络错误。

        路由转接服务（如内部模型转发网关）在 SSE 流式传输中常因上游超时、
        负载均衡切换或空闲连接回收中途重置 TCP 连接，Windows 上表现为
        WinError 10054（ConnectionResetError）或 10053（ConnectionAbortedError）。
        这类错误具有瞬时性，重试通常可恢复。
        """

        # 用户主动停止不计入可重试错误（由 _RequestCanceled 单独处理）
        if isinstance(exc, _RequestCanceled):
            return False
        if isinstance(
            exc,
            (
                ConnectionResetError,
                ConnectionAbortedError,
                ConnectionError,
                TimeoutError,
            ),
        ):
            return True
        # urllib 把网络层错误包成 URLError；区分原因
        if isinstance(exc, urllib.error.URLError):
            reason = exc.reason
            # HTTPError 是 URLError 子类，但属业务错误（4xx/5xx），不在此重试
            if isinstance(reason, urllib.error.HTTPError):
                return False
            if isinstance(reason, (ConnectionResetError, ConnectionAbortedError,
                                   ConnectionError, TimeoutError)):
                return True
            text = str(reason).lower()
            if any(token in text for token in (
                "10054", "10053", "connection reset", "connection aborted",
                "timed out", "timeout", "broken pipe",
            )):
                return True
        return False

    def _open_response_with_retry(
        self,
        request: urllib.request.Request,
        stop_event: threading.Event,
    ) -> Any:
        """带指数退避的连接建立重试，专门应对路由转接服务的瞬时连接重置。

        仅重试连接打开阶段（尚未读取任何 SSE 内容）；连接成功打开后
        返回 response，交由调用方读取流。重试次数受 ``max_retries`` 控制。
        """

        max_attempts = max(1, int(self.settings.max_retries) + 1)
        last_exc: Optional[BaseException] = None
        for attempt in range(1, max_attempts + 1):
            if stop_event.is_set():
                raise _RequestCanceled("模型请求已停止")
            try:
                return self._open_response(request, stop_event)
            except _RequestCanceled:
                raise
            except BaseException as exc:  # noqa: BLE001 — 网络层异常类型多样
                last_exc = exc
                if not self._is_transient_network_error(exc):
                    raise
                if attempt >= max_attempts:
                    break
                backoff = min(8.0, 0.5 * (2 ** (attempt - 1)))
                log_event(
                    "model_retry attempt={} backoff={:.1f}s error={}".format(
                        attempt, backoff, type(exc).__name__
                    )
                )
                # 分段等待以便 stop_event 能及时中断
                deadline = time.monotonic() + backoff
                while time.monotonic() < deadline:
                    if stop_event.is_set():
                        raise _RequestCanceled("模型请求已停止")
                    time.sleep(0.05)
        # 重试用尽，抛出可重试错误的最终形式
        assert last_exc is not None
        raise last_exc

    def _uses_anthropic(self) -> bool:
        return self.settings.api_protocol.strip().lower() == "anthropic"

    def _is_glm(self) -> bool:
        # 按模型名反推 provider：模型是请求的真实身份，比切模型时可能滞后的
        # provider 字段可靠；而 base_url 字符串判据在转发别名/端点共用时会失准，
        # 因此去掉 URL 判据。仅当模型未知（CUSTOM）时才回退到 provider 字段，
        # 已知模型（GPT/DeepSeek/GLM）一律以 descriptor 为准，避免 provider 字段
        # 滞后把非 GLM 流量误判成 GLM。
        descriptor = resolve_model_descriptor(self.settings.model, self.settings.provider)
        if descriptor.provider == ProviderType.CUSTOM:
            return self.settings.provider.strip().upper() == "GLM"
        return descriptor.provider == ProviderType.GLM

    def _chat_payload(
        self,
        messages: Iterable[Dict[str, object]],
        *,
        stream: bool,
        tools: Optional[List[Dict[str, Any]]] = None,
        max_tokens: Optional[int] = None,
    ) -> Dict[str, object]:
        context = self._turn.execution_context if self._turn is not None else None
        with context.preparing_context() if context is not None else nullcontext():
            if self.context_preparer is not None:
                prepared, tools = self.context_preparer(list(messages), tools or [])
            else:
                prepared = compact_messages(
                    [{"role": "system", "content": self.settings.system_prompt}, *list(messages)],
                    self.settings.max_input_chars,
                )
            if context is not None:
                context.measure_context(estimate_context_chars(prepared, tools))
        token_limit = max(256, int(max_tokens or self.settings.max_output_tokens))
        # 旧 DeepSeek 别名迁移到当前 V4 wire_id；未知/自定义模型保留原值。
        wire_model = resolve_model_descriptor(
            self.settings.model, self.settings.provider
        ).wire_id
        if self._uses_anthropic():
            system, provider_messages = _anthropic_messages(prepared)
            payload: Dict[str, object] = {
                "model": wire_model,
                "messages": provider_messages,
                "temperature": self.settings.temperature,
                "stream": stream,
                "max_tokens": token_limit,
            }
            if system:
                payload["system"] = system
            converted_tools = _anthropic_tool_schemas(tools)
            if converted_tools:
                payload["tools"] = converted_tools
                payload["tool_choice"] = {"type": "auto"}
            return payload

        provider_messages: List[Dict[str, object]] = []
        for message in prepared:
            provider_message: Dict[str, object] = {
                "role": str(message.get("role") or "user"),
                "content": str(message.get("content") or ""),
            }
            for key in ("name", "tool_call_id", "tool_calls", "reasoning_content"):
                if key in message:
                    provider_message[key] = message[key]
            provider_messages.append(provider_message)
        payload = {
            "model": wire_model,
            "messages": provider_messages,
            "temperature": self.settings.temperature,
            "stream": stream,
            "max_tokens": token_limit,
        }
        effort = EffortLevel.parse(self.settings.reasoning_effort)
        if self.settings.thinking_enabled:
            # 同样按模型名反推 provider 选 adapter：provider 字段在切模型时可能滞后，
            # 用滞后字段会把 GPT/DeepSeek 流量导向 GLM 适配器并误注入 thinking。
            descriptor = resolve_model_descriptor(
                self.settings.model, self.settings.provider
            )
            adapter = get_provider_adapter(
                descriptor.provider.value
                if descriptor.provider != ProviderType.CUSTOM
                else self.settings.provider
            )
            adapter.apply_effort_mapping(
                payload,
                effort,
                self.settings.model,
            )
        else:
            payload.pop("reasoning_effort", None)
            if resolve_model_descriptor(self.settings.model, self.settings.provider).provider == ProviderType.DEEPSEEK:
                payload["thinking"] = {"type": "disabled"}
        if self._is_glm():
            if self.settings.thinking_enabled:
                # thinking 已开：保留 adapter 按 effort 分档写入的 budget_tokens，
                # 仅在 adapter 未注入（如 effort=OFF 跳过映射）时兜底为 enabled。
                payload.setdefault("thinking", {"type": "enabled"})
            else:
                # 显式 disabled 路径：覆盖任何 adapter 写入的 thinking，确保关思考。
                payload["thinking"] = {"type": "disabled"}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
            if stream and self._is_glm():
                payload["tool_stream"] = True
        return payload

    def _request(self, payload: Dict[str, object], accept: str) -> urllib.request.Request:
        key = self.settings.api_key
        if not key and not is_loopback_model_url(self.settings.base_url):
            raise MissingModelCredential("请先在模型设置中填写 API Key")
        headers = {"Content-Type": "application/json", "Accept": accept}
        if key:
            headers["Authorization"] = "Bearer " + key
        endpoint = normalize_chat_endpoint(self.settings.base_url)
        if self._uses_anthropic():
            endpoint = normalize_anthropic_endpoint(self.settings.base_url)
            headers["anthropic-version"] = "2023-06-01"
            if key:
                headers["x-api-key"] = key
        return urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )

    def _provider_error(self, exc: urllib.error.HTTPError, *, opening=False) -> ProviderRequestError:
        detail = exc.read(4096).decode("utf-8", errors="replace")[:800]
        message = "模型服务返回 HTTP {}：{}".format(exc.code, detail)
        # 404 通常是端点路径错误：转发/代理服务多遵循 /v1/chat/completions 约定，
        # 若 base_url 漏写 /v1，会打到不存在的 /chat/completions。给出针对性提示。
        if exc.code == 404:
            base = self.settings.base_url.strip().rstrip("/")
            hint = (
                "；代理/转发服务通常要求地址含 /v1 版本前缀，"
                "例如 http://host:port/v1"
            )
            if "/v1" not in base:
                message += hint
            else:
                message += "；请确认服务地址与路径是否正确"
        if opening and exc.code in (400, 413, 422) and any(marker in detail.lower() for marker in (
                "context_length_exceeded", "maximum context length", "context window exceeded",
                "model_context_window_exceeded", "prompt is too long", "input is too long",
                "too many input tokens", "上下文长度超", "超过最大上下文")):
            return ProviderContextError(exc.code, detail, message=message)
        return ProviderRequestError(exc.code, detail, message=message)

    def _capture_usage(self, chunk, adapter):
        if not isinstance(chunk, dict):
            return
        usage = chunk.get('usage') or chunk.get('message', {}).get('usage')
        if not isinstance(usage, dict):
            return
        if self._uses_anthropic():
            old = self.last_usage or TokenUsage()
            prompt = int(usage.get('input_tokens', old.prompt_tokens))
            completion = int(usage.get('output_tokens', old.completion_tokens))
            cached = int(usage.get('cache_read_input_tokens', old.cached_tokens))
            self.last_usage = TokenUsage(prompt_tokens=prompt, completion_tokens=completion,
                                         cached_tokens=cached, total_tokens=prompt + completion)
        else:
            self.last_usage = adapter.parse_usage(usage)

    def _perform_turn(
        self,
        messages: Iterable[Dict[str, object]],
        stop_event: threading.Event,
        *,
        tools: Optional[List[Dict[str, Any]]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
        output_char_limit: Optional[int] = None,
        max_tokens: Optional[int] = None,
        mark_length: bool = True,
        emit_content: bool = True,
    ) -> Iterator[ModelEvent]:
        """Stream one assistant turn and return its assembled message."""

        # Materialize once: the payload builder consumes the iterable, and the
        # truncation notice below needs to re-scan it for artifact paths.
        external_stop = stop_event
        scope = self.scope
        self_outer = self
        class StopSignal:
            def is_set(self):
                return (external_stop.is_set() or self_outer._turn.is_canceled()
                        or (scope is not None and scope.event.is_set()))
        stop_event = StopSignal()
        self.last_usage = None
        message_list = list(messages)
        payload = self._chat_payload(
            message_list,
            stream=True,
            tools=tools,
            max_tokens=max_tokens,
        )
        request = self._request(payload, "text/event-stream, application/json")
        descriptor = resolve_model_descriptor(self.settings.model, self.settings.provider)
        adapter = get_provider_adapter(
            descriptor.provider.value if descriptor.provider != ProviderType.CUSTOM else self.settings.provider
        )
        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        tool_parts: Dict[int, Dict[str, Any]] = {}
        finish_reason = ""
        content_chars = 0
        reasoning_chars = 0
        minimum_limit = 500 if output_char_limit is not None else 1000
        char_limit = max(
            minimum_limit,
            int(output_char_limit or self.settings.max_output_chars),
        )
        truncated = False
        opening = True
        try:
            with self.gateway.session.response_context(
                    self._open_response_with_retry(request, stop_event), self._turn.token) as response:
                opening = False
                if stop_event.is_set():
                    response.close()
                    raise _RequestCanceled('Model request cancelled')
                content_type = getattr(response, 'headers', {}).get("Content-Type", "text/event-stream").lower()
                if "text/event-stream" not in content_type:
                    body = json.loads(self._read_response_bytes(response, stop_event).decode("utf-8"))
                    self._capture_usage(body, adapter)
                    assistant = assistant_message_from_payload(body)
                    reasoning = str(assistant.get("reasoning_content", ""))
                    if reasoning:
                        reasoning_piece = _trim_middle(reasoning, char_limit)
                        if on_reasoning is not None:
                            on_reasoning(reasoning_piece)
                        yield ModelEvent('reasoning', text=reasoning_piece)
                    text = str(assistant.get("content", ""))
                    if text:
                        visible = text[:char_limit]
                        if len(text) > char_limit:
                            visible += _output_truncated_notice(message_list)
                            assistant["content"] = visible
                            assistant["truncated"] = True
                        if emit_content:
                            yield ModelEvent('content', text=visible)
                    return AssistantTurn.from_message(assistant)

                for raw_line in response:
                    if isinstance(self._turn.ledger, LedgerScope) and isinstance(raw_line, bytes):
                        self._turn.ledger.ledger.measure('response_bytes', len(raw_line))
                    if stop_event.is_set():
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(data)
                    except (ValueError, TypeError):
                        continue
                    self._capture_usage(chunk, adapter)
                    normalized = self.wire.decode(chunk, tool_parts)
                    text, reasoning = normalized.text, normalized.reasoning
                    if normalized.finish_reason:
                        finish_reason = normalized.finish_reason
                    raw_calls = list(normalized.tool_deltas)
                    if raw_calls:
                        for position, raw_call in enumerate(raw_calls):
                            if not isinstance(raw_call, dict):
                                continue
                            index = int(raw_call.get("index", position))
                            entry = tool_parts.setdefault(
                                index,
                                {
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                },
                            )
                            if raw_call.get("id"):
                                entry["id"] = str(raw_call["id"])
                            if raw_call.get("type"):
                                entry["type"] = str(raw_call["type"])
                            function = raw_call.get("function")
                            if isinstance(function, dict):
                                name = str(function.get("name") or "")
                                if name:
                                    current_name = str(entry["function"]["name"])
                                    if not current_name:
                                        entry["function"]["name"] = name
                                    elif name != current_name and not current_name.endswith(name):
                                        entry["function"]["name"] = current_name + name
                                arguments = str(function.get("arguments") or "")
                                if arguments:
                                    current = str(entry["function"]["arguments"])
                                    if len(current) + len(arguments) > _MAX_TOOL_ARGUMENT_CHARS:
                                        raise RuntimeError("模型返回的工具参数过长，已安全停止")
                                    entry["function"]["arguments"] = current + arguments
                            yield ModelEvent('tool', data=copy.deepcopy(raw_call))

                    if reasoning and reasoning_chars < char_limit:
                        remaining_reasoning = char_limit - reasoning_chars
                        reasoning_piece = reasoning[:remaining_reasoning]
                        reasoning_parts.append(reasoning_piece)
                        reasoning_chars += len(reasoning_piece)
                        if on_reasoning is not None and reasoning_piece:
                            on_reasoning(reasoning_piece)
                        yield ModelEvent('reasoning', text=reasoning_piece)

                    if text and content_chars >= char_limit:
                        truncated = True
                    if text and content_chars < char_limit:
                        remaining = char_limit - content_chars
                        visible = text[:remaining]
                        if visible:
                            content_parts.append(visible)
                            content_chars += len(visible)
                            if emit_content:
                                yield ModelEvent('content', text=visible)
                        if len(text) > remaining:
                            truncated = True

                    if truncated:
                        break
        except urllib.error.HTTPError as exc:
            raise self._provider_error(exc, opening=opening) from exc
        except (_RequestCanceled,):
            raise
        except BaseException as exc:  # noqa: BLE001 — 网络层异常类型多样
            if not self._is_transient_network_error(exc):
                if isinstance(exc, urllib.error.URLError):
                    raise RuntimeError(
                        "无法连接模型服务：{}".format(exc.reason)
                    ) from exc
                if isinstance(exc, TimeoutError):
                    raise RuntimeError("模型请求超时") from exc
                raise
            # 瞬时网络错误（WinError 10054 等）：
            # 连接建立阶段的重试已在 _open_response_with_retry 耗尽，
            # 走到这里说明是 SSE 流读取中途断开。若已收到部分内容，
            # 保留已有输出并降级提示，避免整轮失败丢失已生成结果；
            # 否则向上抛出，由调用方报告错误。
            received = bool(content_parts) or bool(reasoning_parts)
            if not received:
                raise RuntimeError(
                    "内部模型转发服务重置了连接（WinError 10054），"
                    "已重试 {} 次仍失败".format(int(self.settings.max_retries))
                ) from exc
            log_event(
                "model_stream_interrupted error={} content_chars={} recovered=True".format(
                    type(exc).__name__, content_chars
                )
            )
            interrupted_marker = "\n\n[连接被转发服务中断，已保留上方已生成内容。]"
            content_parts.append(interrupted_marker)
            if emit_content:
                yield ModelEvent('content', text=interrupted_marker)
            finish_reason = "connection_interrupted"
        finally:
            pass  # HttpSession observes the actual response context exit.

        if truncated:
            truncated_notice = _output_truncated_notice(message_list)
            content_parts.append(truncated_notice)
            if emit_content:
                yield ModelEvent('content', text=truncated_notice)
        elif mark_length and finish_reason in {"length", "model_context_window_exceeded"}:
            marker = (
                "\n\n[模型因达到输出长度限制而停止。]"
                if finish_reason == "length"
                else "\n\n[模型报告上下文窗口已超限；桌面端已停止本轮。]"
            )
            content_parts.append(marker)
            if emit_content:
                yield ModelEvent('content', text=marker)
        assistant: Dict[str, object] = {
            "role": "assistant",
            "content": "".join(content_parts),
        }
        if reasoning_parts:
            assistant["reasoning_content"] = "".join(reasoning_parts)
        if tool_parts and finish_reason != 'connection_interrupted' and not stop_event.is_set():
            calls = []
            for index in sorted(tool_parts):
                entry = tool_parts[index]
                if not entry.get("id"):
                    entry["id"] = "desktop_stream_call_{}".format(index)
                calls.append(entry)
            assistant["tool_calls"] = calls
        if finish_reason:
            assistant["finish_reason"] = finish_reason
        if truncated:
            assistant["truncated"] = True
        return AssistantTurn.from_message(assistant)
