"""Rule-based semantic frontend (deterministic, no LLM)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..compat.normalizer import InternalFormat


@dataclass
class SemanticBinding:
    """One named semantic fact (wire, constant, domain/algo tag) with confidence."""

    id: str
    semantic_name: str
    description: str = ""
    confidence: float = 0.0
    source: str = "rule"
    algorithm: str | None = None
    constant_value: str | None = None


@dataclass
class RuleSemanticResult:
    """Deterministic analyze_rules output — seed for SemanticDocument merge."""

    vi_name: str
    vi_mode_hint: str | None = None
    bindings: list[SemanticBinding] = field(default_factory=list)
    domain_terms: list[str] = field(default_factory=list)


_KNOWN_CONSTANTS: dict[float, tuple[str, str, float]] = {
    6.283185307: ("TWO_PI", "2*pi", 0.92),
    3.141592654: ("PI", "pi", 0.92),
    1.414213562: ("SQRT2", "sqrt(2)", 0.85),
}

_DOMAIN_PATTERNS: list[tuple[str, str, float]] = [
    (r"\bdfig\b", "Double Fed Induction Generator", 0.88),
    (r"\bpmsg\b", "Permanent Magnet Synchronous Generator", 0.88),
    (r"\bmmc\b", "Modular Multilevel Converter", 0.85),
    (r"\bpll\b", "Phase Locked Loop", 0.90),
    (r"\bpark\b", "Park Transform", 0.90),
    (r"\bclarke\b", "Clarke Transform", 0.90),
    (r"\bsvpwm\b", "Space Vector PWM", 0.88),
    (r"\bpid\b", "PID Controller", 0.85),
    (r"\blcl\b", "LCL Filter", 0.82),
]

_ALGORITHM_PATTERNS: list[tuple[str, str, float]] = [
    (r"\bpll\b", "PLL", 0.88),
    (r"\bpid\b|\bpi\s+controller\b", "PID", 0.82),
    (r"\bpark\b", "Park", 0.88),
    (r"\bclarke\b", "Clarke", 0.88),
    (r"\bdfig\b", "DFIG", 0.85),
    (r"lookup\s*table|interpolat", "LookupTable", 0.75),
    (r"angular\s*freq|2\s*\*\s*pi", "AngularFrequency", 0.82),
]

_ASSIGN_RE = re.compile(
    r"\b(ter_[0-9A-Fa-f]+)\s*=\s*([0-9]+\.[0-9]+)\b",
    re.IGNORECASE,
)


def analyze_rules(internal: InternalFormat) -> RuleSemanticResult:
    """
    无 LLM 的语义前端：从伪代码/接口启发式命名、常量、领域与算法标签。

    产出 RuleSemanticResult（bindings + domain_terms + vi_mode_hint），供
    build_semantic_document 与可选 AI 结果按 confidence 合并。
    """
    blob = f"{internal.vi_name}\n{internal.pseudo}\n{internal.subvi_info}".lower()
    bindings: list[SemanticBinding] = []
    domain: list[str] = []

    seen_ids: set[str] = set()

    for m in _ASSIGN_RE.finditer(internal.pseudo):
        ter_id, num_str = m.group(1), m.group(2)
        val = float(num_str)
        sem_name = _infer_ter_name(ter_id, internal)
        const_binding = _constant_binding(val, num_str)
        bindings.append(SemanticBinding(
            id=ter_id,
            semantic_name=sem_name,
            description=f"Assigned from constant {num_str}",
            confidence=0.72 if const_binding else 0.58,
            source="rule",
            constant_value=const_binding.constant_value if const_binding else num_str,
        ))
        seen_ids.add(ter_id)
        if const_binding:
            bindings.append(const_binding)
            seen_ids.add(const_binding.id)

    for targets_blob, src in re.findall(
        r"([\w,\s]+)=\s*viarray\.index_array\(([^,\s)]+)",
        internal.pseudo,
        re.I,
    ):
        src = src.strip()
        if src.startswith("ter_"):
            continue
        param = _source_to_param_name(src, internal)
        for ter_id in re.findall(r"ter_[0-9A-Fa-f]+", targets_blob, re.I):
            if ter_id in seen_ids:
                continue
            bindings.append(SemanticBinding(
                id=ter_id,
                semantic_name=param,
                description=f"Slice of input {param}",
                confidence=0.85,
                source="rule",
            ))
            seen_ids.add(ter_id)

    for m in re.finditer(r"\b(ter_[0-9A-Fa-f]+)\b", internal.pseudo):
        ter_id = m.group(1)
        if ter_id in seen_ids:
            continue
        bindings.append(SemanticBinding(
            id=ter_id,
            semantic_name=_infer_ter_name(ter_id, internal),
            description="LabVIEW unnamed terminal",
            confidence=0.55,
            source="rule",
        ))
        seen_ids.add(ter_id)

    for m in re.finditer(r"\b([0-9]+\.[0-9]+)\b", internal.pseudo):
        num_str = m.group(1)
        if num_str in seen_ids:
            continue
        val = float(num_str)
        cb = _constant_binding(val, num_str)
        if cb:
            bindings.append(cb)
            seen_ids.add(num_str)

    for pat, term, conf in _DOMAIN_PATTERNS:
        if re.search(pat, blob, re.IGNORECASE):
            domain.append(term)
            bindings.append(SemanticBinding(
                id=term.replace(" ", "_").lower(),
                semantic_name=term.split()[0].lower(),
                description=term,
                confidence=conf,
                source="rule",
            ))

    for pat, algo, conf in _ALGORITHM_PATTERNS:
        if re.search(pat, blob, re.IGNORECASE):
            bindings.append(SemanticBinding(
                id=f"algo_{algo.lower()}",
                semantic_name=algo,
                description=f"Detected algorithm: {algo}",
                confidence=conf,
                source="rule",
                algorithm=algo,
            ))

    mode_hint = _infer_mode(blob)
    return RuleSemanticResult(vi_name=internal.vi_name, vi_mode_hint=mode_hint, bindings=bindings, domain_terms=domain)


def _constant_binding(val: float, num_str: str) -> SemanticBinding | None:
    for known, (name, desc, conf) in _KNOWN_CONSTANTS.items():
        if abs(val - known) < 1e-4:
            return SemanticBinding(
                id=num_str,
                semantic_name=name,
                description=desc,
                confidence=conf,
                source="rule",
                constant_value=desc,
            )
    return None


def _source_to_param_name(src: str, internal: InternalFormat) -> str:
    """Map ctl_Para.t / Para / inverse_matrix_ to connector-pane Python name."""
    src = src.replace(".t", "")
    if src.startswith("ctl_"):
        src = src[4:]
    clean = src.replace(" ", "_").lower().lstrip("_")
    for term in internal.connector_pane:
        name = term.get("name", "")
        if not name:
            continue
        term_py = name.lstrip("_").replace(" ", "_").lower()
        src_stem = re.sub(r"[^a-z0-9]", "", clean)
        term_stem = re.sub(r"[^a-z0-9]", "", term_py)
        if src_stem == term_stem or clean == term_py:
            return term_py
    return clean


def _infer_ter_name(ter_id: str, internal: InternalFormat) -> str:
    idx = ter_id.split("_")[-1].upper()
    for term in internal.connector_pane:
        name = term.get("name", "")
        if not name:
            continue
        clean = name.replace(" ", "_").lower()
        if idx in name.upper() or name.upper().endswith(idx):
            return clean
        if "base" in clean and "freq" in clean:
            return clean
    pane_blob = " ".join(t.get("name", "") for t in internal.connector_pane).lower()
    if "base" in pane_blob and "freq" in pane_blob:
        return "base_frequency"
    return f"wire_{idx.lower()}"


def _infer_mode(blob: str) -> str | None:
    if re.search(r"state\s*machine|init.*run.*stop", blob):
        return "state_machine"
    if re.search(r"action\s*engine|functional\s*global", blob):
        return "action_engine"
    if re.search(r"dfig|pmsg|mmc|pll|svpwm", blob):
        return "function"
    return None


from ..common.native_snapshot import capture_native_namespace as _capture_rule_native

_NATIVE_ANALYZE_RULES = analyze_rules
_RULE_RE_BINDINGS = tuple(
    (name, vars(re)[name], getattr(vars(re)[name], "__code__", None),
     getattr(vars(re)[name], "__defaults__", None),
     getattr(vars(re)[name], "__kwdefaults__", None))
    for name in ("findall", "finditer", "search", "sub", "_compile")
)
_RULE_RE_FLAGS = (re.I, re.IGNORECASE)
_RULE_NATIVE = _capture_rule_native(globals())
