"""Data models, enums and descriptors for multi-model LLM abstraction."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class EffortLevel(str, Enum):
    OFF = "off"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"

    @classmethod
    def parse(cls, value: Optional[str], default: "EffortLevel" = OFF) -> "EffortLevel":
        if not value:
            return default
        cleaned = str(value).strip().lower()
        for variant in cls:
            if variant.value == cleaned:
                return variant
        return default


class ModelRole(str, Enum):
    MAIN_AGENT = "main_agent"
    SUBVI_SEMANTIC_AGENT = "subvi_semantic_agent"
    CODE_OPTIMIZER_AGENT = "code_optimizer_agent"
    REVIEW_AGENT = "review_agent"


class ProviderType(str, Enum):
    GLM = "glm"
    DEEPSEEK = "deepseek"
    GPT = "gpt"
    CUSTOM = "custom"


@dataclass(frozen=True)
class ModelDescriptor:
    display_name: str
    wire_id: str
    provider: ProviderType
    supported_efforts: List[EffortLevel] = field(
        default_factory=lambda: [
            EffortLevel.OFF,
            EffortLevel.LOW,
            EffortLevel.MEDIUM,
            EffortLevel.HIGH,
            EffortLevel.XHIGH,
            EffortLevel.MAX,
        ]
    )
    supports_thinking: Optional[bool] = True
    supports_tools: Optional[bool] = True


KNOWN_MODELS: Dict[str, ModelDescriptor] = {
    "glm-5.3": ModelDescriptor(
        display_name="GLM-5.3",
        wire_id="glm-5.3",
        provider=ProviderType.GLM,
        supports_thinking=True,
    ),
    "glm-5": ModelDescriptor(
        display_name="GLM-5",
        wire_id="glm-5",
        provider=ProviderType.GLM,
        supports_thinking=True,
    ),
    "deepseek-flash": ModelDescriptor(
        display_name="DeepSeek-V4.1-Flash",
        wire_id="deepseek-flash",
        provider=ProviderType.DEEPSEEK,
        supported_efforts=[EffortLevel.OFF, EffortLevel.LOW, EffortLevel.HIGH, EffortLevel.MAX],
        supports_thinking=True,
    ),
    "deepseek-V4-flash": ModelDescriptor(
        display_name="DeepSeek-V4-Flash",
        wire_id="deepseek-v4-flash",
        provider=ProviderType.DEEPSEEK,
        supports_thinking=True,
    ),
    "deepseek-V4-pro": ModelDescriptor(
        display_name="DeepSeek-V4-Pro",
        wire_id="deepseek-v4-pro",
        provider=ProviderType.DEEPSEEK,
        supports_thinking=True,
    ),
    "gpt5.6-sol": ModelDescriptor(
        display_name="GPT-5.6-Sol",
        wire_id="gpt-5.6-sol",
        provider=ProviderType.GPT,
        supports_thinking=True,
    ),
}

MODEL_ALIASES: Dict[str, str] = {
    # GLM aliases
    "glm-5.3": "glm-5.3",
    "glm5.3": "glm-5.3",
    "glm-5.2": "glm-5",
    "glm-5": "glm-5",
    "glm-4": "glm-5",
    "glm": "glm-5",
    # DeepSeek Flash aliases
    "deepseek-v4-flash": "deepseek-V4-flash",
    "deepseek-chat": "deepseek-V4-flash",
    "deepseek-v3": "deepseek-V4-flash",
    "deepseek-flash": "deepseek-flash",
    # DeepSeek Pro aliases
    "deepseek-v4-pro": "deepseek-V4-pro",
    "deepseek-reasoner": "deepseek-V4-pro",
    "deepseek-r1": "deepseek-V4-pro",
    "deepseek-pro": "deepseek-V4-pro",
    # GPT aliases
    "gpt-5.2": "gpt5.6-sol",
    "gpt5.6-sol": "gpt5.6-sol",
    "gpt-5.6-sol": "gpt5.6-sol",
    "gpt-4o": "gpt5.6-sol",
    "gpt-5.6": "gpt5.6-sol",
}


def resolve_model_descriptor(raw_name: str, provider_hint: Optional[str] = None) -> ModelDescriptor:
    """Resolve a raw model string or alias to a concrete ModelDescriptor."""
    if provider_hint and provider_hint.strip().lower() == "custom":
        for descriptor in KNOWN_MODELS.values():
            if descriptor.wire_id == raw_name:
                return descriptor
        return ModelDescriptor(display_name=raw_name, wire_id=raw_name, provider=ProviderType.CUSTOM,
                               supports_thinking=None, supports_tools=None)
    cleaned = (raw_name or "").strip().lower()
    canonical_key = MODEL_ALIASES.get(cleaned)
    if canonical_key and canonical_key in KNOWN_MODELS:
        return KNOWN_MODELS[canonical_key]

    # Check direct match (case-insensitive)
    for key, desc in KNOWN_MODELS.items():
        if key.lower() == cleaned or desc.wire_id.lower() == cleaned:
            return desc

    # Fallback to custom descriptor
    p_type = ProviderType.CUSTOM
    if provider_hint:
        p_hint_lower = provider_hint.strip().lower()
        for p in ProviderType:
            if p.value == p_hint_lower:
                p_type = p
                break

    return ModelDescriptor(
        display_name=raw_name or "Custom-Model",
        wire_id=raw_name or "custom-model",
        provider=p_type,
        supports_thinking=None,
        supports_tools=None,
    )


@dataclass
class TokenUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    estimated: bool = False

    def add(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            estimated=self.estimated or other.estimated,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cached_tokens": self.cached_tokens,
            "total_tokens": self.total_tokens,
            "estimated": self.estimated,
        }


@dataclass
class LLMRequest:
    role: ModelRole = ModelRole.MAIN_AGENT
    model: str = "glm-5"
    messages: List[Dict[str, Any]] = field(default_factory=list)
    effort: EffortLevel = EffortLevel.OFF
    temperature: float = 0.7
    max_tokens: Optional[int] = None
    tools: Optional[List[Dict[str, Any]]] = None
    provider_override: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    api_protocol: str = "openai"


@dataclass
class LLMResponse:
    content: str = ""
    reasoning: str = ""
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    usage: TokenUsage = field(default_factory=TokenUsage)
    finish_reason: str = "stop"
    raw_payload: Optional[Dict[str, Any]] = None
