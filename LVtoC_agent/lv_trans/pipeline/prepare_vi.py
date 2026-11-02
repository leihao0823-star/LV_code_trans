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
from ..semantic.document import (SemanticDocument, build_semantic_document,
                                 _NATIVE_BUILD_SEMANTIC_DOCUMENT,
                                 _NATIVE_BUILD_SEMANTIC_DOCUMENT_CODE)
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
    facts_access=None,
) -> PreparedVI:
    from ..application.materials import _producer_call, _producer_frontend_inputs
    from ..ir.source_ledger import check_frontend, active_profile, check_normalization
    check_frontend(pseudo, ai_fn=ai_fn)
    if active_profile() is not None:
        prepared = _producer_native_prepare_vi(vi_path, pseudo, subvi_info, sdk, parser=parser,
            semantic=semantic, fetch_fn=fetch_fn, ai_fn=ai_fn, facts_access=facts_access)
        check_normalization(pseudo, prepared.internal.pseudo)
        from dataclasses import replace
        prepared.internal = replace(prepared.internal, pseudo=pseudo)
        return prepared
    return _producer_call('single.frontend',
        lambda: _producer_native_prepare_vi(vi_path, pseudo, subvi_info, sdk, parser=parser, semantic=semantic, fetch_fn=fetch_fn, ai_fn=ai_fn, facts_access=facts_access),
        lambda: _producer_frontend_inputs(vi_path, pseudo, subvi_info, sdk, parser, semantic, ai_fn is not None, fetch_fn is not None),
        lambda value: dict(result=value, sdk_after=sdk),
    )


def _producer_native_prepare_vi(
    vi_path: Path,
    pseudo: str,
    subvi_info: str,
    sdk: SDKLibrary,
    *,
    parser: Optional[PseudocodeParser] = None,
    semantic: Optional[SemanticAnalyzer] = None,
    fetch_fn: Optional[Callable[[str], str]] = None,
    ai_fn=None,
    facts_access=None,
) -> PreparedVI:
    """Normalize once, register signatures, then verify/trace/bind/enrich once.

    Signature fetching and SDK enum/cluster registration belong here, never in
    the narrow IR builder. The caller supplies an explicitly authorized AI hook;
    this stage does not discover clients or reread configuration.
    """
    parser = parser if parser is not None else PseudocodeParser()
    semantic = semantic if semantic is not None else SemanticAnalyzer()
    raw = parse_raw_output(vi_path, pseudo, subvi_info)
    internal = (normalize_advisor_output(raw) if facts_access is None
                else facts_access.normalize(raw, normalize_advisor_output))
    ast = (parser.parse(vi_path, internal.pseudo) if facts_access is None
           else facts_access.parse(parser, vi_path, internal.pseudo))
    register_subvi_from_info(sdk, str(vi_path), internal.subvi_info)
    pending = ensure_subvi_signatures(ast, sdk, fetch_fn=fetch_fn)
    fixes, report = semantic.verify_params(ast, sdk)
    var_semantics = semantic.trace_variables(ast, sdk)
    semantic_document = build_semantic_document(
        internal, ai_fn=ai_fn, use_ai_if_configured=False,
        **({"facts_access": facts_access}
           if build_semantic_document is _NATIVE_BUILD_SEMANTIC_DOCUMENT
           and build_semantic_document.__code__ is _NATIVE_BUILD_SEMANTIC_DOCUMENT_CODE else {}),
    )
    var_semantics = semantic.apply_semantic_bindings(var_semantics, semantic_document.bindings)
    enriched = semantic.enrich(ast, fixes, var_semantics, sdk, report=report)
    return PreparedVI(
        raw=raw, internal=internal, ast=ast, fixes=fixes, report=report,
        var_semantics=var_semantics, semantic_document=semantic_document,
        enriched=enriched, pending_signatures=pending,
    )


_NATIVE_PREPARE_VI = prepare_vi


from ..common.native_snapshot import capture_native_namespace as _capture_producer_records

_PRODUCER_RECORDS_NATIVE = _capture_producer_records({
    "__name__": __name__,
    "prepare_vi": prepare_vi,
    "_producer_native_prepare_vi": _producer_native_prepare_vi,
    "parse_raw_output": parse_raw_output,
    "normalize_advisor_output": normalize_advisor_output,
    "register_subvi_from_info": register_subvi_from_info,
    "ensure_subvi_signatures": ensure_subvi_signatures,
    "build_semantic_document": build_semantic_document,
    "PreparedVI": PreparedVI,
    "PseudocodeParser": PseudocodeParser,
    "SemanticAnalyzer": SemanticAnalyzer,
})
_PRODUCER_RECORDS_NATIVE = (globals(),) + _PRODUCER_RECORDS_NATIVE[1:]
