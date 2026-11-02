"""Capability → Strategy → Pipeline scheduler."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum


class ConversionStrategy(str, Enum):
    STANDARD = "standard"           # rule IR + codegen
    AI_REQUIRED = "ai_required"     # dynamic call, variant-heavy
    MANUAL_REVIEW = "manual_review" # property node, unsupported
    NATIVE_WRAPPER = "native_wrapper"  # DAQ, TCP, DLL
    SEMANTIC_ENHANCED = "semantic_enhanced"  # domain VIs (DFIG, PLL, etc.)


class PipelineStage(str, Enum):
    COMPAT = "compat"
    SEMANTIC = "semantic"
    TYPED_IR = "typed_ir"
    OPTIMIZE = "optimize"
    GENERATE = "generate"
    GOLDEN = "golden"
    LLM_PATCH = "llm_patch"


_FEATURE_STRATEGY: list[tuple[str, str, ConversionStrategy]] = [
    (r"dynamic_call|open\s*vi\s*reference|invoke\s*node", "dynamic_call", ConversionStrategy.AI_REQUIRED),
    (r"variant", "variant", ConversionStrategy.AI_REQUIRED),
    (r"property\s*node|invoke\s*node", "property_node", ConversionStrategy.MANUAL_REVIEW),
    (r"\bdaq\b|nidaq|analog\s*input", "daq", ConversionStrategy.NATIVE_WRAPPER),
    (r"\btcp\b|tcp\s*listen|udp", "tcp", ConversionStrategy.NATIVE_WRAPPER),
    (r"\bdll\b|call\s*library|\.dll", "dll", ConversionStrategy.NATIVE_WRAPPER),
    (r"dfig|pmsg|mmc|pll|svpwm|park|clarke", "domain", ConversionStrategy.SEMANTIC_ENHANCED),
]

_PIPELINE_BY_STRATEGY: dict[ConversionStrategy, list[PipelineStage]] = {
    ConversionStrategy.STANDARD: [
        PipelineStage.COMPAT, PipelineStage.TYPED_IR, PipelineStage.OPTIMIZE,
        PipelineStage.GENERATE, PipelineStage.GOLDEN,
    ],
    ConversionStrategy.SEMANTIC_ENHANCED: [
        PipelineStage.COMPAT, PipelineStage.SEMANTIC, PipelineStage.TYPED_IR,
        PipelineStage.OPTIMIZE, PipelineStage.GENERATE, PipelineStage.GOLDEN,
    ],
    ConversionStrategy.AI_REQUIRED: [
        PipelineStage.COMPAT, PipelineStage.SEMANTIC, PipelineStage.TYPED_IR,
        PipelineStage.GENERATE, PipelineStage.GOLDEN, PipelineStage.LLM_PATCH,
    ],
    ConversionStrategy.MANUAL_REVIEW: [
        PipelineStage.COMPAT, PipelineStage.TYPED_IR, PipelineStage.GENERATE,
    ],
    ConversionStrategy.NATIVE_WRAPPER: [
        PipelineStage.COMPAT, PipelineStage.TYPED_IR, PipelineStage.GENERATE,
        PipelineStage.GOLDEN,
    ],
}


@dataclass
class ViCapabilityPlan:
    """Scheduler decision for one VI: which features → strategy → stages."""

    vi_key: str
    features: list[str] = field(default_factory=list)  # detected capability tags
    strategy: ConversionStrategy = ConversionStrategy.STANDARD
    pipeline: list[str] = field(default_factory=list)  # ordered PipelineStage values
    notes: str = ""  # human hint for AI / manual / native paths


def detect_features(pseudo: str, subvi_info: str) -> list[str]:
    blob = f"{pseudo}\n{subvi_info}".lower()
    found: list[str] = []
    for pat, name, _ in _FEATURE_STRATEGY:
        if re.search(pat, blob, re.IGNORECASE):
            found.append(name)
    return found


def resolve_strategy(features: list[str]) -> ConversionStrategy:
    priority = [
        (ConversionStrategy.MANUAL_REVIEW, {"property_node"}),
        (ConversionStrategy.AI_REQUIRED, {"dynamic_call", "variant"}),
        (ConversionStrategy.NATIVE_WRAPPER, {"daq", "tcp", "dll"}),
        (ConversionStrategy.SEMANTIC_ENHANCED, {"domain"}),
    ]
    feature_set = set(features)
    for strategy, triggers in priority:
        if feature_set & triggers:
            return strategy
    return ConversionStrategy.STANDARD


def build_vi_plan(vi_key: str, pseudo: str, subvi_info: str) -> ViCapabilityPlan:
    features = detect_features(pseudo, subvi_info)
    strategy = resolve_strategy(features)
    pipeline = [s.value for s in _PIPELINE_BY_STRATEGY[strategy]]
    notes = {
        ConversionStrategy.AI_REQUIRED: "Requires AI semantic + LLM patch",
        ConversionStrategy.MANUAL_REVIEW: "Flag for human review before deploy",
        ConversionStrategy.NATIVE_WRAPPER: "Generate native wrapper stubs (DAQ/TCP/DLL)",
        ConversionStrategy.SEMANTIC_ENHANCED: "Enable domain semantic frontend",
    }.get(strategy, "")
    return ViCapabilityPlan(vi_key=vi_key, features=features, strategy=strategy, pipeline=pipeline, notes=notes)


from ..common.native_snapshot import capture_native_namespace as _capture_producer_records

_PRODUCER_RECORDS_NATIVE = _capture_producer_records({
    "__name__": __name__,
    "ConversionStrategy": ConversionStrategy,
    "PipelineStage": PipelineStage,
    "ViCapabilityPlan": ViCapabilityPlan,
})
_PRODUCER_RECORDS_NATIVE = (globals(),) + _PRODUCER_RECORDS_NATIVE[1:]
