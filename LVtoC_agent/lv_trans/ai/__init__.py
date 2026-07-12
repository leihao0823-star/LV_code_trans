"""AI 辅助层：配置、HTTP 客户端、语义补全适配器、转换结果校验。"""

from .client import AiClient, AiConfig
from .semantic_adapter import make_ai_semantic_fn
from .service import default_ai_config, resolve_ai_client

__all__ = [
    "AiClient",
    "AiConfig",
    "default_ai_config",
    "make_ai_semantic_fn",
    "resolve_ai_client",
]
