"""Multi-model, effort, configuration and security key management subpackage."""

from importlib import import_module

_EXPORTS = {
    'LLMAppConfig': ('lv_trans.llm.config', 'LLMAppConfig'),
    'RoleModelsConfig': ('lv_trans.llm.config', 'RoleModelsConfig'),
    'get_default_config_path': ('lv_trans.llm.config', 'get_default_config_path'),
    'KNOWN_MODELS': ('lv_trans.llm.contracts', 'KNOWN_MODELS'),
    'MODEL_ALIASES': ('lv_trans.llm.contracts', 'MODEL_ALIASES'),
    'EffortLevel': ('lv_trans.llm.contracts', 'EffortLevel'),
    'LLMRequest': ('lv_trans.llm.contracts', 'LLMRequest'),
    'LLMResponse': ('lv_trans.llm.contracts', 'LLMResponse'),
    'ModelDescriptor': ('lv_trans.llm.contracts', 'ModelDescriptor'),
    'ModelRole': ('lv_trans.llm.contracts', 'ModelRole'),
    'ProviderType': ('lv_trans.llm.contracts', 'ProviderType'),
    'TokenUsage': ('lv_trans.llm.contracts', 'TokenUsage'),
    'resolve_model_descriptor': ('lv_trans.llm.contracts', 'resolve_model_descriptor'),
    'LLMProfile': ('lv_trans.llm.profiles', 'LLMProfile'),
    'create_profile_from_config': ('lv_trans.llm.profiles', 'create_profile_from_config'),
    'get_provider_adapter': ('lv_trans.llm.providers', 'get_provider_adapter'),
    'SecretStore': ('lv_trans.llm.secrets', 'SecretStore'),
    'get_secret_store': ('lv_trans.llm.secrets', 'get_secret_store'),
    'mask_key': ('lv_trans.llm.secrets', 'mask_key'),
    'UsageTracker': ('lv_trans.llm.usage', 'UsageTracker'),
    'get_usage_tracker': ('lv_trans.llm.usage', 'get_usage_tracker'),
    'CompatibleChatClient': ('lv_trans.llm.compatible_client', 'CompatibleChatClient'),
}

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


def __getattr__(name):
    if name not in _EXPORTS:
        raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))
    module_name, symbol = _EXPORTS[name]
    value = getattr(import_module(module_name, __name__), symbol)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
