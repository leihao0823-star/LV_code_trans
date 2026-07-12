"""Call-site inferred signatures for missing-on-disk subVIs."""

from __future__ import annotations

from pathlib import Path

from lv_trans.ast.models import OpKind, OpNode, VI_AST
from lv_trans.pipeline.subvi_cache import (
    ensure_subvi_signatures,
    infer_signature_from_call,
)
from lv_trans.sdk import SDKLibrary


def test_infer_signature_from_call_parses_args_and_returns():
    line = (
        'circuit_element,Next_Edge_index=vibridge.subvi('
        r'"D:/missing/StarSim_Trans_ComponentsBundel.vi",type,From,To,tree_edge)'
    )
    sig = infer_signature_from_call(
        r"D:/missing/StarSim_Trans_ComponentsBundel.vi",
        ["circuit_element", "Next_Edge_index"],
        line,
    )
    assert sig.description == "inferred_from_call_site"
    assert [p.name for p in sig.params] == ["type", "From", "To", "tree_edge"]
    assert [r.name for r in sig.returns] == ["circuit_element", "Next_Edge_index"]


def test_ensure_infers_when_vi_missing_on_disk():
    missing = r"D:/code/Agent/LV_code_trans/Source_code/DOES_NOT_EXIST/Bundel.vi"
    assert not Path(missing).is_file()
    ast = VI_AST(vi_path="caller.vi", vi_name="caller")
    ast.operations.append(
        OpNode(
            op_kind=OpKind.SUBVI_CALL,
            source_line=f'a,b=vibridge.subvi(r"{missing}",x,y)',
            result_vars=["a", "b"],
            attrs={"callee_path": missing},
        )
    )
    ast.subvi_dependencies = [missing]
    sdk = SDKLibrary()
    pending = ensure_subvi_signatures(ast, sdk, fetch_fn=None)
    assert pending == []
    sig = sdk.get_subvi_signature(missing)
    assert sig is not None
    assert sig.description == "inferred_from_call_site"
    assert [r.name for r in sig.returns] == ["a", "b"]
    assert [p.name for p in sig.params] == ["x", "y"]


def test_ensure_infers_offline_even_if_file_exists(tmp_path: Path):
    """Fixture mode has fetch_fn=None; existing but unfetched deps still need a sig."""
    vi = tmp_path / "Bundel.vi"
    vi.write_bytes(b"")
    ast = VI_AST(vi_path="caller.vi", vi_name="caller")
    ast.operations.append(
        OpNode(
            op_kind=OpKind.SUBVI_CALL,
            source_line=f'out=vibridge.subvi(r"{vi}",inp)',
            result_vars=["out"],
            attrs={"callee_path": str(vi)},
        )
    )
    ast.subvi_dependencies = [str(vi)]
    sdk = SDKLibrary()
    pending = ensure_subvi_signatures(ast, sdk, fetch_fn=None)
    assert pending == []
    assert sdk.get_subvi_signature(str(vi)) is not None
