"""Wire AiClient into semantic frontend with truthful contribution outcomes."""
from __future__ import annotations

import json
import math

from ..compat.normalizer import InternalFormat
from ..semantic.document import SemanticContribution
from ..semantic.rule_frontend import SemanticBinding
from .client import AiClient

_SYSTEM = """You are a LabVIEW to Python/C migration expert.
Return JSON only: {"bindings":[{"id":"...","semantic_name":"...","description":"...","confidence":0.0-1.0,"algorithm":null|"PID"|"PLL"|"Park"|"Clarke"|"DFIG"}]}
Suggest meaningful snake_case wire names. Preserve numeric source literals exactly;
never replace a rounded/calibration value with an exact mathematical constant."""


def make_ai_semantic_fn(client: AiClient | None = None):
    client = client if client is not None else AiClient()

    def _fn(internal: InternalFormat) -> SemanticContribution:
        if not client.enabled:
            return SemanticContribution(outcome="disabled")
        user = json.dumps({
            "vi_name": internal.vi_name,
            "pseudo": internal.pseudo[:8000],
            "subvi_info": internal.subvi_info[:4000],
            "connector_pane": internal.connector_pane,
        }, ensure_ascii=False)
        try:
            data = client.chat_json(_SYSTEM, user)
            if not isinstance(data, dict) or not isinstance(data.get("bindings", []), list):
                return SemanticContribution(outcome="failed")
            out = []
            for binding in data.get("bindings", []):
                if not isinstance(binding, dict):
                    return SemanticContribution(outcome="failed")
                if not binding.get("id") or not binding.get("semantic_name"):
                    continue
                confidence = float(binding.get("confidence", 0.7))
                if not math.isfinite(confidence) or not 0 <= confidence <= 1:
                    return SemanticContribution(outcome="failed")
                out.append(SemanticBinding(
                    id=binding["id"], semantic_name=binding["semantic_name"],
                    description=binding.get("description", ""), confidence=confidence,
                    source="ai", algorithm=binding.get("algorithm"),
                    # AI constant proposals are never a source of numeric truth.
                    constant_value=None,
                ))
            return SemanticContribution(out, "contributed" if out else "empty")
        except Exception:
            # Never persist provider exception details or credentials in provenance.
            return SemanticContribution(outcome="failed")

    return _fn


from ..common.native_snapshot import capture_native_namespace as _capture_ai_reentry
_AI_REENTRY_NATIVE = _capture_ai_reentry(globals())
