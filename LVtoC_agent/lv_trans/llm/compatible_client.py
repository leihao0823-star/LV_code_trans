"""Single-call compatibility API over the same transport as AgentRuntime."""
from __future__ import annotations

import threading
from typing import Any, Callable, Optional

from lv_trans.llm.config import LLMAppConfig
from lv_trans.llm.contracts import LLMRequest, LLMResponse, TokenUsage
from lv_trans.llm.profiles import LLMProfile, create_profile_from_config
from lv_trans.llm.providers import get_provider_adapter
from lv_trans.llm.secrets import get_secret_store
from lv_trans.llm.usage import get_usage_tracker
from lv_trans.llm.model_settings import ModelSettings
from lv_trans.llm.transport import ProviderTransport
from lv_trans.llm.gateway import CompatibilityProfile
from lv_trans.agent.cancellation import CancellationScope
from lv_trans.application.context import ExecutionContext, ResourceLedger


class CompatibleChatClient:
    """One request, no tool execution and no second agent loop."""

    def __init__(self, profile: Optional[LLMProfile] = None,
                 config: Optional[LLMAppConfig] = None, *, secret_store=None):
        self.profile = profile or create_profile_from_config(config or LLMAppConfig())
        self.adapter = get_provider_adapter(self.profile.provider)
        self.secret_store = secret_store
        self._scope = CancellationScope()
        self._transport = None
        self._canceled = False
        self._owner_resources = ResourceLedger()
        self.execution_context = None

    def cancel(self):
        self._canceled = True
        self._scope.cancel()
        if self._transport is not None:
            self._transport.cancel()

    @property
    def is_canceled(self):
        return self._canceled

    def stream_chat(self, request: LLMRequest, on_chunk=None, on_thinking=None,
                    on_tool=None, cancel_event=None) -> LLMResponse:
        self._canceled = False
        self._scope = CancellationScope(cancel_event)
        provider = request.provider_override or self.profile.provider
        base_url = request.base_url or self.profile.base_url
        key = request.api_key
        if not key:
            store = self.secret_store if self.secret_store is not None else get_secret_store()
            key = store.get_api_key(provider, base_url)
        settings = ModelSettings(
            provider=provider, base_url=base_url, model=request.model, api_key=key,
            api_protocol=getattr(request, 'api_protocol', 'openai'),
            temperature=request.temperature, max_output_tokens=request.max_tokens or 32768,
            reasoning_effort=request.effort.value, thinking_enabled=request.effort.value != 'off',
            system_prompt='',
        )
        # The caller owns its request context; do not inject desktop instructions.
        transport = ProviderTransport(settings, context_preparer=lambda messages, tools: (messages, tools),
                                      profile=CompatibilityProfile.SINGLE_CALL_V1)
        self._transport = transport
        transport.scope = self._scope
        self.execution_context = ExecutionContext(owner_resources=self._owner_resources)
        self.execution_context.bind_cancellation(self._scope)
        transport.gateway.bind_execution_context(self.execution_context)
        self._scope.register(transport.cancel)
        turn = transport._stream_turn(request.messages, self._scope.event, tools=request.tools,
                                      on_reasoning=on_thinking, mark_length=False)
        assistant = {}
        parts = []
        protected_outcome = False
        advancing = False
        try:
            while True:
                try:
                    advancing = True
                    piece = next(turn)
                    advancing = False
                    parts.append(piece)
                    if on_chunk:
                        on_chunk(piece)
                except StopIteration as done:
                    # Keep callback StopIteration's legacy completion projection.
                    protected_outcome = not advancing
                    assistant = done.value or {}
                    break
        except BaseException:
            protected_outcome = True
            raise
        finally:
            try:
                close = getattr(turn, 'close', None)
                if close is not None:
                    close()
            except BaseException:
                # The session retains failed-close ownership; preserve the caller.
                if not protected_outcome:
                    raise
        self._canceled = self._scope.event.is_set()
        calls = assistant.get('tool_calls', [])
        if on_tool:
            for call in calls:
                on_tool(str(call.get('function', {}).get('arguments', '')))
        content = str(assistant.get('content', ''.join(parts)))
        reasoning = str(assistant.get('reasoning_content', ''))
        usage = transport.last_usage
        if usage is None:
            prompt_chars = sum(len(str(m.get('content', ''))) for m in request.messages)
            usage = TokenUsage(prompt_tokens=max(1, prompt_chars // 4),
                               completion_tokens=max(1, len(content) // 4),
                               reasoning_tokens=len(reasoning) // 4,
                               total_tokens=max(2, (prompt_chars + len(content) + len(reasoning)) // 4),
                               estimated=True)
        get_usage_tracker().record(role=request.role, usage=usage, model=request.model)
        return LLMResponse(content=content, reasoning=reasoning, tool_calls=calls, usage=usage,
                           finish_reason='canceled' if self._canceled else str(assistant.get('finish_reason', 'stop')))

    def chat(self, request):
        return self.stream_chat(request)
