"""Phase 0 skeleton: common, session_manager, progress."""

from pathlib import Path

from lv_trans.batch.progress import ProgressTracker
from lv_trans.bridge.extract_errors import classify_message
from lv_trans.bridge.session_manager import StubSessionManager, ensure_session_after_error
from lv_trans.common.exceptions import ComTimeoutError, ExtractErrorCode
from lv_trans.common.timer import BatchTimer, format_duration


def test_extract_error_policy_com_timeout():
    err = ComTimeoutError("timed out", vi_path="x.vi", timeout_seconds=120)
    assert err.code == ExtractErrorCode.COM_TIMEOUT
    assert err.retryable is False
    assert err.session_valid is False


def test_classify_1099():
    err = classify_message("Error 1099 SubVI is not loaded", vi_path="a.vi")
    assert err.code == ExtractErrorCode.LV_1099
    assert err.session_valid is True


def test_classfactory_failure_is_com_disconnect():
    err = classify_message(
        "(-2147221231, 'ClassFactory 无法供应请求的类')",
        vi_path="last.vi",
    )

    assert err.code == ExtractErrorCode.COM_DISCONNECTED
    assert err.retryable is True
    assert err.session_valid is False


def test_stub_session_manager_restart():
    mgr = StubSessionManager(connect_fn=lambda: "2020 SP1")
    s1 = mgr.acquire()
    assert s1.version == "2020 SP1"
    s2 = mgr.restart("COM_TIMEOUT")
    assert s2.restart_count == 1
    assert mgr.session_valid is True


def test_ensure_session_after_com_timeout():
    mgr = StubSessionManager()
    mgr.acquire()
    err = ComTimeoutError("timeout")
    ensure_session_after_error(mgr, err)
    assert mgr.session is not None
    assert mgr.session.restart_count >= 1


def test_progress_tracker_prints(capsys):
    p = ProgressTracker(phase="extract", total=2, enabled=True, show_eta=False)
    p.start_vi(Path("a.vi"))
    p.finish_vi("SUCCESS", duration_seconds=1.0)
    out = capsys.readouterr().out
    assert "EXTRACT" in out
    assert "a.vi" in out


def test_batch_timer_eta():
    t = BatchTimer(total_items=10)
    for _ in range(3):
        t.mark_done(2.0)
    assert t.eta_seconds() is not None
    assert format_duration(125) == "2m5s"
