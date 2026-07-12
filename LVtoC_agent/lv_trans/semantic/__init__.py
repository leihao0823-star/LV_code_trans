"""语义层：规则前端、参数校验、富化 AST、SemanticDocument 与 IR 合并。"""

from .document import (
    SemanticDocument,
    build_semantic_document,
    load_semantic_json,
    save_semantic_json,
)
from .enrich import EnrichedVI_AST, ParamFix, SemanticAnalyzer, ValidationReport
from .merge import apply_semantic_to_ir
from .rule_frontend import RuleSemanticResult, SemanticBinding, analyze_rules

__all__ = [
    "EnrichedVI_AST",
    "ParamFix",
    "RuleSemanticResult",
    "SemanticAnalyzer",
    "SemanticBinding",
    "SemanticDocument",
    "ValidationReport",
    "analyze_rules",
    "apply_semantic_to_ir",
    "build_semantic_document",
    "load_semantic_json",
    "save_semantic_json",
]
