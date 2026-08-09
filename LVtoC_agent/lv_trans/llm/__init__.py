"""Multi-model, effort, configuration and security key management subpackage."""

from lv_trans.llm.config import LLMAppConfig, RoleModelsConfig, get_default_config_path
from lv_trans.llm.contracts import (
    KNOWN_MODELS,
    MODEL_ALIASES,
    EffortLevel,
    LLMRequest,
    LLMResponse,
    ModelDescriptor,
    ModelRole,
    ProviderType,
    TokenUsage,
    resolve_model_descriptor,
)
from lv_trans.llm.profiles import LLMProfile, create_profile_from_config
from lv_trans.llm.providers import get_provider_adapter
from lv_trans.llm.secrets import SecretStore, get_secret_store, mask_key
from lv_trans.llm.usage import UsageTracker, get_usage_tracker
from lv_trans.llm.compatible_client import CompatibleChatClient

__all__ = [
    "EffortLevel",
    "ModelRole",
    "ProviderType",
    "ModelDescriptor",
    "KNOWN_MODELS",
    "MODEL_ALIASES",
    "resolve_model_descriptor",
    "TokenUsage",
    "LLMRequest",
    "LLMResponse",
    "LLMAppConfig",
    "RoleModelsConfig",
    "get_default_config_path",
    "LLMProfile",
    "create_profile_from_config",
    "get_provider_adapter",
    "SecretStore",
    "get_secret_store",
    "mask_key",
    "UsageTracker",
    "get_usage_tracker",
    "CompatibleChatClient",
]
