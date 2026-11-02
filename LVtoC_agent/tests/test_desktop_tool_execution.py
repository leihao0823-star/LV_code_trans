# Domain split from test_desktop_agent.py; original test bodies and final helper bindings retained.
from __future__ import annotations

import sys

from pathlib import Path

from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.batch.orchestrator import BatchResult

from lv_trans.bridge import labview_bitness

from lv_trans.bridge.client import (
    BlockingDialogError,
    OperationCanceledError,
    run_vi_async_with_polling,
    run_vi_with_timeout,
)

from lv_trans.common.exceptions import (
    ComDisconnectedError,
    ComTimeoutError,
    ExtractError,
    ExtractErrorCode,
)

from lv_trans.common.logger import set_log_file

from lv_trans.desktop_client import (
    CompatibleChatClient,
    MODEL_PROVIDER_PRESETS,
    ModelSettings,
    approval_candidate_vi_paths,
    assistant_message_from_payload,
    compact_messages,
    content_from_payload,
    fallback_conversion_target,
    labview_instability_reason,
    model_provider_preset,
    normalize_anthropic_endpoint,
    normalize_chat_endpoint,
    normalize_model_provider,
    persisted_tool_memory,
    remembered_subvi_paths,
    recently_operated_folder_paths,
    recently_operated_vi_paths,
    requests_complete_vi_analysis,
    tool_calls_from_message,
    upsert_persisted_tool_memory,
)

from lv_trans.desktop_client import (
    _CONTINUATION_TAIL_CHARS,
    _SECTION_STUB_HEADER,
    _collect_artifact_paths,
    _continuation_bridge_message,
    _fit_messages_to_budget,
    _is_refetchable_section,
    agent_may_analyze_discovered_subvis,
    agent_may_self_read,
    pending_subvi_reads,
)

from lv_trans.desktop_client import announces_pending_tool_work

from lv_trans.desktop_client import vi_access_instruction

from lv_trans.desktop_runtime import (
    desktop_runtime_problem,
    missing_desktop_modules,
)

from lv_trans.desktop_tools import (
    DesktopToolRegistry,
    discover_existing_subvi_paths,
    extract_vi_folder_paths,
    extract_vi_paths,
    requested_conversion_target,
    tool_result_text,
)

from lv_trans.desktop_tools import (
    VI_PERMISSION_ASK,
    VI_PERMISSION_AUTO,
    VI_PERMISSION_FULL,
    DesktopToolRegistry,
)

from lv_trans.desktop_tools import (
    VI_PERMISSION_AUTO,
    DesktopToolRegistry,
    _compact_model_value,
    build_pseudocode_outline,
    tool_result_text,
)

from lv_trans.desktop_tools import DesktopToolRegistry, VI_PERMISSION_AUTO

from lv_trans.desktop_tools import discover_existing_subvi_paths

from tempfile import TemporaryDirectory

from types import SimpleNamespace

from unittest.mock import patch

import json

import os

import pytest

import struct

import threading

import time

def _registry(mode, output_root):
    registry = DesktopToolRegistry(output_root=output_root)
    registry.set_user_approved_paths([], [])
    registry.authorize_from_messages([])
    registry.set_permission_mode(mode)
    return registry

class _FakeToolRegistry:
    def __init__(self):
        self.executed = []
        self.authorized = False

    def authorize_from_messages(self, _messages):
        self.authorized = True

    def schemas(self):
        return [{"type": "function", "function": {"name": "convert_vi"}}]

    def execute(self, name, arguments):
        self.executed.append((name, arguments))
        return {"tool": name, "ok": True, "source_file": "generated.py"}

def _fake_stream_turn(responses, captured=None):
    iterator = iter(responses)

    def stream_turn(messages, _stop_event, **kwargs):
        if captured is not None:
            captured.extend(messages)
        assistant = next(iterator)

        def generate():
            content = str(assistant.get("content", ""))
            if content and kwargs.get("emit_content", True):
                yield content
            return assistant

        return generate()

    return stream_turn

def _write_vis(tmp_path, names):
    paths = []
    for name in names:
        path = tmp_path / name
        path.write_bytes(b"RSRC")
        paths.append(path)
    return paths

def _ok_inspect_result(vi_path, agent=None):
    return {
        "tool": "inspect_vi",
        "vi_path": str(vi_path),
        "ok": True,
        "degraded": False,
        "errors": [],
        "error_codes": [],
        "pseudo_code": "x" * 50,
        "subvi_info": "",
        "pseudo_outline": [{"o": 0, "k": "control", "n": "a"}],
    }

def _timeout_inspect_result(vi_path, agent=None):
    return {
        "tool": "inspect_vi",
        "vi_path": str(vi_path),
        "ok": False,
        "degraded": False,
        "errors": ["LabVIEW COM get_labview_vi_content timed out after 120s"],
        "error_codes": ["COM_TIMEOUT"],
        "pseudo_code": "",
        "subvi_info": "",
        "pseudo_outline": [],
    }

def test_inspect_batch_retries_same_vi_then_continues_on_persistent_timeout(tmp_path):
    """VI#2 恒超时 → 重启后重试一次仍超时 → 放弃 VI#2，继续处理 VI#3。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["A.vi", "B.vi", "C.vi"])
    call_log = []

    def fake_inspect(vi_path, agent=None):
        call_log.append(vi_path.name)
        if vi_path.name == "B.vi":
            return _timeout_inspect_result(vi_path)
        return _ok_inspect_result(vi_path)

    restarts = []
    records_dir = tmp_path / "extract"
    records_dir.mkdir()
    with patch.object(registry, "_inspect_vi", side_effect=fake_inspect), patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        summaries, succeeded, degraded, failed, unstable = registry._inspect_vi_paths(
            vis, object(), records_dir=records_dir
        )

    # B 被重试一次（重启续跑 + 同 VI 重试），仍超时后放弃，C 仍被处理
    assert call_log == ["A.vi", "B.vi", "B.vi", "C.vi"]
    assert succeeded == 2
    assert failed == 1
    assert unstable is False
    assert len(restarts) == 1
    assert summaries[1]["ok"] is False
    # 会话性超时 → transient=True（文件本身没问题，可重试），与「文件不存在」区分
    assert summaries[1]["transient"] is True
    # outline 随摘要透出，让模型少翻页
    assert summaries[0]["pseudo_outline"] == [{"o": 0, "k": "control", "n": "a"}]

def test_inspect_batch_retry_succeeds_after_restart(tmp_path):
    """VI#2 首次超时 → 重启 → 重试成功：最终记为成功，不重复计数。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["A.vi", "B.vi", "C.vi"])
    call_log = []
    attempts = {}

    def fake_inspect(vi_path, agent=None):
        call_log.append(vi_path.name)
        if vi_path.name == "B.vi":
            attempts["B"] = attempts.get("B", 0) + 1
            if attempts["B"] == 1:
                return _timeout_inspect_result(vi_path)
        return _ok_inspect_result(vi_path)

    restarts = []
    records_dir = tmp_path / "extract"
    records_dir.mkdir()
    with patch.object(registry, "_inspect_vi", side_effect=fake_inspect), patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        summaries, succeeded, degraded, failed, unstable = registry._inspect_vi_paths(
            vis, object(), records_dir=records_dir
        )

    # B 重试一次即成功：三个 VI 全部成功，无失败
    assert call_log == ["A.vi", "B.vi", "B.vi", "C.vi"]
    assert succeeded == 3
    assert failed == 0
    assert unstable is False
    assert len(restarts) == 1
    assert summaries[1]["ok"] is True
    assert summaries[1]["transient"] is False
    assert len(summaries) == 3  # 每个 VI 只留一条最终摘要（不双计）

def test_inspect_batch_stops_after_restart_cap_exhausted(tmp_path, monkeypatch):
    """重启次数用尽后停止续跑，剩余 VI 如实标 SKIPPED_LABVIEW_UNSTABLE。"""

    monkeypatch.setenv("LV_TRANS_BATCH_MAX_RESTARTS", "1")
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["A.vi", "B.vi", "C.vi"])
    call_log = []

    def fake_inspect(vi_path, agent=None):
        call_log.append(vi_path.name)
        if vi_path.name == "C.vi":
            return _ok_inspect_result(vi_path)
        return _timeout_inspect_result(vi_path)

    restarts = []
    records_dir = tmp_path / "extract"
    records_dir.mkdir()
    with patch.object(registry, "_inspect_vi", side_effect=fake_inspect), patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        summaries, succeeded, degraded, failed, unstable = registry._inspect_vi_paths(
            vis, object(), records_dir=records_dir
        )

    # VI#A 超时→重启→重试 A 仍超时→放弃 A；预算(1)已被 A 耗尽→VI#B 仅尝试一次即超时、停批；C 跳过
    assert call_log == ["A.vi", "A.vi", "B.vi"]
    assert unstable is True
    assert len(restarts) == 1
    assert summaries[0]["ok"] is False
    assert summaries[0]["transient"] is True  # A
    assert summaries[1]["ok"] is False
    assert summaries[1]["transient"] is True  # B 尝试后超时（可重试性质）
    assert summaries[2]["ok"] is False
    assert summaries[2]["skipped_due_to_labview_instability"] is True  # C 跳过

def test_failed_path_summary_separates_missing_from_transient():
    """文件不存在/未授权属永久性(transient=False + error_codes)，区别于 COM 超时(transient=True)。"""
    from lv_trans.desktop_tools import DesktopToolRegistry

    missing = DesktopToolRegistry._failed_path_summary(
        "D:\\Ghost.vi", FileNotFoundError("VI 文件不存在：D:\\Ghost.vi")
    )
    assert missing["ok"] is False
    assert missing["error_codes"] == ["VI_NOT_FOUND"]
    assert missing["transient"] is False

    unauthorized = DesktopToolRegistry._failed_path_summary(
        "D:\\Locked.vi", PermissionError("VI 路径未获用户审批")
    )
    assert unauthorized["error_codes"] == ["VI_NOT_AUTHORIZED"]
    assert unauthorized["transient"] is False

def test_inspect_batch_does_not_retry_degraded_success(tmp_path):
    """ok=True 即使带 COM_TIMEOUT（get_subvi_info 超时但正文成功）也不进重试、不耗预算。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["A.vi", "B.vi", "C.vi", "D.vi"])
    call_log = []

    def fake_inspect(vi_path, agent=None):
        call_log.append(vi_path.name)
        # 正文成功但 connector pane 超时 → ok=True, degraded, error_codes=[COM_TIMEOUT]
        payload = _ok_inspect_result(vi_path)
        payload["degraded"] = True
        payload["error_codes"] = ["COM_TIMEOUT"]
        payload["errors"] = ["LabVIEW COM get_subvi_info timed out after 25s"]
        return payload

    restarts = []
    records_dir = tmp_path / "extract"
    records_dir.mkdir()
    with patch.object(registry, "_inspect_vi", side_effect=fake_inspect), patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        summaries, succeeded, degraded, failed, unstable = registry._inspect_vi_paths(
            vis, object(), records_dir=records_dir
        )

    # 每个 VI 只调一次、无重试、不耗重启预算；成功不计为 transient
    assert call_log == ["A.vi", "B.vi", "C.vi", "D.vi"]
    assert len(restarts) == 0
    assert succeeded == 4
    assert failed == 0
    assert unstable is False
    assert all(s["transient"] is False for s in summaries)

def test_convert_batch_detects_timed_out_without_error_codes(tmp_path):
    """convert 路径丢 error_codes，但错误文本含 'timed out' → 仍按会话性故障重启+重试。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["A.vi", "B.vi"])
    calls = []

    def fake_convert(vi_path, target, agent=None):
        calls.append(vi_path.name)
        if vi_path.name == "A.vi":
            return {
                "tool": "convert_vi",
                "vi_path": str(vi_path),
                "ok": False,
                "degraded": False,
                "errors": ["LabVIEW COM get_labview_vi_content timed out after 120s"],
                "validation": {},
            }
        return {
            "tool": "convert_vi",
            "vi_path": str(vi_path),
            "ok": True,
            "degraded": False,
            "errors": [],
            "validation": {"syntax_ok": True},
        }

    restarts = []
    records_dir = tmp_path / "extract"
    records_dir.mkdir()
    with patch.object(registry, "_convert_vi", side_effect=fake_convert), patch.object(
        registry,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    ):
        results, succeeded, degraded, failed, unstable = registry._convert_vi_paths(
            vis, object(), "python", progress_tool="convert_vi_batch"
        )

    # A 超时（仅 errors 含 'timed out'，无 error_codes）→ 重启+重试一次仍超时 → 放弃；B 仍处理
    assert calls == ["A.vi", "A.vi", "B.vi"]
    assert len(restarts) == 1
    assert unstable is False
    assert results[0]["ok"] is False
    assert results[0]["transient"] is True
    assert results[1]["ok"] is True

def test_labview_circuit_result_echoes_batch_vi_paths():
    """batch 工具被断路器短路时，合成结果应回显 vi_paths，避免丢失覆盖范围。"""
    from lv_trans.desktop_client import _labview_circuit_result

    batched = _labview_circuit_result(
        "inspect_vi_batch", {"vi_paths": ["D:/a.vi", "D:/b.vi"]}, "会话失效"
    )
    assert batched["vi_paths"] == ["D:/a.vi", "D:/b.vi"]
    assert batched["skipped_due_to_labview_instability"] is True

    single = _labview_circuit_result("inspect_vi", {"vi_path": "D:/a.vi"}, "会话失效")
    assert "vi_paths" not in single
    assert single["vi_path"] == "D:/a.vi"

def test_inspect_vi_batch_dispatch_returns_aggregate_report(tmp_path):
    """execute(inspect_vi_batch) 走单次服务端批调用，返回聚合报告（绕开逐 VI 断路器）。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["X.vi", "Y.vi"])

    with patch.object(registry, "_inspect_vi", side_effect=_ok_inspect_result):
        report = registry.execute(
            "inspect_vi_batch", {"vi_paths": [str(vis[0]), str(vis[1])]}
        )

    assert report["tool"] == "inspect_vi_batch"
    assert report["total_files"] == 2
    assert report["succeeded"] == 2
    assert report["failed"] == 0
    assert report["labview_circuit_open"] is False
    assert len(report["results"]) == 2
    assert report["results"][0]["pseudo_outline"] == [
        {"o": 0, "k": "control", "n": "a"}
    ]

def test_inspect_vi_batch_attaches_agent_parse_to_summaries(tmp_path):
    """与 inspect_vi_folder 对齐：batch 提取后附带确定性解析结果。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["X.vi", "Y.vi"])

    def parseable_result(vi_path, agent=None):
        payload = _ok_inspect_result(vi_path)
        payload["pseudo_code"] = "left=1\nright=2\nresult=left+right\n"
        return payload

    with patch.object(registry, "_inspect_vi", side_effect=parseable_result):
        report = registry.execute(
            "inspect_vi_batch", {"vi_paths": [str(vis[0]), str(vis[1])]}
        )

    assert report["parse_failed"] == 0
    assert report["ok"] is True
    assert Path(report["agent_report_file"]).is_file()
    for summary in report["results"]:
        assert summary["agent_parse"]["status"] == "succeeded"
        assert summary["degraded"] is False

def test_inspect_vi_batch_parse_failure_only_degrades(tmp_path):
    """解析失败只降级：计 parse_failed + degraded，不翻转提取 ok/succeeded。"""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    vis = _write_vis(tmp_path, ["X.vi", "Y.vi"])

    def blank_pseudo_result(vi_path, agent=None):
        payload = _ok_inspect_result(vi_path)
        # 提取"成功"（pseudo 非空 → ok=True）但内容全空白 → 确定性解析必失败
        payload["pseudo_code"] = "   "
        return payload

    with patch.object(registry, "_inspect_vi", side_effect=blank_pseudo_result):
        report = registry.execute(
            "inspect_vi_batch", {"vi_paths": [str(vis[0]), str(vis[1])]}
        )

    assert report["succeeded"] == 2  # 提取侧仍是成功
    assert report["failed"] == 0  # 不伪造提取失败
    assert report["parse_failed"] == 2
    assert report["ok"] is False
    assert report["degraded"] is True
    for summary in report["results"]:
        assert summary["ok"] is True
        assert summary["degraded"] is True
        assert summary["agent_parse"]["status"] == "failed"

def test_attempt_session_recovery_returns_true_on_healthy_restart(tmp_path):
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    registry.allow_process_restart = True
    restarts = []
    fake_client = SimpleNamespace(
        allow_process_restart=True,
        restart_labview=lambda reason: restarts.append(reason),
        session_valid=True,
        connect=lambda: "20.0",
        close=lambda: None,
    )
    with registry._active_client_lock:
        registry._active_client = fake_client
    try:
        assert registry.attempt_session_recovery() is True
    finally:
        with registry._active_client_lock:
            registry._active_client = None
    assert restarts == ["circuit-breaker recovery"]

def test_attempt_session_recovery_returns_false_when_still_unhealthy(tmp_path):
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    registry.allow_process_restart = True

    def connect_raises():
        raise RuntimeError("still down")

    fake_client = SimpleNamespace(
        allow_process_restart=True,
        restart_labview=lambda reason: None,
        session_valid=True,
        connect=connect_raises,
        close=lambda: None,
    )
    with registry._active_client_lock:
        registry._active_client = fake_client
    try:
        assert registry.attempt_session_recovery() is False
    finally:
        with registry._active_client_lock:
            registry._active_client = None

def test_agent_stream_resumes_com_calls_after_successful_session_recovery():
    """断路器置位后，会话成功重启即清空断路器，放行同轮后续 COM 调用。"""

    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    first_path = r"C:\Project\Recover.vi"
    second_path = r"C:\Project\Other.vi"

    class RecoverableRegistry(_FakeToolRegistry):
        permission_mode = "auto"

        def __init__(self):
            super().__init__()
            self.recovery_calls = 0

        @staticmethod
        def dialog_checkpoint():
            return 0

        def dialog_notices_since(self, index):
            return []

        def attempt_session_recovery(self):
            self.recovery_calls += 1
            return True

        def schemas(self):
            return [{"type": "function", "function": {"name": "inspect_vi"}}]

        def execute(self, name, arguments):
            self.executed.append((name, dict(arguments)))
            if len(self.executed) == 1:
                return {
                    "tool": name,
                    "ok": False,
                    "vi_path": arguments["vi_path"],
                    "errors": ["COM_TIMEOUT: timed out"],
                    "error_codes": ["COM_TIMEOUT"],
                    "pseudo_code": "",
                }
            return {
                "tool": name,
                "ok": True,
                "vi_path": arguments["vi_path"],
                "pseudo_code": "recovered",
            }

    registry = RecoverableRegistry()
    assistants = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "inspect_vi",
                        "arguments": json.dumps({"vi_path": first_path}),
                    },
                },
                {
                    "id": "c2",
                    "type": "function",
                    "function": {
                        "name": "inspect_vi",
                        "arguments": json.dumps({"vi_path": second_path}),
                    },
                },
            ],
        },
        {"role": "assistant", "content": "两次读取都已执行"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "继续解析"}],
                threading.Event(),
                registry,
            )
        )

    # 两次 inspect_vi 都真正执行（第二次未被粘性断路器短路）
    assert len(registry.executed) == 2
    assert registry.recovery_calls >= 1
    assert "两次读取都已执行" in text

def test_runtime_does_not_probe_tkinter():
    seen = []

    def import_module(name):
        seen.append(name)
        if name == "tkinter":
            raise ModuleNotFoundError(name)
        return object()

    with patch("lv_trans.desktop_runtime.importlib.import_module", side_effect=import_module):
        assert missing_desktop_modules() == []
    assert seen == ["pythoncom", "win32com.client"]

def test_missing_com_modules_reports_failed_imports():
    def import_module(name):
        if name == "pythoncom":
            raise ModuleNotFoundError(name)
        return object()

    with patch(
        "lv_trans.desktop_runtime.importlib.import_module",
        side_effect=import_module,
    ), patch.object(
        labview_bitness,
        "current_python_bitness",
        return_value=64,
    ), patch.dict("os.environ", {"LV_TRANS_LABVIEW_BITNESS": "64"}):
        assert missing_desktop_modules() == ["pythoncom"]
        problem = desktop_runtime_problem()

    assert "pythoncom" in problem
    assert "run_lv_agent.bat" in problem
    assert "requirements.txt" in problem

def test_desktop_batch_launcher_selects_a_pywin32_runtime():
    launcher = Path(__file__).resolve().parents[1] / "run_lv_agent.bat"
    content = launcher.read_text(encoding="utf-8")
    assert content.count('import pythoncom, win32com.client, fastapi, uvicorn') == 4
    assert content.count("struct.calcsize('P') * 8 == %LV_TRANS_LABVIEW_BITNESS%") == 3
    assert content.count(' -B -c "') == 4
    assert 'if defined LV_AGENT_PYTHON goto :explicit_python' in content
    assert '"%LV_AGENT_PYTHON%" -B scripts\\run_desktop_agent.py' in content
    assert 'if not defined LV_TRANS_LABVIEW_BITNESS set "LV_TRANS_LABVIEW_BITNESS=64"' in content
    for bits in (32, 64):
        assert f'if "%LV_TRANS_LABVIEW_BITNESS%" == "{bits}" goto :target_ready' in content
    assert "LV_TRANS_LABVIEW_BITNESS must be 32 or 64." in content
    assert "tkinter" not in content
    assert "where python" in content
    assert "py -%%V-%LV_TRANS_LABVIEW_BITNESS%" in content
    assert "py -%%V -B" not in content

def test_desktop_runtime_rejects_python_labview_bitness_mismatch():
    with patch.object(
        labview_bitness,
        "current_python_bitness",
        return_value=64,
    ), patch.dict(
        "os.environ",
        {"LV_TRANS_LABVIEW_BITNESS": "32"},
        clear=False,
    ):
        problem = desktop_runtime_problem()

    assert "目标为 32 位" in problem
    assert "当前 Python 为 64 位" in problem
    assert "py -3.10-32" in problem

@pytest.mark.parametrize("bits", [32, 64])
def test_desktop_runtime_accepts_matching_bitness(bits):
    with patch.object(
        labview_bitness,
        "current_python_bitness",
        return_value=bits,
    ), patch(
        "lv_trans.desktop_runtime.missing_desktop_modules",
        return_value=[],
    ), patch.dict("os.environ", {"LV_TRANS_LABVIEW_BITNESS": str(bits)}):
        assert desktop_runtime_problem() == ""

def test_default_labview_bitness_is_64(monkeypatch):
    monkeypatch.delenv("LV_TRANS_LABVIEW_BITNESS", raising=False)
    assert labview_bitness.requested_labview_bitness() == 64
    monkeypatch.setattr(labview_bitness, "current_python_bitness", lambda: 32)
    problem = desktop_runtime_problem()
    assert "目标为 64 位" in problem
    assert "当前 Python 为 32 位" in problem
    assert "py -3.10-64 -B" in problem

@pytest.mark.parametrize("raw", ["", "auto", "16", "x64"])
def test_invalid_labview_bitness_values_rejected(monkeypatch, raw):
    monkeypatch.setenv("LV_TRANS_LABVIEW_BITNESS", raw)
    with pytest.raises(ValueError, match="must be 32 or 64"):
        labview_bitness.requested_labview_bitness()

def test_invalid_labview_bitness_is_reported():
    with patch.dict(
        "os.environ",
        {"LV_TRANS_LABVIEW_BITNESS": "auto"},
        clear=False,
    ):
        problem = desktop_runtime_problem()

    assert problem == "LV_TRANS_LABVIEW_BITNESS must be 32 or 64"

def test_extract_vi_paths_handles_quoted_and_bare_windows_paths():
    text = (
        r"先看 `D:\LabVIEW Examples\Waveform Create.vi`，"
        "\n"
        r"再检查 C:\Project\Sub VI\Second.vi。"
    )
    assert extract_vi_paths(text) == [
        r"D:\LabVIEW Examples\Waveform Create.vi",
        r"C:\Project\Sub VI\Second.vi",
    ]

def test_extract_vi_path_before_chinese_possessive_suffix():
    text = r"这个vi中的子vi C:\StarSim FPGA\Source\6020Trans\subVIs\ZynqIP_Trans_save_I32_array.vi的功能是什么"
    expected = [
        r"C:\StarSim FPGA\Source\6020Trans\subVIs\ZynqIP_Trans_save_I32_array.vi"
    ]
    assert extract_vi_paths(text) == expected
    assert extract_vi_paths(
        text.replace("的功能是什么", "=真实存在的文件")
    ) == expected

def test_discovers_existing_subvi_paths_from_base_path_pseudo(tmp_path):
    parent = tmp_path / "Parent.vi"
    child = tmp_path / "Child.vi"
    parent.write_bytes(b"")
    child.write_bytes(b"")
    pseudo = '#BASE_PATH: {}\nvalue = vibridge.subvi(BASE_PATH + r"\\Child.vi")'.format(
        tmp_path
    )

    assert discover_existing_subvi_paths(parent, pseudo) == [str(child.resolve())]

def test_extract_vi_folder_paths_only_accepts_desktop_folder_marker():
    text = (
        r"本地 VI 文件夹：`D:\StarSim\Circuit Analysis`"
        "\n递归发现 10 个 VI。"
    )
    assert extract_vi_folder_paths(text) == [r"D:\StarSim\Circuit Analysis"]

@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("解析这个 VI", None),
        ("请转换这个 VI", None),
        ("转换为 Python", "python"),
        ("生成Python代码", "python"),
        ("生成 Python 代码", "python"),
        ("生成C代码", "c"),
        ("转换为 C 语言", "c"),
        ("convert to C", "c"),
        ("转换为 Python 或 C", "c"),
        (r"解析 C:\Project\Parameter Convert.vi", None),
        ("解析这个 C 语言转换逻辑", None),
    ],
)
def test_requested_conversion_target_requires_explicit_action_and_language(
    prompt,
    expected,
):
    assert requested_conversion_target(prompt) == expected

def test_registry_exposes_inspect_and_convert_tools():
    names = [item["function"]["name"] for item in DesktopToolRegistry.schemas()]
    assert names == [
        "inspect_vi",
        "convert_vi",
        "inspect_vi_folder",
        "read_vi_section",
        "convert_vi_folder",
        "inspect_vi_batch",
        "convert_vi_batch",
    ]

def test_registry_hides_and_rejects_conversion_for_inspection_request():
    with TemporaryDirectory() as folder:
        vi_path = Path(folder) / "Parameter Convert.vi"
        vi_path.write_bytes(b"")
        registry = DesktopToolRegistry(output_root=Path(folder) / "output")
        registry.set_user_approved_paths([str(vi_path)])
        registry.authorize_from_messages(
            [
                {
                    "role": "user",
                    "content": "把 `{}` 转换为 C".format(vi_path),
                },
                {"role": "assistant", "content": "上一轮已处理。"},
                {"role": "user", "content": "现在只解析 `{}`".format(vi_path)},
            ]
        )

        names = [
            item["function"]["name"]
            for item in registry.available_schemas()
        ]
        # Read-only tools (含按路径列表批量解析) 保留；仅转换类工具被隐藏。
        assert names == [
            "inspect_vi",
            "inspect_vi_folder",
            "read_vi_section",
            "inspect_vi_batch",
        ]
        with pytest.raises(PermissionError, match="禁止自动转换"):
            registry.execute(
                "convert_vi",
                {"vi_path": str(vi_path), "target": "c"},
            )

def test_registry_limits_conversion_tool_to_explicit_current_target():
    with TemporaryDirectory() as folder:
        vi_path = Path(folder) / "allowed.vi"
        vi_path.write_bytes(b"")
        registry = DesktopToolRegistry(output_root=Path(folder) / "output")
        registry.set_user_approved_paths([str(vi_path)])
        registry.authorize_from_messages(
            [
                {"role": "user", "content": "解析 `{}`".format(vi_path)},
                {"role": "assistant", "content": "已解析。"},
                {"role": "user", "content": "把上述 VI 转换为 Python"},
            ]
        )

        schemas = registry.available_schemas()
        assert "convert_vi" not in {item["function"]["name"] for item in schemas}
        assert registry._allowed_conversion_target == "python"

        with pytest.raises(PermissionError, match="禁止改为 c"):
            registry.execute(
                "convert_vi",
                {"vi_path": str(vi_path), "target": "c"},
            )
        with patch.object(
            registry,
            "_convert_dependency_closure",
            return_value={"tool": "convert_vi", "ok": True},
        ):
            assert registry.execute(
                "convert_vi",
                {"vi_path": str(vi_path)},
            )["ok"]

def test_registry_only_allows_vi_paths_explicitly_supplied_by_user(scenario_execution_context):
    with TemporaryDirectory() as folder:
        allowed = Path(folder) / "allowed.vi"
        other = Path(folder) / "other.vi"
        allowed.write_bytes(b"")
        other.write_bytes(b"")
        registry = DesktopToolRegistry(output_root=Path(folder) / "output")
        registry.bind_execution_context(scenario_execution_context(4, owner_resources=registry.owner_resources()))
        registry.authorize_from_messages(
            [{"role": "user", "content": "读取 `{}`".format(allowed)}]
        )
        with patch.object(
            registry,
            "_inspect_vi",
            return_value={"tool": "inspect_vi", "ok": True},
        ):
            assert registry.execute("inspect_vi", {"vi_path": str(allowed)})["ok"]
            with pytest.raises(PermissionError):
                registry.execute("inspect_vi", {"vi_path": str(other)})

        registry.set_user_approved_paths([str(allowed)])
        registry.authorize_from_messages(
            [{"role": "user", "content": "读取 `{}`".format(allowed)}]
        )

        with patch.object(
            registry,
            "_inspect_vi",
            return_value={"tool": "inspect_vi", "ok": True},
        ):
            assert registry.execute("inspect_vi", {"vi_path": str(allowed)})["ok"]
            with pytest.raises(PermissionError):
                registry.execute("inspect_vi", {"vi_path": str(other)})

def test_registry_batch_inspects_every_vi_in_authorized_folder():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        nested = root / "nested"
        nested.mkdir()
        (root / "one.vi").write_bytes(b"")
        (nested / "two.VI").write_bytes(b"")
        registry = DesktopToolRegistry(output_root=root / "output")
        registry.set_user_approved_paths([], [str(root)])
        registry.authorize_from_messages(
            [{"role": "user", "content": "本地 VI 文件夹：`{}`".format(root)}]
        )
        progress = []
        registry.set_progress_callback(
            lambda phase, name, value: progress.append((phase, name, value))
        )

        def inspect(vi_path, agent=None):
            return {
                "tool": "inspect_vi",
                "vi_path": str(vi_path),
                "ok": True,
                "degraded": False,
                "subvi_info": "connector",
                "pseudo_code": "pseudo",
                "errors": [],
                "error_codes": [],
            }

        with patch.object(registry, "_inspect_vi", side_effect=inspect):
            result = registry.execute(
                "inspect_vi_folder",
                {"folder_path": str(root), "recursive": True},
            )

        assert result["ok"]
        assert result["total_files"] == 2
        assert result["processed_files"] == 2
        assert result["succeeded"] == 2
        assert Path(result["report_file"]).is_file()
        assert [event[2]["stage"] for event in progress] == [
            "extract",
            "extract",
            "parse",
            "parse",
        ]
        assert [event[2]["current"] for event in progress] == [1, 2, 1, 2]
        assert all(event[0] == "progress" for event in progress)

def test_tool_result_text_does_not_send_full_source_or_pseudo_to_model():
    text = tool_result_text(
        {
            "source_file": r"D:\output\demo.py",
            "generated_source": "a" * 20000,
            "pseudo_code": "b" * 20000,
            "c_sources": {r"D:\output\demo.c": "c" * 20000},
        },
        max_chars=8000,
    )

    assert len(text) <= 8100
    assert r"D:\\output\\demo.py" in text
    assert "a" * 5000 not in text
    assert '"chars": 20000' in text

def test_registry_attaches_auto_closed_dialog_summary(monkeypatch):
    class Guard:
        handled_log = ["class=#32770 title=Authentication"]

        @staticmethod
        def handled_since(index):
            return Guard.handled_log[index:]

    registry = DesktopToolRegistry()
    monkeypatch.setattr(
        DesktopToolRegistry,
        "_dialog_guard",
        classmethod(lambda _cls: Guard()),
    )
    result = registry._attach_dialog_summary({"ok": False}, 0)

    assert result["labview_dialogs_auto_closed"] == 1
    assert "Authentication" in result["labview_dialog_notices"][0]

def test_registry_stop_reaches_active_labview_client_immediately():
    class Client:
        event = None
        requested = 0
        forced = 0

        def set_cancel_event(self, event):
            self.event = event

        def request_cancel(self):
            self.requested += 1
            self.event.set()

        def force_cancel(self):
            self.forced += 1
            self.event.set()

    registry = DesktopToolRegistry()
    event = threading.Event()
    registry.set_stop_event(event)
    client = Client()
    registry._activate_client(client)

    assert registry.cancel_current()
    assert event.is_set()
    assert client.requested == 1
    assert registry.cancel_current(force=True)
    assert client.forced == 1

    registry._release_client(client)
    assert not registry.cancel_current()

dg = pytest.importorskip(
    "lv_trans.bridge.dialog_guard",
    reason="dialog_guard uses ctypes.windll (Windows only)",
)

@pytest.fixture
def registry(tmp_path, monkeypatch):
    main = tmp_path / "Main.vi"
    child_a = tmp_path / "Child A.vi"
    child_b = tmp_path / "Child B.vi"
    for item in (main, child_a, child_b):
        item.write_bytes(b"RSRC")

    payloads = {
        main.name: [str(child_a), str(child_b)],
        child_a.name: [],
        child_b.name: [],
    }

    def fake_inspect(self, vi_path):
        payload = {
            "tool": "inspect_vi",
            "vi_path": str(vi_path),
            "ok": True,
            "pseudo_code": "x" * 500,
            "subvi_paths": payloads[Path(vi_path).name],
        }
        self._record_inspection(Path(vi_path), payload)
        return payload

    monkeypatch.setattr(DesktopToolRegistry, "_inspect_vi", fake_inspect)
    reg = DesktopToolRegistry(output_root=tmp_path / "out")
    reg.set_user_approved_paths([], [])
    reg.authorize_from_messages([])
    reg.set_permission_mode(VI_PERMISSION_AUTO)
    return reg, main, child_a, child_b

def test_labview_instability_detector():
    from lv_trans.desktop_tools import _labview_instability_in_result

    assert _labview_instability_in_result({"error_codes": ["COM_TIMEOUT"]})
    assert _labview_instability_in_result({"errors": ["BlockingDialogError: x"]})
    assert _labview_instability_in_result({"error": "enter password to unlock"})
    assert not _labview_instability_in_result({"error_codes": ["SOME_OTHER_CODE"]})
    assert not _labview_instability_in_result({"ok": True, "errors": []})
    assert not _labview_instability_in_result({})

def test_inspect_vi_folder_restarts_and_continues_on_com_timeout(tmp_path, monkeypatch):
    from lv_trans.desktop_tools import DesktopToolRegistry

    folder = tmp_path / "Batch"
    folder.mkdir()
    vis = []
    for i in range(4):
        v = folder / "vi{}.vi".format(i)
        v.write_bytes(b"")
        vis.append(v)
    reg = DesktopToolRegistry(output_root=tmp_path)
    calls = []

    def fake_inspect(vi_path, agent=None):
        calls.append(vi_path)
        if vi_path == vis[1]:
            return {
                "tool": "inspect_vi", "vi_path": str(vi_path), "ok": False, "degraded": False,
                "errors": ["ComTimeoutError: timed out"], "error_codes": ["COM_TIMEOUT"],
                "subvi_info": "", "pseudo_code": "", "pseudo_outline": [],
            }
        return {
            "tool": "inspect_vi", "vi_path": str(vi_path), "ok": True, "degraded": False,
            "errors": [], "error_codes": [], "subvi_info": "info",
            "pseudo_code": "def x(): pass", "pseudo_outline": [],
        }

    restarts = []
    monkeypatch.setattr(reg, "_inspect_vi", fake_inspect)
    monkeypatch.setattr(
        reg,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    )
    report = reg._inspect_vi_folder(folder, recursive=False)

    # VI#2 中毒 → 重启会话 → 重试 VI#2 仍超时 → 放弃，继续处理 VI#3、VI#4
    assert len(calls) == 5
    assert calls.count(vis[1]) == 2  # VI#2 被重试一次
    assert len(restarts) == 1
    assert report["succeeded"] == 3
    assert report["failed"] == 1
    assert report["labview_circuit_open"] is False
    assert report.get("error_codes", []) == []

def test_convert_vi_folder_restarts_and_continues_on_com_timeout(tmp_path, monkeypatch):
    from lv_trans.desktop_tools import DesktopToolRegistry

    folder = tmp_path / "Conv"
    folder.mkdir()
    vis = []
    for i in range(3):
        v = folder / "c{}.vi".format(i)
        v.write_bytes(b"")
        vis.append(v)
    reg = DesktopToolRegistry(output_root=tmp_path)
    calls = []

    def fake_extract(vi_path, *, trim_source):
        assert trim_source is False
        return {
            "tool": "inspect_vi",
            "vi_path": str(vi_path),
            "ok": True,
            "degraded": False,
            "subvi_info": "",
            "pseudo_code": "result=1\n",
            "errors": [],
            "error_codes": [],
        }

    def fake_convert(vi_path, target, agent=None, **kwargs):
        assert kwargs["pseudo"] == "result=1\n"
        assert kwargs["sdk"] is not None
        calls.append(vi_path)
        if vi_path == vis[0]:
            return {
                "tool": "convert_vi", "vi_path": str(vi_path), "ok": False, "degraded": False,
                "errors": ["ComTimeoutError: COM_TIMEOUT"], "error_codes": ["COM_TIMEOUT"],
                "validation": {},
            }
        return {
            "tool": "convert_vi", "vi_path": str(vi_path), "ok": True, "degraded": False,
            "errors": [], "validation": {"syntax_ok": True},
        }

    restarts = []
    monkeypatch.setattr(reg, "_extract_vi_payload", fake_extract)
    monkeypatch.setattr(reg, "_convert_vi", fake_convert)
    monkeypatch.setattr(
        reg,
        "_restart_shared_agent",
        lambda agent, reason: restarts.append(reason) or True,
    )
    report = reg._convert_vi_folder(folder, "python", recursive=False)

    # VI#1 中毒 → 重启会话 → 重试 VI#1 仍超时 → 放弃，继续处理 VI#2、VI#3
    assert len(calls) == 4
    assert calls.count(vis[0]) == 2  # VI#1 被重试一次
    assert len(restarts) == 1
    assert report["succeeded"] == 2
    assert report["failed"] == 1
    assert report["labview_circuit_open"] is False
    assert report.get("error_codes", []) == []

@pytest.fixture(autouse=True)
def _isolate_model_io(monkeypatch, tmp_path):
    """No test may use user settings, credentials, or a real model endpoint."""
    class Store:
        def get_api_key(self, *args, **kwargs):
            return ''
        def set_api_key(self, *args, **kwargs):
            pass
    for module in ('lv_trans.llm.secrets', 'lv_trans.llm.model_settings',
                   'lv_trans.desktop_client'):
        monkeypatch.setattr(module + '.get_secret_store', lambda: Store())
    for module in ('lv_trans.llm.model_settings', 'lv_trans.desktop_client'):
        monkeypatch.setattr(module + '.app_data_dir', lambda: tmp_path / 'settings')
    def deny_network(*args, **kwargs):
        raise AssertionError('Real network access forbidden in offline tests')
    monkeypatch.setattr('urllib.request.urlopen', deny_network)

pytestmark = pytest.mark.integration
