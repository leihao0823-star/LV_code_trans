"""Non-sensitive user configuration management."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from lv_trans.llm.contracts import EffortLevel, ModelRole


def get_default_config_path() -> Path:
    env_path = os.environ.get("LV_AGENT_CONFIG_PATH")
    if env_path:
        return Path(env_path)
    return Path.home() / ".lvagent" / "config.json"


@dataclass
class RoleModelsConfig:
    main_agent: str = "glm-5"
    subvi_semantic_agent: str = "glm-5"
    code_optimizer_agent: str = "deepseek-V4-flash"
    review_agent: str = "deepseek-V4-pro"

    def get_role_model(self, role: ModelRole) -> str:
        if role == ModelRole.MAIN_AGENT:
            return self.main_agent
        elif role == ModelRole.SUBVI_SEMANTIC_AGENT:
            return self.subvi_semantic_agent
        elif role == ModelRole.CODE_OPTIMIZER_AGENT:
            return self.code_optimizer_agent
        elif role == ModelRole.REVIEW_AGENT:
            return self.review_agent
        return self.main_agent

    def set_role_model(self, role: ModelRole, model_name: str) -> None:
        if role == ModelRole.MAIN_AGENT:
            self.main_agent = model_name
        elif role == ModelRole.SUBVI_SEMANTIC_AGENT:
            self.subvi_semantic_agent = model_name
        elif role == ModelRole.CODE_OPTIMIZER_AGENT:
            self.code_optimizer_agent = model_name
        elif role == ModelRole.REVIEW_AGENT:
            self.review_agent = model_name


@dataclass
class LLMAppConfig:
    default_provider: str = "GLM"
    default_profile: str = "default"
    default_effort: EffortLevel = EffortLevel.OFF
    role_models: RoleModelsConfig = field(default_factory=RoleModelsConfig)
    max_concurrent_requests: int = 3
    max_concurrent_io: int = 2
    provider_endpoints: Dict[str, str] = field(
        default_factory=lambda: {
            "GLM": "https://open.bigmodel.cn/api/paas/v4",
            "DeepSeek": "https://api.deepseek.com/v1",
            "GPT": "https://api.openai.com/v1",
        }
    )
    token_budgets: Dict[str, int] = field(
        default_factory=lambda: {
            "max_tokens_per_request": 8192,
            "daily_budget": 500000,
        }
    )
    feature_flags: Dict[str, bool] = field(
        default_factory=lambda: {
            "enable_thinking_stream": True,
            "enable_tool_calling": True,
            "enable_semantic_agent": True,
        }
    )
    ui_preferences: Dict[str, Any] = field(
        default_factory=lambda: {
            "theme": "light",
            "font_size": 10,
            "show_thinking": True,
        }
    )

    @classmethod
    def load(cls, config_path: Optional[Path] = None) -> "LLMAppConfig":
        target_path = config_path or get_default_config_path()
        if not target_path.exists():
            instance = cls()
            instance.save(target_path)
            return instance
        try:
            with open(target_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return cls.from_dict(data)
        except Exception:
            return cls()

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "LLMAppConfig":
        if not isinstance(data, dict):
            return cls()

        role_data = data.get("role_models", {})
        role_cfg = RoleModelsConfig(
            main_agent=str(role_data.get("main_agent", "glm-5")),
            subvi_semantic_agent=str(role_data.get("subvi_semantic_agent", "glm-5")),
            code_optimizer_agent=str(role_data.get("code_optimizer_agent", "deepseek-V4-flash")),
            review_agent=str(role_data.get("review_agent", "deepseek-V4-pro")),
        )

        effort_raw = data.get("default_effort", "off")
        effort = EffortLevel.parse(str(effort_raw))

        endpoints = dict(data.get("provider_endpoints", {}))
        if not endpoints:
            endpoints = {
                "GLM": "https://open.bigmodel.cn/api/paas/v4",
                "DeepSeek": "https://api.deepseek.com/v1",
                "GPT": "https://api.openai.com/v1",
            }

        return cls(
            default_provider=str(data.get("default_provider", "GLM")),
            default_profile=str(data.get("default_profile", "default")),
            default_effort=effort,
            role_models=role_cfg,
            max_concurrent_requests=int(data.get("max_concurrent_requests", 3)),
            max_concurrent_io=int(data.get("max_concurrent_io", 2)),
            provider_endpoints=endpoints,
            token_budgets=dict(data.get("token_budgets", {})),
            feature_flags=dict(data.get("feature_flags", {})),
            ui_preferences=dict(data.get("ui_preferences", {})),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "default_provider": self.default_provider,
            "default_profile": self.default_profile,
            "default_effort": self.default_effort.value,
            "role_models": asdict(self.role_models),
            "max_concurrent_requests": self.max_concurrent_requests,
            "max_concurrent_io": self.max_concurrent_io,
            "provider_endpoints": self.provider_endpoints,
            "token_budgets": self.token_budgets,
            "feature_flags": self.feature_flags,
            "ui_preferences": self.ui_preferences,
        }

    def save(self, config_path: Optional[Path] = None) -> None:
        target_path = config_path or get_default_config_path()
        target_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            dir=str(target_path.parent),
            prefix="config_",
            suffix=".tmp",
        )
        try:
            with open(fd, "w", encoding="utf-8") as f:
                json.dump(self.to_dict(), f, indent=2, ensure_ascii=False)
            os.replace(tmp_path, str(target_path))
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise
