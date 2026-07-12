"""batch_report.json 暴露 dialogs_dismissed（DialogGuard 无人值守可见性）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.batch.orchestrator import BatchResult


def test_batch_result_serializes_dialogs_dismissed():
    r = BatchResult(root="X", target="python", dialogs_dismissed=3)
    assert r.to_dict()["dialogs_dismissed"] == 3


def test_default_dialogs_dismissed_zero():
    assert BatchResult(root="X", target="python").to_dict()["dialogs_dismissed"] == 0


def test_dialogs_dismissed_count_no_guard(monkeypatch):
    # 守卫未启动（None）→ 0，不抛
    from lv_trans.bridge.client import ViAdvisorClient
    monkeypatch.setattr(ViAdvisorClient, "_dialog_guard", None, raising=False)
    assert BatchResult._dialogs_dismissed_count() == 0


def test_dialogs_dismissed_count_reads_guard(monkeypatch):
    from lv_trans.bridge.client import ViAdvisorClient

    class _FakeGuard:
        closed_count = 7

    monkeypatch.setattr(ViAdvisorClient, "_dialog_guard", _FakeGuard(), raising=False)
    assert BatchResult._dialogs_dismissed_count() == 7
