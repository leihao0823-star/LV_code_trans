"""Python identifier sanitization from LabVIEW labels."""

from __future__ import annotations

from lv_trans.ir.types import LvType, LvTypeKind, Terminal, TerminalDirection
from lv_trans.types.type_system import sanitize_py_identifier, terminal_py_name, terminal_to_python


def test_sanitize_trailing_punct():
    assert sanitize_py_identifier("ABC-") == "abc_minus"
    assert sanitize_py_identifier("Y or Yg point out") == "y_or_yg_point_out"


def test_sanitize_keyword_and_digit():
    assert sanitize_py_identifier("from") == "from_"
    assert sanitize_py_identifier("3YYg") == "n_3yyg"


def test_terminal_abc_minus_valid_ident():
    t = Terminal(
        name="ABC-",
        direction=TerminalDirection.OUTPUT,
        lv_type=LvType(kind=LvTypeKind.ARRAY),
    )
    assert terminal_py_name(t) == "abc_minus"
    assert "abc-" not in terminal_to_python(t)
    assert terminal_to_python(t).startswith("abc_minus:")
