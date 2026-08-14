"""Provider adapters for GLM, DeepSeek, GPT, and Custom endpoints."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from lv_trans.llm.contracts import (
    EffortLevel,
    LLMRequest,
    ModelDescriptor,
    ProviderType,
    TokenUsage,
    resolve_model_descriptor,
)

logger = logging.getLogger(__name__)


class BaseProviderAdapter:
    """Base interface for Provider API adapters."""

    def __init__(self, provider_type: ProviderType):
        self.provider_type = provider_type

    def build_headers(self, api_key: str) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def format_wire_model(self, model_name: str) -> str:
        desc = resolve_model_descriptor(model_name, self.provider_type.value)
        return desc.wire_id

    def build_payload(self, request: LLMRequest, stream: bool = True) -> Dict[str, Any]:
        wire_model = self.format_wire_model(request.model)
        payload: Dict[str, Any] = {
            "model": wire_model,
            "messages": request.messages,
            "stream": stream,
        }
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.max_tokens is not None and request.max_tokens > 0:
            payload["max_tokens"] = request.max_tokens
        if request.tools:
            payload["tools"] = request.tools

        self.apply_effort_mapping(payload, request.effort, request.model)
        return payload

    def apply_effort_mapping(
        self,
        payload: Dict[str, Any],
        effort: EffortLevel,
        model_name: str,
    ) -> None:
        """Map abstract EffortLevel to wire parameters for this provider."""
        # Base implementation does nothing if effort is OFF
        pass

    def parse_sse_delta(
        self, delta: Dict[str, Any]
    ) -> Tuple[Optional[str], Optional[str], Optional[List[Dict[str, Any]]]]:
        """Parse SSE delta dictionary into (content_chunk, reasoning_chunk, tool_calls)."""
        content = delta.get("content")
        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        tool_calls = delta.get("tool_calls")
        return content, reasoning, tool_calls

    def parse_usage(self, usage_data: Optional[Dict[str, Any]]) -> TokenUsage:
        if not isinstance(usage_data, dict):
            return TokenUsage()
        prompt_tokens = int(usage_data.get("prompt_tokens") or 0)
        completion_tokens = int(usage_data.get("completion_tokens") or 0)
        total_tokens = int(usage_data.get("total_tokens") or (prompt_tokens + completion_tokens))

        reasoning_tokens = 0
        comp_details = usage_data.get("completion_tokens_details")
        if isinstance(comp_details, dict):
            reasoning_tokens = int(comp_details.get("reasoning_tokens") or 0)

        cached_tokens = 0
        prompt_details = usage_data.get("prompt_tokens_details")
        if isinstance(prompt_details, dict):
            cached_tokens = int(prompt_details.get("cached_tokens") or 0)

        return TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            reasoning_tokens=reasoning_tokens,
            cached_tokens=cached_tokens,
            total_tokens=total_tokens,
            estimated=False,
        )


# GLM thinking 推理 token 预算分档：effort 级别 → budget_tokens。
# 原先 LOW/MEDIUM/HIGH/XHIGH 四档都坍缩成 {"type":"enabled"}，effort 选择形同
# 虚设（"退化"）。这里用 budget_tokens 把四档拉开，未命中时回退到 MEDIUM。
_GLM_THINKING_BUDGETS: Dict[EffortLevel, int] = {
    EffortLevel.LOW: 2048,
    EffortLevel.MEDIUM: 4096,
    EffortLevel.HIGH: 8192,
    EffortLevel.XHIGH: 16384,
}


class GLMProviderAdapter(BaseProviderAdapter):
    """Adapter for Zhipu AI GLM series."""

    def __init__(self):
        super().__init__(ProviderType.GLM)

    def apply_effort_mapping(
        self,
        payload: Dict[str, Any],
        effort: EffortLevel,
        model_name: str,
    ) -> None:
        if effort == EffortLevel.OFF:
            return
        # 用 budget_tokens 区分 effort 级别，避免四档坍缩成同一个 enabled。
        budget = _GLM_THINKING_BUDGETS.get(effort, _GLM_THINKING_BUDGETS[EffortLevel.MEDIUM])
        payload["thinking"] = {"type": "enabled", "budget_tokens": budget}


class DeepSeekProviderAdapter(BaseProviderAdapter):
    """Adapter for DeepSeek V4 / Flash / Pro series."""

    def __init__(self):
        super().__init__(ProviderType.DEEPSEEK)

    def apply_effort_mapping(
        self,
        payload: Dict[str, Any],
        effort: EffortLevel,
        model_name: str,
    ) -> None:
        if effort == EffortLevel.OFF:
            return
        # DeepSeek reasoner (pro) uses reasoning_content automatically
        # Effort levels adjust temperature or max_tokens appropriately
        if effort == EffortLevel.LOW:
            payload["temperature"] = 0.5
        elif effort in (EffortLevel.HIGH, EffortLevel.XHIGH):
            payload["temperature"] = 0.7

    def parse_sse_delta(
        self, delta: Dict[str, Any]
    ) -> Tuple[Optional[str], Optional[str], Optional[List[Dict[str, Any]]]]:
        content = delta.get("content")
        reasoning = delta.get("reasoning_content")
        tool_calls = delta.get("tool_calls")
        return content, reasoning, tool_calls


class GPTProviderAdapter(BaseProviderAdapter):
    """Adapter for OpenAI GPT series."""

    def __init__(self):
        super().__init__(ProviderType.GPT)

    def apply_effort_mapping(
        self,
        payload: Dict[str, Any],
        effort: EffortLevel,
        model_name: str,
    ) -> None:
        if effort == EffortLevel.OFF:
            return
        # OpenAI reasoning_effort field for reasoning models (low, medium, high)
        if effort in (EffortLevel.LOW, EffortLevel.MEDIUM, EffortLevel.HIGH):
            payload["reasoning_effort"] = effort.value
        elif effort == EffortLevel.XHIGH:
            payload["reasoning_effort"] = "high"


class CustomProviderAdapter(BaseProviderAdapter):
    """Adapter for custom OpenAI-compatible endpoints."""

    def __init__(self):
        super().__init__(ProviderType.CUSTOM)


_PROVIDERS: Dict[ProviderType, BaseProviderAdapter] = {
    ProviderType.GLM: GLMProviderAdapter(),
    ProviderType.DEEPSEEK: DeepSeekProviderAdapter(),
    ProviderType.GPT: GPTProviderAdapter(),
    ProviderType.CUSTOM: CustomProviderAdapter(),
}


def get_provider_adapter(provider: str) -> BaseProviderAdapter:
    p_clean = (provider or "glm").strip().lower()
    for p_type, adapter in _PROVIDERS.items():
        if p_type.value == p_clean:
            return adapter
    return _PROVIDERS[ProviderType.CUSTOM]
