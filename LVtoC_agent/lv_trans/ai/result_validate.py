"""步骤 1.11 — AI 结果合理性校验（指南 §4.2）。

未配置 AI 时回退规则检查（ter_* 残留、子VI签名、runtime）。
AI 只给结论，不直接改代码。
"""

from __future__ import annotations

import json
from typing import Any

_SYSTEM = """You validate LabVIEW-to-Python conversion quality.
Return JSON only: {"passed": true|false, "issues": ["..."], "confidence": 0.0-1.0}
Check: output count, subvi order, no ter_* names, enum/cluster completeness, runtime sanity."""


def ai_validate_conversion(
    *,
    vi_name: str,
    source: str,
    rule_checks: list[dict[str, Any]],
    pseudo_excerpt: str = "",
    ai_client=None,
) -> dict[str, Any]:
    """Run AI validation when client is configured; otherwise defer to rule checks."""
    base = {
        "passed": all(c.get("ok", False) for c in rule_checks),
        "issues": [c["item"] for c in rule_checks if not c.get("ok")],
        "source": "rules",
        "confidence": 0.0,
    }
    if ai_client is None:
        try:
            from ..ai.client import AiClient

            ai_client = AiClient()
        except ImportError:
            return base
    if not getattr(ai_client, "enabled", False):
        return base

    user = json.dumps(
        {
            "vi_name": vi_name,
            "rule_checks": rule_checks,
            "source_excerpt": source[:6000],
            "pseudo_excerpt": pseudo_excerpt[:3000],
        },
        ensure_ascii=False,
    )
    try:
        data = ai_client.chat_json(_SYSTEM, user)
    except Exception:
        return base
    if not isinstance(data, dict):
        return base
    return {
        "passed": bool(data.get("passed", base["passed"])),
        "issues": list(data.get("issues") or base["issues"]),
        "source": "ai",
        "confidence": float(data.get("confidence", 0.0)),
    }
