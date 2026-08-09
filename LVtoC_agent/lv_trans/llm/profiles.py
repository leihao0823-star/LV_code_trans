"""Profile definitions for bundling provider, endpoint, model bindings and credentials."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Optional

from lv_trans.llm.config import LLMAppConfig, RoleModelsConfig
from lv_trans.llm.contracts import EffortLevel, ModelRole
from lv_trans.llm.secrets import get_secret_store


@dataclass
class LLMProfile:
    name: str = "default"
    provider: str = "GLM"
    base_url: str = "https://open.bigmodel.cn/api/paas/v4"
    role_models: RoleModelsConfig = field(default_factory=RoleModelsConfig)
    effort: EffortLevel = EffortLevel.OFF

    def get_api_key(self) -> str:
        """Fetch API key from secret store securely."""
        store = get_secret_store()
        return store.get_api_key(self.provider, self.base_url)

    def set_api_key(self, api_key: str) -> None:
        """Save API key into secret store securely."""
        store = get_secret_store()
        store.set_api_key(self.provider, api_key, self.base_url)

    def get_model_for_role(self, role: ModelRole) -> str:
        return self.role_models.get_role_model(role)


def create_profile_from_config(
    config: LLMAppConfig,
    profile_name: Optional[str] = None,
) -> LLMProfile:
    p_name = profile_name or config.default_profile
    provider = config.default_provider
    base_url = config.provider_endpoints.get(
        provider, "https://open.bigmodel.cn/api/paas/v4"
    )

    return LLMProfile(
        name=p_name,
        provider=provider,
        base_url=base_url,
        role_models=config.role_models,
        effort=config.default_effort,
    )
