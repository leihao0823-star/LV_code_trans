"""Inline temporaries used multiple times in output list only."""

from lv_trans.quality.pipeline import run_pipeline


def test_inline_multi_use_constant_into_output_list():
    raw = [
        "    z = 0.0",
        "    out = [z, z, z, 1.0]",
        "    return out",
    ]
    result = run_pipeline(raw, vi_name="test")
    text = "\n".join(result.lines)
    assert "z = " not in text
    assert text.count("0.0") >= 3
