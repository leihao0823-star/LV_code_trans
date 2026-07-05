"""Tests for runtime auto-fix (guide section 7)."""

from lv_trans.pipeline.fix_retry import try_auto_fix


def test_fix_sdk_import():
    source = "from sdk.enums import Mode\nprint('ok')\n"
    run = {"stderr": "ModuleNotFoundError: No module named 'sdk'"}
    fixed = try_auto_fix(source, run)
    assert fixed
    assert "sys.path.insert" in fixed


def test_fix_ter_rename():
    source = "ter_324A = 1\nprint(ter_324A)\n"
    run = {"stderr": "NameError"}
    fixed = try_auto_fix(source, run)
    assert fixed
    assert "ter_324A" not in fixed
    assert "wire_1" in fixed
