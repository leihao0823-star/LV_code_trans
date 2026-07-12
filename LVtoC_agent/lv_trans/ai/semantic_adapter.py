"""Wire AiClient into semantic frontend."""

from __future__ import annotations

import json
from typing import List

from ..compat.normalizer import InternalFormat
from ..semantic.rule_frontend import SemanticBinding
from .client import AiClient


_SYSTEM = """You are a LabVIEW to Python/C migration expert.
Return JSON only: {"bindings":[{"id":"...","semantic_name":"...","description":"...","confidence":0.0-1.0,"algorithm":null|"PID"|"PLL"|"Park"|"Clarke"|"DFIG"}]}
Rename ter_* wires to meaningful snake_case names. Map constants like 6.28319 to 2*pi when appropriate."""


def make_ai_semantic_fn(client: AiClient | None = None):
    client = client or AiClient()

    def _fn(internal: InternalFormat) -> List[SemanticBinding]:
        if not client.enabled:
            return []
        user = json.dumps({
            "vi_name": internal.vi_name,
            "pseudo": internal.pseudo[:8000],
            "subvi_info": internal.subvi_info[:4000],
            "connector_pane": internal.connector_pane,
        }, ensure_ascii=False)
        # AI 是增强而非必需：任何失败（网络/超时/空响应/JSON解析/结构异常）
        # 都优雅回退到规则语义，绝不崩溃整个 VI 转换。
        # 此前只 catch RuntimeError，漏了 json.loads("") 的 JSONDecodeError(ValueError)。
        try:
            data = client.chat_json(_SYSTEM, user)
        except Exception:
            return []
        if not isinstance(data, dict):
            return []
        out: List[SemanticBinding] = []
        for b in data.get("bindings", []):
            out.append(SemanticBinding(
                id=b.get("id", ""),
                semantic_name=b.get("semantic_name", ""),
                description=b.get("description", ""),
                confidence=float(b.get("confidence", 0.7)),
                source="ai",
                algorithm=b.get("algorithm"),
                constant_value=b.get("constant_value"),
            ))
        return out

    return _fn
