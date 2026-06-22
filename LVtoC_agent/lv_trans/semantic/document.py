"""AI Semantic Frontend — LLM-ready with rule fallback and semantic merge."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, List

from ..compat.normalizer import InternalFormat
from ..registry.hashing import sha256_text
from .rule_frontend import SemanticBinding, analyze_rules

SEMANTIC_VERSION = 1


@dataclass
class SemanticDocument:
    vi_path: str
    vi_name: str
    semantic_version: int = SEMANTIC_VERSION
    vi_mode: str | None = None
    domain_terms: list[str] = field(default_factory=list)
    bindings: list[SemanticBinding] = field(default_factory=list)
    algorithms: list[str] = field(default_factory=list)
    confidence: float = 0.0
    sources: list[str] = field(default_factory=list)

    @property
    def semantic_hash(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True, ensure_ascii=False, default=str)
        return sha256_text(payload)


AiSemanticFn = Callable[[InternalFormat], List[SemanticBinding]]


def build_semantic_document(
    internal: InternalFormat,
    *,
    ai_fn: AiSemanticFn | None = None,
    use_ai_if_configured: bool = True,
) -> SemanticDocument:
    """
    Rule Frontend + optional AI Semantic Frontend → merged semantic document.

    AI inputs (via InternalFormat):
      pseudo, subvi_info, vi_name, connector_pane, diagram/terminal images
    """
    rule_result = analyze_rules(internal)
    sources = ["rule_frontend"]
    bindings = list(rule_result.bindings)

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
        ai_bindings = ai_fn(internal)
        bindings = _merge_bindings(bindings, ai_bindings)
        sources.append("ai_semantic")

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
    )
    return doc


def save_semantic_json(doc: SemanticDocument, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(doc), ensure_ascii=False, indent=2), encoding="utf-8")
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
