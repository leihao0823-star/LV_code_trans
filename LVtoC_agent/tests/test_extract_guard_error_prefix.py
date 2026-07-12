"""check_after_extract 须拒绝 vi_advisor 的 'error:' 错误响应（NI Arrays 语料发现）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.bridge.extract_guard import check_after_extract


def test_rejects_error_prefixed_pseudo(tmp_path):
    vi = tmp_path / "Separate Array Values.vi"
    vi.write_bytes(b"")
    # 真实语料：vi_advisor 对循环依赖图返回 error: 开头的说明而非伪代码
    pseudo = (
        'error:\n"Not","Greater Than 0?","Tunnels",the wires of these nodes form a '
        "cycle, making these parts of the diagram interdependent, so each must wait "
        "for an input from the other and none can execute."
    )
    result = check_after_extract(vi, pseudo)
    assert not result.ok
    assert result.error is not None
    assert "error instead of pseudo" in result.error.message


def test_rejects_error_prefix_case_insensitive(tmp_path):
    vi = tmp_path / "X.vi"
    vi.write_bytes(b"")
    assert not check_after_extract(vi, "ERROR: something went wrong").ok
    assert not check_after_extract(vi, "Error : spaced colon").ok


def test_valid_pseudo_still_passes(tmp_path):
    vi = tmp_path / "Good.vi"
    vi.write_bytes(b"")
    pseudo = (
        "from viscriptpy import *\n"
        'VI=vi.VI("Good.vi")\n'
        "main_diagram=VI.diagram\n"
        "ter_01=1.0\n"
    )
    assert check_after_extract(vi, pseudo).ok


def test_error_substring_not_at_start_ok(tmp_path):
    """合法伪代码里出现 error 变量（非行首 error:）不应误判。"""
    vi = tmp_path / "Good.vi"
    vi.write_bytes(b"")
    pseudo = (
        "from viscriptpy import *\n"
        "error_out=ctl_error_in.t\n"
        "result=error_out\n"
    )
    assert check_after_extract(vi, pseudo).ok
