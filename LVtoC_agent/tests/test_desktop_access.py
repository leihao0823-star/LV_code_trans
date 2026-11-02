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

@pytest.fixture
def never_named(tmp_path):
    """A real VI that appears in no message and no tool memory."""

    vi_path = tmp_path / "Never Named.vi"
    vi_path.write_bytes(b"RSRC")
    return vi_path

def _registry(mode, output_root):
    registry = DesktopToolRegistry(output_root=output_root)
    registry.set_user_approved_paths([], [])
    registry.authorize_from_messages([])
    registry.set_permission_mode(mode)
    return registry

def test_ask_mode_still_refuses_an_unnamed_vi(never_named, tmp_path):
    registry = _registry(VI_PERMISSION_ASK, tmp_path / "out")

    with pytest.raises(PermissionError):
        registry._validated_vi_path(str(never_named))

    assert registry.auto_grants_since(0) == []

@pytest.mark.parametrize("mode", [VI_PERMISSION_AUTO, VI_PERMISSION_FULL])
def test_elevated_modes_grant_and_record_an_unnamed_vi(mode, never_named, tmp_path):
    registry = _registry(mode, tmp_path / "out")
    checkpoint = registry.auto_grant_checkpoint()

    assert registry._validated_vi_path(str(never_named)) == never_named.resolve()

    grants = registry.auto_grants_since(checkpoint)
    assert len(grants) == 1
    assert str(never_named.resolve()) in grants[0]
    assert "代理自行发起" in grants[0]

def test_grant_is_reported_back_in_the_tool_result(never_named, tmp_path):
    registry = _registry(VI_PERMISSION_AUTO, tmp_path / "out")
    checkpoint = registry.auto_grant_checkpoint()
    registry._validated_vi_path(str(never_named))

    result = registry._attach_auto_grant_summary({}, checkpoint)

    assert result["vi_paths_auto_granted"] == 1
    assert "自动放行" in result["vi_access_notices"][0]

def test_missing_file_is_never_granted(tmp_path):
    """A typo must not widen the approved set or leave a bogus audit entry."""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    ghost = tmp_path / "Does Not Exist.vi"

    with pytest.raises(FileNotFoundError):
        registry._validated_vi_path(str(ghost))

    assert registry.auto_grants_since(0) == []
    assert registry.authorized_vi_paths() == []

def test_non_vi_files_stay_out_of_reach(tmp_path):
    """Elevated access covers .vi only — it is not a general file reader."""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    secret = tmp_path / "secrets.txt"
    secret.write_text("token", encoding="utf-8")

    with pytest.raises(ValueError):
        registry._validated_vi_path(str(secret))

    assert registry.auto_grants_since(0) == []

def test_folders_are_not_reachable_without_the_picker(tmp_path):
    """Folder tools stay gated: batch conversion is not a read the agent starts."""

    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    folder = tmp_path / "somewhere"
    folder.mkdir()

    with pytest.raises(PermissionError):
        registry._validated_vi_folder(str(folder))

def test_unknown_mode_falls_back_to_asking(never_named, tmp_path):
    registry = _registry("nonsense", tmp_path / "out")

    assert registry.permission_mode == VI_PERMISSION_ASK
    with pytest.raises(PermissionError):
        registry._validated_vi_path(str(never_named))

@pytest.mark.parametrize(
    "mode,expected",
    [
        (VI_PERMISSION_ASK, "真实依赖关系发现的子 VI 属于同一解析任务"),
        (VI_PERMISSION_AUTO, "自动同意"),
        (VI_PERMISSION_FULL, "无需申请"),
    ],
)
def test_model_is_told_how_far_it_may_reach(mode, expected):
    """Without this the model refuses work the policy already allows."""

    assert expected in vi_access_instruction(mode)

def test_unknown_mode_instruction_is_the_restrictive_one():
    assert vi_access_instruction(None) == vi_access_instruction(VI_PERMISSION_ASK)

def test_subvi_prompts_keep_child_array_logic_agent_owned():
    from lv_trans.desktop_client import DEFAULT_SYSTEM_PROMPT, _pending_read_prompt

    instruction = vi_access_instruction(VI_PERMISSION_ASK)
    pending = _pending_read_prompt([r"D:\project\Append Array.vi"])
    assert "不要要求用户再次提供子 VI 路径" in instruction
    assert "不能\n要求用户补交子 VI 代码" in DEFAULT_SYSTEM_PROMPT
    assert "数组追加" in DEFAULT_SYSTEM_PROMPT
    assert "数组追加" in pending
    assert "不要把补充分析转交用户" in pending

def test_grants_and_tool_calls_reach_a_log_file(never_named, tmp_path):
    """The desktop app has no console; a stdout-only record is no record."""

    log_path = tmp_path / "logs" / "agent.log"
    assert set_log_file(log_path) == log_path
    try:
        registry = _registry(VI_PERMISSION_AUTO, tmp_path / "out")
        registry._validated_vi_path(str(never_named))
        with pytest.raises(ValueError):
            registry.execute("no_such_tool", {})
    finally:
        set_log_file(None)

    written = log_path.read_text(encoding="utf-8")
    assert str(never_named.resolve()) in written
    assert "代理自行发起" in written
    # Paired begin/fail lines are what localize a hang to one tool call.
    assert "tool begin no_such_tool" in written
    assert "tool fail  no_such_tool" in written

def test_log_file_failure_never_breaks_the_operation(tmp_path, never_named):
    """A bad log target must not take down the read it was describing."""

    set_log_file(tmp_path / "logs" / "agent.log")
    try:
        # Point the sink at a directory: every write will fail.
        blocked = tmp_path / "as_dir"
        blocked.mkdir()
        set_log_file(blocked)
        registry = _registry(VI_PERMISSION_AUTO, tmp_path / "out")

        assert registry._validated_vi_path(str(never_named)) == never_named.resolve()
    finally:
        set_log_file(None)

def test_unique_discovered_subvi_repairs_a_fabricated_parent_path(tmp_path):
    actual = tmp_path / "AIOCalibration" / "SHIL_AOCalibration.vi"
    actual.parent.mkdir()
    actual.write_bytes(b"RSRC")
    wrong = tmp_path / "Trans" / actual.name
    registry = _registry(VI_PERMISSION_AUTO, tmp_path / "out")
    registry._discovered_subvi_paths.append(str(actual.resolve()))
    payload = {
        "tool": "inspect_vi",
        "vi_path": str(actual.resolve()),
        "ok": True,
        "subvi_paths": [],
    }

    with patch.object(registry, "_inspect_vi", return_value=payload) as inspect:
        result = registry.execute("inspect_vi", {"vi_path": str(wrong)})

    inspect.assert_called_once_with(actual.resolve())
    assert result["vi_path"] == str(actual.resolve())
    assert result["vi_paths_resolved_from_subvi_memory"] == 1
    assert str(wrong.resolve()) in result["vi_path_resolution_notices"][0]
    assert str(actual.resolve()) in result["vi_path_resolution_notices"][0]

def test_persisted_tool_memory_rehydrates_the_subvi_path_index(tmp_path):
    actual = tmp_path / "Interfaces" / "6020_hw_AI_cal_scale_offset.vi"
    actual.parent.mkdir()
    actual.write_bytes(b"RSRC")
    wrong = tmp_path / "Trans" / actual.name
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    registry.authorize_from_messages(
        [
            {
                "role": "system",
                "kind": "tool_memory",
                "subvi_paths": [str(actual)],
                "content": "saved tool result",
            }
        ]
    )

    assert registry._validated_vi_path(str(wrong)) == actual.resolve()

def test_ambiguous_discovered_subvi_name_is_never_guessed(tmp_path):
    registry = _registry(VI_PERMISSION_FULL, tmp_path / "out")
    first = tmp_path / "one" / "Same.vi"
    second = tmp_path / "two" / "Same.vi"
    for vi_path in (first, second):
        vi_path.parent.mkdir()
        vi_path.write_bytes(b"RSRC")
        registry._discovered_subvi_paths.append(str(vi_path.resolve()))

    with pytest.raises(FileNotFoundError, match="多个同名子 VI"):
        registry._validated_vi_path(str(tmp_path / "wrong" / "Same.vi"))

    assert registry.auto_grants_since(0) == []

def test_path_repair_does_not_bypass_ask_mode_approval(tmp_path):
    actual = tmp_path / "real" / "Child.vi"
    actual.parent.mkdir()
    actual.write_bytes(b"RSRC")
    registry = _registry(VI_PERMISSION_ASK, tmp_path / "out")
    registry._discovered_subvi_paths.append(str(actual.resolve()))

    with pytest.raises(PermissionError):
        registry._validated_vi_path(str(tmp_path / "wrong" / "Child.vi"))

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
