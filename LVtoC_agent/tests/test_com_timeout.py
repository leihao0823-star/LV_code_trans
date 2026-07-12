"""COM Run timeout — abort hung vi_advisor calls."""

from __future__ import annotations

import time

import pytest

from lv_trans.bridge.client import run_vi_with_timeout
from lv_trans.common.exceptions import ComTimeoutError, ExtractErrorCode


class _SlowVi:
    def __init__(self, sleep_s: float):
        self.sleep_s = sleep_s
        self.aborted = False

    def Run(self, _async: bool = False) -> None:
        time.sleep(self.sleep_s)

    def Abort(self) -> None:
        self.aborted = True


def test_run_vi_with_timeout_raises_and_aborts():
    vi = _SlowVi(2.0)
    with pytest.raises(ComTimeoutError) as ei:
        run_vi_with_timeout(vi, 0.3)
    assert ei.value.code == ExtractErrorCode.COM_TIMEOUT
    assert vi.aborted is True


def test_run_vi_with_timeout_success():
    vi = _SlowVi(0.05)
    run_vi_with_timeout(vi, 2.0)
    assert vi.aborted is False


def test_call_with_timeout_covers_pre_run_hang():
    from lv_trans.bridge.client import call_with_timeout

    def hang():
        time.sleep(2.0)
        return "ok"

    with pytest.raises(ComTimeoutError):
        call_with_timeout(hang, 0.25, label="connect")

