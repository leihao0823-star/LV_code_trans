"""Effectful, run-local Single VI frontend preparation; not a reusable cache."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from ..ast.models import VI_AST
from ..compat import InternalFormat, RawAdvisorOutput, normalize_advisor_output, parse_raw_output
from ..parser import PseudocodeParser
from ..sdk import SDKLibrary
from ..semantic import SemanticAnalyzer
from ..semantic.document import SemanticDocument, build_semantic_document
from ..semantic.enrich import EnrichedVI_AST, ParamFix, ValidationReport
from .subvi_cache import ensure_subvi_signatures, register_subvi_from_info


@dataclass
class PreparedVI:
    """One normalized frontend result, bound to the SDK used for this run."""

    raw: RawAdvisorOutput
    internal: InternalFormat
    ast: VI_AST
    fixes: dict[str, list[ParamFix]]
    report: ValidationReport
    var_semantics: dict[str, str]
    semantic_document: SemanticDocument
    enriched: EnrichedVI_AST
    pending_signatures: list[str]


def prepare_vi(
    vi_path: Path,
    pseudo: str,
    subvi_info: str,
    sdk: SDKLibrary,
    *,
    parser: Optional[PseudocodeParser] = None,
    semantic: Optional[SemanticAnalyzer] = None,
    fetch_fn: Optional[Callable[[str], str]] = None,
    ai_fn=None,
) -> PreparedVI:
    """Normalize once, register signatures, then verify/trace/bind/enrich once.

    Signature fetching and SDK enum/cluster registration belong here, never in
    the narrow IR builder. The caller supplies an explicitly authorized AI hook;
    this stage does not discover clients or reread configuration.
    """
    parser = parser if parser is not None else PseudocodeParser()
    semantic = semantic if semantic is not None else SemanticAnalyzer()
    raw = parse_raw_output(vi_path, pseudo, subvi_info)
    internal = normalize_advisor_output(raw)
    ast = parser.parse(vi_path, internal.pseudo)
    register_subvi_from_info(sdk, str(vi_path), internal.subvi_info)
    pending = ensure_subvi_signatures(ast, sdk, fetch_fn=fetch_fn)
    fixes, report = semantic.verify_params(ast, sdk)
    var_semantics = semantic.trace_variables(ast, sdk)
    semantic_document = build_semantic_document(
        internal, ai_fn=ai_fn, use_ai_if_configured=False,
    )
    var_semantics = semantic.apply_semantic_bindings(var_semantics, semantic_document.bindings)
    enriched = semantic.enrich(ast, fixes, var_semantics, sdk, report=report)
    return PreparedVI(
        raw=raw, internal=internal, ast=ast, fixes=fixes, report=report,
        var_semantics=var_semantics, semantic_document=semantic_document,
        enriched=enriched, pending_signatures=pending,
    )
