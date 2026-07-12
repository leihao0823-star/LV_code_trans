"""Index-alias ter_* wires must rename (not skip) for no_ter_residual."""

from __future__ import annotations

from lv_trans.quality.naming import rename_terminals
from lv_trans.quality.stmt import emit_lines, parse_lines


def test_rename_index_alias_ters():
    lines = [
        "    ter_041C = para[1]",
        "    ter_02D8 = para[2]",
        "    return ter_041C, ter_02D8",
    ]
    stmts = parse_lines(lines)
    out, stats = rename_terminals(stmts)
    emitted = "\n".join(emit_lines(out))
    assert "ter_041C" not in emitted
    assert "ter_02D8" not in emitted
    assert "para_1" in emitted
    assert "para_2" in emitted
    assert stats.renamed
