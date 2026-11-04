"""AI Semantic Frontend — LLM-ready with rule fallback and semantic merge."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, List

from ..compat.normalizer import InternalFormat
from ..registry.hashing import sha256_text
from .rule_frontend import SemanticBinding, analyze_rules
from ..common.output import write_output_text

SEMANTIC_VERSION = 1


class SemanticContribution(list):
    """List-compatible frontend contribution with explicit, non-sensitive outcome."""

    def __init__(self, bindings=(), outcome="empty"):
        super().__init__(bindings)
        self.outcome = outcome

    def to_dict(self):
        return {"outcome": self.outcome, "binding_count": len(self)}


@dataclass
class SemanticDocument:
    """Merged rule/AI semantic overlay for one VI (registry semantic_hash input).

    Attributes:
        vi_path / vi_name: Source identity.
        semantic_version: Schema epoch for stale checks.
        vi_mode: Optional pattern hint (function / state_machine / …).
        domain_terms: Domain phrases (DFIG, PLL, …) for capability routing.
        bindings: Per-wire/constant SemanticBinding list (rule ∪ AI, higher conf wins).
        algorithms: Deduped algorithm tags extracted from bindings.
        confidence: Aggregate binding confidence for strategy thresholds.
        sources: Provenance tags (``rule_frontend``, ``ai_semantic``, …).
    """

    vi_path: str
    vi_name: str
    semantic_version: int = SEMANTIC_VERSION
    vi_mode: str | None = None
    domain_terms: list[str] = field(default_factory=list)
    bindings: list[SemanticBinding] = field(default_factory=list)
    algorithms: list[str] = field(default_factory=list)
    confidence: float = 0.0
    sources: list[str] = field(default_factory=list)
    ai_contribution: dict = field(default_factory=lambda: {"outcome": "disabled", "binding_count": 0})

    @property
    def semantic_hash(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True, ensure_ascii=False, default=str)
        return sha256_text(payload)


AiSemanticFn = Callable[[InternalFormat], List[SemanticBinding]]


def build_semantic_document(
    internal: InternalFormat,
    *,
    ai_fn: AiSemanticFn | None = None,
    use_ai_if_configured: bool = False,
    facts_access=None,
) -> SemanticDocument:
    """
    Rule Frontend + optional AI Semantic Frontend → merged semantic document.

    AI inputs (via InternalFormat):
      pseudo, subvi_info, vi_name, connector_pane, diagram/terminal images

    ``use_ai_if_configured`` 默认 False：AI 策略由调用方（管线经
    resolve_ai_client）决策并通过 ai_fn 注入；若默认 True，上游显式
    use_ai=False 会被 ai_config.json 静默推翻并触发真实网络调用。
    仅独立脚本明确想"有配置就用AI"时才传 True。
    """
    rule_result = (analyze_rules(internal) if facts_access is None
                   else facts_access.semantic_rules(internal, analyze_rules))
    sources = ["rule_frontend"] if (rule_result.bindings or rule_result.domain_terms or rule_result.vi_mode_hint) else []
    bindings = list(rule_result.bindings)
    contribution = SemanticContribution(outcome="disabled")

    if ai_fn is None and use_ai_if_configured:
        try:
            from ..ai.client import AiClient
            from ..ai.semantic_adapter import make_ai_semantic_fn

            client = AiClient()
            if client.enabled:
                ai_fn = make_ai_semantic_fn(client)
        except ImportError:
            pass

    if ai_fn is not None:
        try:
            ai_bindings = ai_fn(internal)
            merged = _merge_bindings(bindings, ai_bindings)
            accepted = [b for b in merged if b not in bindings]
            outcome = getattr(ai_bindings, "outcome", "contributed" if accepted else "empty")
            if outcome == "contributed" and not accepted:
                outcome = "empty"
            contribution = SemanticContribution(accepted, outcome)
            bindings = merged
            if accepted:
                sources.append("ai_semantic")
        except Exception:
            contribution = SemanticContribution(outcome="failed")

    algorithms = sorted({b.algorithm for b in bindings if b.algorithm})
    confidence = _aggregate_confidence(bindings)
    vi_mode = rule_result.vi_mode_hint

    doc = SemanticDocument(
        vi_path=internal.vi_path,
        vi_name=internal.vi_name,
        vi_mode=vi_mode,
        domain_terms=sorted(set(rule_result.domain_terms)),
        bindings=bindings,
        algorithms=algorithms,
        confidence=confidence,
        sources=sources,
        ai_contribution=contribution.to_dict(),
    )
    return doc


def save_semantic_json(doc: SemanticDocument, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_output_text(path, json.dumps(asdict(doc), ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_semantic_json(path: Path) -> SemanticDocument:
    data = json.loads(path.read_text(encoding="utf-8"))
    bindings = [SemanticBinding(**b) for b in data.get("bindings", [])]
    return SemanticDocument(
        vi_path=data["vi_path"],
        vi_name=data["vi_name"],
        semantic_version=data.get("semantic_version", 1),
        vi_mode=data.get("vi_mode"),
        domain_terms=data.get("domain_terms", []),
        bindings=bindings,
        algorithms=data.get("algorithms", []),
        confidence=data.get("confidence", 0.0),
        sources=data.get("sources", []),
        ai_contribution=data.get("ai_contribution", {"outcome": "unknown", "binding_count": 0}),
    )


def _merge_bindings(rule: list[SemanticBinding], ai: list[SemanticBinding]) -> list[SemanticBinding]:
    merged: dict[str, SemanticBinding] = {b.id: b for b in rule}
    for b in ai:
        existing = merged.get(b.id)
        if existing is None or b.confidence > existing.confidence:
            merged[b.id] = b
    return list(merged.values())


def _aggregate_confidence(bindings: list[SemanticBinding]) -> float:
    if not bindings:
        return 0.0
    return round(sum(b.confidence for b in bindings) / len(bindings), 3)


def noop_ai_frontend(_internal: InternalFormat) -> list[SemanticBinding]:
    """Placeholder — wire to Cursor/LLM API here."""
    return []


_NATIVE_BUILD_SEMANTIC_DOCUMENT = build_semantic_document
_NATIVE_BUILD_SEMANTIC_DOCUMENT_CODE = build_semantic_document.__code__


from ..common.native_snapshot import capture_native_namespace as _capture_producer_records


_PRODUCER_RECORDS_NATIVE = _capture_producer_records({
    "__name__": __name__,
    "build_semantic_document": build_semantic_document,
    "SemanticDocument": SemanticDocument,
    "SemanticContribution": SemanticContribution,
})
_PRODUCER_RECORDS_NATIVE = (globals(),) + _PRODUCER_RECORDS_NATIVE[1:]
