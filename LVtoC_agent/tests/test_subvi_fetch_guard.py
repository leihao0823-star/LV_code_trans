"""subVI signature fetch must not stall on missing paths / repeated failures."""

from __future__ import annotations

from lv_trans.ast.models import VI_AST
from lv_trans.pipeline.subvi_cache import ensure_subvi_signatures
from lv_trans.sdk import SDKLibrary


def test_skip_missing_vi_path_without_fetch():
    calls: list[str] = []

    def fetch(p: str) -> str:
        calls.append(p)
        return "Inputs:\n  a (Double)\n"

    ast = VI_AST(vi_path="x.vi", vi_name="x", subvi_dependencies=[r"D:\no_such\Missing.vi", "D:/x.vi"])
    pending = ensure_subvi_signatures(ast, SDKLibrary(), fetch_fn=fetch)
    assert len(pending) == 2
    assert calls == []


def test_stop_fetch_after_consecutive_failures():
    calls: list[str] = []

    def fetch(_p: str) -> str:
        calls.append(_p)
        return ""

    # Use non-.vi strings so missing-file short-circuit does not apply
    deps = [f"lib_dep_{i}" for i in range(6)]
    ast = VI_AST(vi_path="x.vi", vi_name="x", subvi_dependencies=deps)
    pending = ensure_subvi_signatures(ast, SDKLibrary(), fetch_fn=fetch, max_fetch_failures=3)
    assert len(pending) == 6
    assert len(calls) == 3
