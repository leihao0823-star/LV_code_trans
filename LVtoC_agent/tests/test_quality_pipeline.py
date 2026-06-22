"""Tests for Code Quality Pipeline."""

from lv_trans.quality.pipeline import run_pipeline
from lv_trans.semantic.document import SemanticDocument
from lv_trans.semantic.rule_frontend import SemanticBinding


def test_inline_single_use_into_output_list():
    raw = [
        "    x = a[0]",
        "    y = x * 6.28319",
        "    out = [x, y, 0.0]",
        "    return out",
    ]
    result = run_pipeline(raw, vi_name="test")
    text = "\n".join(result.lines)
    assert "TWO_PI" in text
    assert "y = " not in text
    assert "x * TWO_PI" in text or "x*TWO_PI" in text
    assert "return out" in text
    assert result.report["quality_score"] > 0


def test_semantic_l3_renames_ter_variables():
    semantic = SemanticDocument(
        vi_path="x.vi",
        vi_name="dfig",
        bindings=[
            SemanticBinding(
                id="ter_041C",
                semantic_name="base_frequency",
                confidence=0.92,
                source="ai",
            ),
        ],
        confidence=0.92,
    )
    raw = [
        "    ter_041C = para[6]",
        "    ter_0129 = ter_041C * 6.28319",
        "    para_out = [ter_041C, ter_0129]",
        "    return para_out",
    ]
    result = run_pipeline(raw, vi_name="dfig", semantic=semantic)
    text = "\n".join(result.lines)
    assert "base_frequency" in text
    assert "ter_041C" not in text
    assert result.report["semantic_hits"] >= 1
    assert result.report["semantic_name_ratio"] > 0
