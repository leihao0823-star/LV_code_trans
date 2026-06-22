"""Tests for Python body readability polish."""

from lv_trans.codegen.readability import polish_body_lines


def test_inline_single_use_into_output_list():
    raw = [
        "    x = a[0]",
        "    y = x * 6.28319",
        "    out = [x, y, 0.0]",
        "    return out",
    ]
    polished = polish_body_lines(raw)
    text = "\n".join(polished)
    assert "TWO_PI" in text
    assert "y = " not in text
    assert "x * TWO_PI" in text or "x*TWO_PI" in text
    assert "return out" in text
