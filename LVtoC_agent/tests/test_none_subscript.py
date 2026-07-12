"""Unavailable wires must not become ``None[i]`` after substitution."""

from __future__ import annotations

from lv_trans.lowering.symbols import substitute_unavailable
from lv_trans.pipeline.validate import validate_conversion_result


def test_substitute_unavailable_collapses_subscript():
    out = substitute_unavailable(
        "a, b, c = tmp_0037[6], tmp_0037[7], tmp_0037[8]",
        unavailable={"tmp_0037"},
    )
    assert "None[" not in out
    assert out == "a, b, c = None, None, None"


def test_substitute_unavailable_nested_subscript():
    out = substitute_unavailable("x = arr[0][1]", unavailable={"arr"})
    assert out == "x = None"


def test_inline_none_does_not_create_none_subscript():
    from lv_trans.quality.inline_singletons import inline_singletons
    from lv_trans.quality.stmt import parse_lines

    stmts = parse_lines(
        [
            "    tmp_0037 = None",
            "    a, b, c = tmp_0037[6], tmp_0037[7], tmp_0037[8]",
        ]
    )
    out = inline_singletons(stmts)
    text = "\n".join(f"{s.targets} = {s.expr}" for s in out)
    assert "None[" not in text
    assert "None, None, None" in text.replace(" ", "") or text.count("None") >= 3


def test_validation_flags_none_subscript():
    src = "def f():\n    a = None[6]\n    return a\n"
    check = validate_conversion_result(source=src, vi_name="F")
    by_item = {c["item"]: c["ok"] for c in check["checks"]}
    assert by_item["no_none_subscript"] is False
    assert check["result_ok"] is False
