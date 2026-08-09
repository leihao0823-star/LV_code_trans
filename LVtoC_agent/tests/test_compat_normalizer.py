"""Advisor compatibility normalization regressions."""

from __future__ import annotations

from pathlib import Path

from lv_trans.compat.normalizer import normalize_advisor_output
from lv_trans.compat.raw_parser import parse_raw_output
from lv_trans.parser import PseudocodeParser


def _normalize(pseudo: str, subvi_info: str):
    return normalize_advisor_output(
        parse_raw_output(Path("D:/examples/Demo.vi"), pseudo, subvi_info)
    )


def test_connector_parser_preserves_multiword_and_untyped_names():
    internal = _normalize(
        "x = 1",
        """\
Inputs:
  temperature value (Double)
  free form input
Outputs:
  status flag (Boolean)
Input/Output: shared path (Path)
""",
    )

    assert internal.compat_version == 2
    assert internal.connector_pane == [
        {"direction": "input", "name": "temperature value", "type": "DBL"},
        {"direction": "input", "name": "free form input", "type": "Unknown"},
        {"direction": "output", "name": "status flag", "type": "Boolean"},
        {"direction": "input_output", "name": "shared path", "type": "Path"},
    ]


def test_pseudo_normalization_preserves_directives_and_evidence_comments():
    pseudo = """\
# Advisor-Version: 2020.1\r
#BASE_PATH: C:\\Program Files (x86)\\National Instruments\\LabVIEW 2020\r
result=vibridge.subvi(BASE_PATH+r"\\vi.lib\\Demo.vi", value)\r
"""
    internal = _normalize(pseudo, "")

    assert "# Advisor-Version: 2020.1" in internal.pseudo
    assert "#BASE_PATH:" in internal.pseudo
    ast = PseudocodeParser().parse(Path("D:/examples/Demo.vi"), internal.pseudo)
    assert ast.subvi_dependencies == [
        r"C:\Program Files (x86)\National Instruments\LabVIEW 2020\vi.lib\Demo.vi"
    ]
