"""ZigZag-like exprs must not leave ter_* after naming."""

from __future__ import annotations

from lv_trans.quality.naming import rename_terminals
from lv_trans.quality.stmt import emit_lines, parse_lines


def test_rename_abs_and_deg_to_rad():
    lines = [
        "    ter_01AA = abs(phase_shift)",
        "    ter_00AF = 3.14159/180.0",
        "    ter_0133 = sqrt_3p0*0.500000",
        "    ter_01B0 = ter_01AA*ter_00AF",
        "    return ter_01B0",
    ]
    out, stats = rename_terminals(parse_lines(lines))
    text = "\n".join(emit_lines(out))
    assert "ter_" not in text
    assert "abs_phase_shift" in text
    assert "deg_to_rad" in text
    assert stats.renamed
