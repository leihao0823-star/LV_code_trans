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

@pytest.mark.parametrize("pre_read", [True, False])
def test_terminal_broken_target_finishes_without_another_tool_round(pre_read):
    from lv_trans.agent.contracts import TerminationReason
    from lv_trans.common.exceptions import ExtractError

    class ReadinessRegistry(_FakeToolRegistry):
        def schemas(self):
            return [{"type": "function", "function": {"name": "inspect_vi"}}]

        def has_extractable_targets(self):
            return not self.executed

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            diagnostic = ExtractError(ExtractErrorCode.LV_BROKEN, "ExecState=eBad",
                                      details={"stage": "target_readiness", "raw_exec_state": 0}).to_dict()
            return {"tool": name, "ok": False, "vi_path": arguments["vi_path"],
                    "terminal_failure": True, "error_codes": ["LV_BROKEN"],
                    "diagnostics": [diagnostic], "pseudo_code": "", "errors": ["ExecState=eBad"]}

    registry = ReadinessRegistry()
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    calls = []
    assistants = [] if pre_read else [{
        "role": "assistant", "content": "", "tool_calls": [{
            "id": "read-broken", "type": "function",
            "function": {"name": "inspect_vi", "arguments": json.dumps({"vi_path": r"D:\broken.vi"})},
        }],
    }]
    assistants.append({"role": "assistant", "content": "VI broken；请检查 LabVIEW 错误列表。"})
    fake = _fake_stream_turn(assistants)
    def stream(messages, stop_event, **kwargs):
        calls.append(kwargs.get("tools", []))
        return fake(messages, stop_event, **kwargs)
    text = r"读取 D:\broken.vi" if pre_read else "分析当前 VI"
    with patch.object(client, "_stream_turn", side_effect=stream):
        chunks = list(client.agent_stream([{"role": "user", "content": text}], threading.Event(), registry))
    if pre_read:
        assert "ExecState=eBad" in "".join(chunks)
        assert "LabVIEW 错误列表" in "".join(chunks)
        assert calls == []
    else:
        assert "".join(chunks) == "VI broken；请检查 LabVIEW 错误列表。"
        assert len(calls) == 2 and calls[-1] == []
    assert registry.executed == [("inspect_vi", {"vi_path": r"D:\broken.vi"})]
    assert client.termination.reason == TerminationReason.FAILED

def test_storage_quota_notice_preserves_the_limit_and_omits_source_path_advice():
    from lv_trans.agent.runtime import RuntimeCore

    detail = "中间文件达到存储限额：本轮工作区文件数需要 4001，上限 4000。"
    for failure in ({"error": "WorkbenchError: " + detail},
                    {"errors": ["GRAPH_STORAGE_FAILED"],
                     "diagnostics": [{"code": "GRAPH_STORAGE_FAILED", "message": detail}]}):
        notice = RuntimeCore._inspection_failure_notice([failure])
        assert detail in notice
        assert "核对目标路径" not in notice


def test_tool_readiness_failure_notice_does_not_blame_target_vi():
    from lv_trans.agent.runtime import RuntimeCore

    notice = RuntimeCore._inspection_failure_notice([{
        "errors": ["Advisor ExecState=eBad"],
        "diagnostics": [{"details": {"stage": "tool_readiness", "subject": "tool"}}, {"details": None}],
    }])
    assert "解析工具 VI" in notice and "不能用于判定目标 VI 损坏" in notice
    assert "核对目标路径、授权范围" not in notice
    target = RuntimeCore._inspection_failure_notice([{
        "errors": ["target ExecState=eBad"], "diagnostics": [{"details": {"stage": "target_readiness"}}],
    }])
    assert "LabVIEW 错误列表" in target and "核对目标路径、授权范围" in target


def test_blocking_dialog_failure_notice_preserves_full_path_before_binding():
    from lv_trans.agent.runtime import RuntimeCore

    path = "D:\\" + "Nested Directory\\" * 19 + "Main.vi"
    notice = RuntimeCore._inspection_failure_notice([{
        "vi_path": path,
        "errors": ["Save prompt"],
        "diagnostics": [{"code": "LV_BLOCKING_DIALOG", "vi_path": ""}],
    }])
    assert path in notice


def test_page_preserves_known_save_blocker_and_stops_followup_batch():
    from lv_trans.agent.contracts import TerminationReason
    from lv_trans.common.exceptions import ExtractError, ExtractErrorCode

    main, child = r"D:\Project\Main.vi", r"D:\Project\Resolver.vi"
    blocker = ExtractError(ExtractErrorCode.LV_BLOCKING_DIALOG, "保存提示", child,
                           details={"dialog_kind": "save_changes"}).to_dict()

    class PagingRegistry(_FakeToolRegistry):
        def schemas(self):
            return [{"type": "function", "function": {"name": name}}
                    for name in ("read_vi_section", "inspect_vi_batch")]

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            return {"tool": name, "vi_path": main, "ok": True, "degraded": True,
                    "total_chars": 12, "section_text": "已读主 VI", "diagnostics": [blocker]}

    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = PagingRegistry()
    responses = [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "page", "type": "function", "function": {
            "name": "read_vi_section", "arguments": json.dumps({"vi_path": main})}},
        {"id": "batch", "type": "function", "function": {
            "name": "inspect_vi_batch", "arguments": json.dumps({"vi_paths": [child]})}},
    ]}, {"role": "assistant", "content": "保留已读主 VI。"}]
    with patch.object(client, "_stream_turn", side_effect=_fake_stream_turn(responses)):
        text = "".join(client.agent_stream([{"role": "user", "content": "继续解析"}],
                                           threading.Event(), registry))
    assert "保存提示" in text and child in text and "保留已读主 VI" in text
    [(name, arguments)] = registry.executed
    assert name == "read_vi_section" and arguments["vi_path"] == main
    assert 500 <= arguments["max_chars"] <= 6000
    assert client.termination.reason == TerminationReason.FAILED


def test_terminal_broken_target_does_not_suppress_healthy_sibling_tool():
    class SiblingRegistry(_FakeToolRegistry):
        def schemas(self):
            return [{"type": "function", "function": {"name": "inspect_vi"}}]

        def has_extractable_targets(self):
            return not any(arguments["vi_path"] == r"D:\healthy.vi" for _, arguments in self.executed)

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            broken = arguments["vi_path"] == r"D:\broken.vi"
            return {"tool": name, "vi_path": arguments["vi_path"], "ok": not broken,
                    "terminal_failure": broken, "error_codes": ["LV_BROKEN"] if broken else [],
                    "pseudo_code": "" if broken else "value = 1", "errors": ["broken"] if broken else []}

    registry = SiblingRegistry()
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    assistants = [{"role": "assistant", "content": "", "tool_calls": [{
        "id": path, "type": "function", "function": {
            "name": "inspect_vi", "arguments": json.dumps({"vi_path": path}),
        },
    }]} for path in (r"D:\broken.vi", r"D:\healthy.vi")]
    assistants.append({"role": "assistant", "content": "broken 失败，healthy 已读取。"})
    with patch.object(client, "_stream_turn", side_effect=_fake_stream_turn(assistants)):
        chunks = list(client.agent_stream([{"role": "user", "content": "分析当前 VI"}], threading.Event(), registry))
    assert "".join(chunks) == "broken 失败，healthy 已读取。"
    assert registry.executed == [("inspect_vi", {"vi_path": path}) for path in (r"D:\broken.vi", r"D:\healthy.vi")]

def test_agent_stream_executes_native_tool_call_and_returns_final_text():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    assistants = [
        {
            "role": "assistant",
            "content": "",
            "reasoning_content": "需要调用转换工具",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "convert_vi",
                        "arguments": '{"vi_path":"D:\\\\demo.vi"}',
                    },
                }
            ],
        },
        {"role": "assistant", "content": "转换完成"},
    ]
    events = []
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        chunks = list(
            client.agent_stream(
                [{"role": "user", "content": r"将 D:\demo.vi 转换为 Python"}],
                threading.Event(),
                registry,
                on_tool=lambda phase, name, value: events.append((phase, name, value)),
            )
        )

    assert "".join(chunks) == "转换完成"
    assert registry.authorized
    assert registry.executed == [("convert_vi", {"vi_path": r"D:\demo.vi", "target": "python"})]
    assert [item[:2] for item in events] == [
        ("start", "convert_vi"),
        ("done", "convert_vi"),
    ]

def test_agent_stream_silently_executes_plaintext_section_calls(scenario_execution_context):
    class PagingRegistry(_FakeToolRegistry):
        def schemas(self):
            return [
                {"type": "function", "function": {"name": "inspect_vi"}},
                {"type": "function", "function": {"name": "read_vi_section"}},
            ]

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            if name == "inspect_vi":
                return {
                    "tool": name,
                    "ok": True,
                    "vi_path": arguments["vi_path"],
                    "pseudo_code": "x" * 52000,
                }
            return {
                "tool": name,
                "ok": True,
                "vi_path": arguments["vi_path"],
                "section_text": "真实逻辑片段",
            }

    vi_path = r"C:\Project\Long Logic.vi"
    internal = (
        "我需要读取关键区间。\n\n"
        "read_vi_section\n"
        "vi_path: {}\n"
        "offset: 41017\n"
        "length: 4000\n\n"
        "read_vi_section\n"
        "vi_path: {}\n"
        "offset: 45017\n"
        "length: 3600"
    ).format(vi_path, vi_path)
    client = CompatibleChatClient(
        ModelSettings(api_key="session-only"), execution_context=scenario_execution_context(3),
    )
    registry = PagingRegistry()
    assistants = [
        {"role": "assistant", "content": internal},
        {"role": "assistant", "content": "这是完整解析结论"},
    ]

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "完整解析 `{}`".format(vi_path)}],
                threading.Event(),
                registry,
            )
        )

    assert text == "这是完整解析结论"
    assert "read_vi_section" not in text
    assert "offset" not in text
    assert registry.executed == [
        ("inspect_vi", {"vi_path": vi_path}),
        (
            "read_vi_section",
            {"vi_path": vi_path, "offset": 41017, "max_chars": 4000},
        ),
        (
            "read_vi_section",
            {"vi_path": vi_path, "offset": 45017, "max_chars": 3600},
        ),
    ]

@pytest.mark.parametrize("mixed", [False, True])
def test_parallel_vi_pages_fit_each_provider_request_without_false_coverage(scenario_execution_context, mixed):
    vi_path = r"D:\demo\Large.vi"
    page_text = '{"node":"2040 Mapping"}\n' * 500
    class LargeRegistry(_FakeToolRegistry):
        def schemas(self):
            return [{"type": "function", "function": {"name": name}}
                    for name in ("inspect_vi", "read_vi_section", "inspect_vi_batch")]

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            if name == "inspect_vi_batch":
                return {"tool": name, "ok": False, "error_codes": ["SAVED_CALLEE_UNAVAILABLE"],
                        "results": [{"pseudo_code": page_text} for _ in range(12)]}
            if name == "inspect_vi":
                return {"tool": name, "ok": True, "vi_path": vi_path, "pseudo_code": page_text}
            start, length = arguments["offset"], arguments.get("max_chars", 6000)
            return {"tool": name, "ok": True, "vi_path": vi_path, "offset": start,
                    "next_offset": start + length, "total_chars": 90000,
                    "section_text": page_text[:length], "diagnostics": ["warning" * 2500]}

    client = CompatibleChatClient(ModelSettings(api_key="fixture", max_input_chars=32000),
                                  execution_context=scenario_execution_context(10))
    registry = LargeRegistry()
    calls = [{"id": str(n), "type": "function", "function": {"name": "read_vi_section",
              "arguments": json.dumps({"vi_path": vi_path, "offset": n * 9000, "max_chars": 9000})}}
             for n in range(5)]
    if mixed:
        calls.insert(1, {"id": "batch", "type": "function", "function": {"name": "inspect_vi_batch",
                        "arguments": json.dumps({"vi_paths": [vi_path]})}})
    responses = [{"role": "assistant", "content": "", "tool_calls": calls},
                 {"role": "assistant", "content": "已整理返回的 Mapping 片段"}]
    observed = []
    scripted = _fake_stream_turn(responses)

    def provider(work, stop, **kwargs):
        wire, _ = client._prepare_context(work, kwargs.get("tools") or [])
        observed.append(wire)
        return scripted(work, stop, **kwargs)

    with patch.object(client, "_stream_turn", side_effect=provider):
        reply = "".join(client.agent_stream([{"role": "user", "content": vi_path + " 整理 Mapping"}],
                                             threading.Event(), registry))
    assert "Mapping" in reply
    results = [json.loads(item["content"]) for item in observed[-1] if item.get("role") == "tool"]
    assert len(results) == len(calls)
    if mixed:
        assert results[1]["ok"] is False and results[1]["error_codes"] == ["SAVED_CALLEE_UNAVAILABLE"]
        assert [item["tool_call_id"] for item in observed[-1] if item.get("role") == "tool"] == [
            call["id"] for call in calls]
    returned = [result for result in results if "section_text" in result]
    assert returned and any(result.get("deferred") for result in results)
    assert len(returned) == sum(name == "read_vi_section" for name, _ in registry.executed)
    assert all(result["section_text"] == page_text[:result["next_offset"] - result["offset"]] for result in returned)


def test_agent_stream_forces_summary_after_tool_round_budget():
    class BudgetRegistry(_FakeToolRegistry):
        def schemas(self):
            return [
                {"type": "function", "function": {"name": "inspect_vi"}},
                {"type": "function", "function": {"name": "read_vi_section"}},
            ]

        def execute(self, name, arguments):
            self.executed.append((name, arguments))
            return {
                "tool": name,
                "ok": True,
                "vi_path": arguments["vi_path"],
                "section_text": "缓存中的逻辑片段" if name == "read_vi_section" else "",
            }

    vi_path = r"C:\Project\Recursive Main.vi"
    assistants = []
    for index in range(6):
        assistants.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "page-{}".format(index),
                        "type": "function",
                        "function": {
                            "name": "read_vi_section",
                            "arguments": json.dumps(
                                {
                                    "vi_path": vi_path,
                                    "offset": 41017,
                                    "max_chars": 4000,
                                }
                            ),
                        },
                    }
                ],
            }
        )
    assistants.append({"role": "assistant", "content": "预算后完整总结"})
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = BudgetRegistry()

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [
                    {
                        "role": "user",
                        "content": "解析 `{}` 及子 VI".format(vi_path),
                    }
                ],
                threading.Event(),
                registry,
            )
        )

    assert text == "预算后完整总结"
    assert registry.executed == [
        ("inspect_vi", {"vi_path": vi_path}),
        (
            "read_vi_section",
            {"vi_path": vi_path, "offset": 41017, "max_chars": 4000},
        ),
    ]

def test_agent_stream_continues_once_after_provider_length_finish():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    assistants = [
        {
            "role": "assistant",
            "content": "第一部分",
            "finish_reason": "length",
        },
        {
            "role": "assistant",
            "content": "补充结论",
            "finish_reason": "stop",
        },
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "给出结论"}],
                threading.Event(),
                registry,
            )
        )

    assert "第一部分" in text
    assert "补充结论" in text
    assert "达到输出长度限制" not in text

def test_agent_stream_continues_multiple_rounds_until_model_finishes():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    assistants = [
        {"role": "assistant", "content": "第一段", "finish_reason": "length"},
        {"role": "assistant", "content": "第二段", "finish_reason": "length"},
        {"role": "assistant", "content": "收尾", "finish_reason": "stop"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "输出完整逻辑"}],
                threading.Event(),
                registry,
            )
        )

    assert "第一段" in text
    assert "第二段" in text
    assert "收尾" in text
    assert "长度上限" not in text

def test_agent_stream_length_notice_lists_artifact_paths():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    record_file = r"D:\out\extract\000_demo.vi.json"
    memory = (
        "LV Agent 本地工具记忆：\n"
        + json.dumps({"record_file": record_file}, ensure_ascii=False)
    )
    assistants = [
        {"role": "assistant", "content": "长回答", "finish_reason": "length"},
        {"role": "assistant", "content": "续写一", "finish_reason": "length"},
        {"role": "assistant", "content": "续写二", "finish_reason": "length"},
        {"role": "assistant", "content": "续写三", "finish_reason": "length"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client.agent_stream(
                [
                    {
                        "role": "system",
                        "content": memory,
                        "kind": "tool_memory",
                        "hidden": True,
                    },
                    {"role": "user", "content": "输出完整逻辑"},
                ],
                threading.Event(),
                registry,
            )
        )

    assert "自动续写后仍未完成" in text
    assert record_file in text

def test_collect_artifact_paths_unescapes_json_windows_paths():
    content = json.dumps(
        {"record_file": r"D:\out\extract\000.vi.json", "report_file": ""}
    )

    assert _collect_artifact_paths(
        [{"role": "tool", "content": content}]
    ) == [r"D:\out\extract\000.vi.json"]

def test_stream_batch_reports_length_notice_lists_record_file(tmp_path):
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    record_file = str(tmp_path / "extract" / "000_demo.vi.json")
    report_file = str(tmp_path / "batch_inspect_report.json")
    report = {
        "tool": "inspect_vi_batch",
        "ok": True,
        "succeeded": 1,
        "degraded_files": 0,
        "failed": 0,
        "results": [
            {
                "vi_path": r"C:\demo.vi",
                "ok": True,
                "degraded": False,
                "pseudo_chars": 100,
                "record_file": record_file,
            }
        ],
        "report_file": report_file,
    }
    assistants = [
        {"role": "assistant", "content": "VI 说明前半段", "finish_reason": "length"},
        {"role": "assistant", "content": "续写一", "finish_reason": "length"},
        {"role": "assistant", "content": "续写二", "finish_reason": "length"},
        {"role": "assistant", "content": "续写三", "finish_reason": "length"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ):
        text = "".join(
            client._stream_batch_reports(
                [report],
                "解析这个 VI",
                threading.Event(),
                None,
            )
        )

    assert "VI 1/1" in text
    assert "VI 说明前半段" in text
    assert "续写三" in text
    assert "长度上限被截断" in text
    assert record_file in text
    assert report_file in text
    assert "已压缩" not in text

def test_stream_batch_reports_continues_vi_explanation_until_complete(tmp_path):
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    report = {
        "tool": "inspect_vi_batch",
        "ok": True,
        "succeeded": 1,
        "degraded_files": 0,
        "failed": 0,
        "results": [
            {
                "vi_path": r"C:\demo.vi",
                "ok": True,
                "degraded": False,
                "pseudo_chars": 100,
                "record_file": str(tmp_path / "extract" / "000_demo.vi.json"),
            }
        ],
        "report_file": str(tmp_path / "batch_inspect_report.json"),
    }
    assistants = [
        {"role": "assistant", "content": "执行流程前半段。", "finish_reason": "length"},
        {"role": "assistant", "content": "执行流程后半段，说明完毕。", "finish_reason": "stop"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ) as fake_turn:
        text = "".join(
            client._stream_batch_reports(
                [report],
                "解析这个 VI，整理代码逻辑",
                threading.Event(),
                None,
            )
        )

    assert "执行流程前半段" in text
    assert "执行流程后半段" in text
    assert "长度上限被截断" not in text
    assert "已压缩" not in text
    # 续写轮必须收到上一轮的半截回答与续写指令
    second_messages = fake_turn.call_args_list[1][0][0]
    assert second_messages[-1]["role"] == "user"
    assert "剩余代码逻辑" in second_messages[-1]["content"]

def test_stream_batch_reports_inlines_full_pseudo_from_record_file(tmp_path):
    client = CompatibleChatClient(ModelSettings(api_key="session-only", max_input_chars=96000))
    record_file = tmp_path / "extract" / "00001_demo.vi.json"
    record_file.parent.mkdir(parents=True)
    pseudo = "HEAD_MARKER 框图开始\n" + "伪代码行；\n" * 9000 + "TAIL_MARKER 框图结束"
    record_file.write_text(
        json.dumps(
            {"vi_path": r"C:\demo.vi", "ok": True, "pseudo_code": pseudo},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    report = {
        "tool": "inspect_vi_batch",
        "ok": True,
        "succeeded": 1,
        "degraded_files": 0,
        "failed": 0,
        "results": [
            {
                "vi_path": r"C:\demo.vi",
                "ok": True,
                "degraded": False,
                "pseudo_chars": len(pseudo),
                "pseudo_preview": "HEAD_MARKER 框图开始\n…（预览）",
                "record_file": str(record_file),
            }
        ],
        "report_file": str(tmp_path / "batch_inspect_report.json"),
    }
    captured: List[Dict[str, object]] = []
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "完整逻辑说明。", "finish_reason": "stop"}],
            captured,
        ),
    ):
        text = "".join(
            client._stream_batch_reports(
                [report],
                "解析这个 VI，整理代码逻辑",
                threading.Event(),
                None,
            )
        )

    assert "完整逻辑说明" in text
    assert len(captured) >= 2
    prompt = str(captured[1]["content"])
    # record_file 全文内联：两端都要在（中段超预算时由 _trim_middle 保头保尾）
    assert "HEAD_MARKER" in prompt
    assert "TAIL_MARKER" in prompt
    assert "当前 VI 完整伪代码" in prompt
    # 没有工具可调：必须一次讲完，禁止“继续读取”式收尾
    assert "本轮没有任何工具" in prompt
    assert "继续读取" in prompt
    # 预览让位给全文，同一内容不重复占预算
    assert "（完整伪代码已附于提示词末尾）" in prompt
    assert prompt.count("HEAD_MARKER") == 1
    # 共享总结规则附于指令部分且位于伪代码全文之前，模型先按语义阶段组织，
    # 再读取编号密集的原文，避免退回逐节点翻译。
    from lv_trans.desktop_client import _VI_FINAL_SUMMARY_RULES

    assert prompt.count(_VI_FINAL_SUMMARY_RULES) == 1
    assert prompt.index(_VI_FINAL_SUMMARY_RULES) < prompt.index("当前 VI 完整伪代码")
    assert "语义阶段" in prompt
    assert "不得把每条伪代码或每个节点翻译成独立步骤" in prompt
    assert "按顺序的执行流程" not in prompt

def test_batch_reads_escaped_source_through_middle_before_synthesis(tmp_path, monkeypatch):
    import re
    from lv_trans.agent.context import ContextEngine

    client = CompatibleChatClient(ModelSettings(api_key="test-key", max_input_chars=20000))
    pseudo = "HEAD\n" + "\t\n\x01映射" * 3500 + "MIDDLE" + "\\\n" * 4500 + "TAIL"
    path = tmp_path / "record.json"
    path.write_text(json.dumps({"pseudo_code": pseudo}), encoding="utf-8")
    intervals, final = [], []
    def stream(messages, _stop, **kwargs):
        prepared = ContextEngine().prepare(messages, [], client.compiled_prompt, client.run_configuration,
                                           model_input_cap_chars=20000)
        assert prepared.estimated_chars <= 20000
        body = messages[-1]["content"]
        if kwargs.get("emit_content") is False:
            match = re.search(r"伪代码字符区间 \[(\d+):(\d+)\)\n", body)
            start, end = map(int, match.groups())
            assert body[match.end():] == pseudo[start:end]
            intervals.append((start, end))
            return {"content": "已读 " + " ".join(tag for tag in ("HEAD", "MIDDLE", "TAIL")
                                                 if tag in pseudo[start:end])}
        final.append(body)
        yield "汇总"
        return {"content": "汇总"}
    monkeypatch.setattr(client, "_stream_turn", stream)
    report = {"tool": "inspect_vi_batch", "ok": True, "results": [
        {"ok": True, "vi_path": "demo.vi", "pseudo_chars": len(pseudo), "record_file": str(path)}]}
    result = "".join(client._stream_batch_reports([report], "整理映射", threading.Event(), None))
    assert "汇总" in result
    assert len(intervals) > 2 and intervals[0][0] == 0 and intervals[-1][1] == len(pseudo)
    assert all(end == start for (_, end), (start, _) in zip(intervals, intervals[1:]))
    assert len(final) == 1 and all(tag in final[0] for tag in ("HEAD", "MIDDLE", "TAIL"))


def test_stream_batch_reports_prompt_survives_compaction(tmp_path):
    # 回归“提示词构建 → _chat_payload 前置 system → compact_messages”整条链：
    # 旧实现按 budget//2 逐条砍半，~29k 伪代码在预算内也会被截去尾部，
    # 模型随即以“伪代码已被移出上下文”拒答。构建层（动态预留）与压缩层
    # （预算内原样放行）需同时成立，HEAD/TAIL 才都能到达模型。
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    record_file = tmp_path / "extract" / "00001_demo.vi.json"
    record_file.parent.mkdir(parents=True)
    pseudo = "HEAD_MARKER 框图开始\n" + "伪代码行；\n" * 4800 + "TAIL_MARKER 框图结束"
    record_file.write_text(
        json.dumps(
            {"vi_path": r"C:\demo.vi", "ok": True, "pseudo_code": pseudo},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    report = {
        "tool": "inspect_vi_batch",
        "ok": True,
        "succeeded": 1,
        "degraded_files": 0,
        "failed": 0,
        "results": [
            {
                "vi_path": r"C:\demo.vi",
                "ok": True,
                "degraded": False,
                "pseudo_chars": len(pseudo),
                "pseudo_preview": "HEAD_MARKER 框图开始\n…（预览）",
                "record_file": str(record_file),
            }
        ],
        "report_file": str(tmp_path / "batch_inspect_report.json"),
    }
    captured: List[Dict[str, object]] = []
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "完整逻辑说明。", "finish_reason": "stop"}],
            captured,
        ),
    ):
        text = "".join(
            client._stream_batch_reports(
                [report],
                "解析这几个vi，整理代码逻辑",
                threading.Event(),
                None,
            )
        )

    assert "完整逻辑说明" in text
    prepared = compact_messages(
        [{"role": "system", "content": client.settings.system_prompt}, *captured],
        client.settings.max_input_chars,
    )
    prompt = str(
        next(m for m in reversed(prepared) if m.get("role") == "user")["content"]
    )
    assert "当前 VI 完整伪代码" in prompt
    assert "HEAD_MARKER" in prompt
    assert "TAIL_MARKER" in prompt
    assert "中间内容已按上下文预算省略" not in prompt

def test_continuation_bridge_message_bounds_partial_and_drops_reasoning():
    partial = {
        "role": "assistant",
        "content": "分" * 5000 + "TAIL_ANCHOR_END",
        "reasoning_content": "思考" * 4000,
        "finish_reason": "length",
        "truncated": False,
    }

    bridge = _continuation_bridge_message(partial)

    assert bridge["content"].endswith("TAIL_ANCHOR_END")
    assert "衔接提示" in bridge["content"]
    assert len(str(bridge["content"])) <= _CONTINUATION_TAIL_CHARS + 200
    assert "reasoning_content" not in bridge
    assert "finish_reason" not in bridge
    assert "truncated" not in bridge
    # 原消息不被就地改动
    assert len(partial["content"]) == 5000 + len("TAIL_ANCHOR_END")
    assert "reasoning_content" in partial

    # 短输出原样透传，不给衔接提示加噪音
    short = {"role": "assistant", "content": "执行流程前半段。", "finish_reason": "length"}
    assert _continuation_bridge_message(short) == {
        "role": "assistant",
        "content": "执行流程前半段。",
    }

def test_stream_batch_reports_continuation_never_compacts_away_pseudo(tmp_path):
    # 回归线上“VI 1/2 无法从中断处续写”：续写轮曾把整段半截输出全文回传，
    # 多轮累计把整轮推过 max_input_chars，compact_messages 把携带伪代码的
    # 提示词整组换成记忆摘要，模型只能以“伪代码已被移出上下文”拒答。
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    record_file = tmp_path / "extract" / "00001_demo.vi.json"
    record_file.parent.mkdir(parents=True)
    pseudo = "HEAD_MARKER 框图开始\n" + "伪代码行；" * 7000 + "TAIL_MARKER 框图结束"
    record_file.write_text(
        json.dumps(
            {"vi_path": r"C:\demo.vi", "ok": True, "pseudo_code": pseudo},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    report = {
        "tool": "inspect_vi_batch",
        "ok": True,
        "succeeded": 1,
        "degraded_files": 0,
        "failed": 0,
        "results": [
            {
                "vi_path": r"C:\demo.vi",
                "ok": True,
                "degraded": False,
                "pseudo_chars": len(pseudo),
                "pseudo_preview": "HEAD_MARKER 框图开始\n…（预览）",
                "record_file": str(record_file),
            }
        ],
        "report_file": str(tmp_path / "batch_inspect_report.json"),
    }
    long_partial = {
        "role": "assistant",
        "content": "很长的逐段逻辑分析。" * 300 + "停在这里",
        "reasoning_content": "推导" * 3000,
        "finish_reason": "length",
    }
    assistants = [
        dict(long_partial),
        dict(long_partial),
        dict(long_partial),
        {"role": "assistant", "content": "逻辑说明收尾。", "finish_reason": "stop"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ) as fake_turn:
        text = "".join(
            client._stream_batch_reports(
                [report],
                "解析这个 VI，整理代码逻辑",
                threading.Event(),
                None,
            )
        )

    assert "逻辑说明收尾" in text
    assert len(fake_turn.call_args_list) == 4
    final_messages = list(fake_turn.call_args_list[3][0][0])
    # 伪代码提示词整轮保留：续写三轮后 HEAD/TAIL 仍原样在场
    prompt = str(next(m for m in final_messages if m.get("role") == "user")["content"])
    assert "HEAD_MARKER" in prompt
    assert "TAIL_MARKER" in prompt
    # 回传的半截输出全部压成有界衔接消息，思维链不再占用输入预算
    bridged = [
        m
        for m in final_messages
        if m.get("role") == "assistant"
    ]
    assert len(bridged) == 3
    for message in bridged:
        content = str(message["content"])
        assert content.endswith("停在这里")
        assert len(content) <= _CONTINUATION_TAIL_CHARS + 200
        assert "reasoning_content" not in message
    # 整轮仍落在输入预算内：compact_messages 走“预算内原样放行”路径，
    # 不产生记忆摘要，也不中段截断伪代码提示词。
    prepared = compact_messages(
        [{"role": "system", "content": client.settings.system_prompt}, *final_messages],
        client.settings.max_input_chars,
    )
    serialized = sum(len(json.dumps(m, ensure_ascii=False)) for m in prepared)
    assert serialized <= client.settings.max_input_chars
    assert not any(
        str(m.get("content", "")).startswith("对话记忆摘要")
        for m in prepared
    )
    kept_prompt = str(
        next(m for m in prepared if m.get("role") == "user")["content"]
    )
    assert "HEAD_MARKER" in kept_prompt
    assert "TAIL_MARKER" in kept_prompt

def test_agent_stream_continuation_bridges_long_partial():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    assistants = [
        {
            "role": "assistant",
            "content": "逻辑" * 3000 + "停在这里",
            "reasoning_content": "推导" * 2000,
            "finish_reason": "length",
        },
        {"role": "assistant", "content": "续写收尾", "finish_reason": "stop"},
    ]
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(assistants),
    ) as fake_turn:
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "输出完整逻辑"}],
                threading.Event(),
                registry,
            )
        )

    assert "停在这里" in text
    assert "续写收尾" in text
    second_messages = list(fake_turn.call_args_list[1][0][0])
    bridged = [m for m in second_messages if m.get("role") == "assistant"][-1]
    assert str(bridged["content"]).endswith("停在这里")
    assert len(str(bridged["content"])) <= _CONTINUATION_TAIL_CHARS + 200
    assert "reasoning_content" not in bridged

def test_output_budgets_no_longer_compress_vi_explanations():
    import inspect

    src = inspect.getsource(CompatibleChatClient._stream_batch_reports)
    assert "500 个中文字符" not in src
    assert "min(1000," not in src
    assert "min(5000," not in src

    cont_src = inspect.getsource(CompatibleChatClient._continue_after_length)
    assert "2000 个中文字符" not in cont_src
    assert "不要展开完整源码" not in cont_src

def test_agent_stream_reports_auto_closed_labview_dialog_only_at_end():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))

    class DialogRegistry(_FakeToolRegistry):
        @staticmethod
        def dialog_checkpoint():
            return 2

        @staticmethod
        def dialog_notices_since(index):
            assert index == 2
            return ["class=#32770 title=Authentication"]

    registry = DialogRegistry()
    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "任务结果"}],
        ),
    ):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "继续"}],
                threading.Event(),
                registry,
            )
        )

    assert text.index("任务结果") < text.index("已自动关闭")
    assert "Authentication" in text

def test_agent_stream_auto_inspects_explicit_vi_path_before_model_turn():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    captured = []

    with patch.object(
        client,
        "_stream_turn",
        side_effect=_fake_stream_turn(
            [{"role": "assistant", "content": "已读取真实 VI"}],
            captured,
        ),
    ):
        chunks = list(
            client.agent_stream(
                [{"role": "user", "content": r"解析 `D:\LabVIEW Examples\Demo.vi`"}],
                threading.Event(),
                registry,
            )
        )

    assert "".join(chunks) == "已读取真实 VI"
    assert registry.executed == [
        ("inspect_vi", {"vi_path": r"D:\LabVIEW Examples\Demo.vi"})
    ]
    user_message = next(item for item in captured if item.get("role") == "user")
    assert "工具结果" in str(user_message["content"])
    assert '"tool": "inspect_vi"' in str(user_message["content"])

def test_agent_stream_uses_intent_filtered_tool_schemas():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))

    class IntentRegistry(_FakeToolRegistry):
        def available_schemas(self):
            return [
                {
                    "type": "function",
                    "function": {"name": "inspect_vi"},
                }
            ]

    registry = IntentRegistry()
    captured_tools = []

    def stream_turn(_messages, _stop_event, **kwargs):
        captured_tools.extend(kwargs["tools"])

        def generate():
            yield "只解析"
            return {"role": "assistant", "content": "只解析"}

        return generate()

    with patch.object(client, "_stream_turn", side_effect=stream_turn):
        text = "".join(
            client.agent_stream(
                [{"role": "user", "content": "解析这个 VI"}],
                threading.Event(),
                registry,
            )
        )

    assert text == "只解析"
    assert [
        item["function"]["name"] for item in captured_tools
    ] == ["inspect_vi"]

def test_agent_stream_directly_converts_single_vi_without_duplicate_inspection():
    from lv_trans.desktop_client import ProviderRequestError

    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    with patch.object(
        client,
        "_stream_turn",
        side_effect=ProviderRequestError(400, "tools unsupported"),
    ), patch.object(client, "stream") as fallback:
        with pytest.raises(ProviderRequestError):
            list(client.agent_stream(
                [{"role": "user", "content": r"把 `D:\LabVIEW Examples\Demo.vi` 转换为 C"}],
                threading.Event(), registry,
            ))
    fallback.assert_not_called()
    assert registry.executed == [
        (
            "convert_vi",
            {"vi_path": r"D:\LabVIEW Examples\Demo.vi", "target": "c"},
        ),
    ]

def test_agent_stream_reuses_persisted_inspection_for_basename_followup():
    client = CompatibleChatClient(ModelSettings(api_key="session-only"))
    registry = _FakeToolRegistry()
    vi_path = r"D:\LabVIEW Examples\Demo.vi"
    memory = persisted_tool_memory(
        "inspect_vi",
        {
            "tool": "inspect_vi",
            "vi_path": vi_path,
            "ok": True,
            "degraded": False,
            "pseudo_code": "result = input_value + 1",
        },
    )
    captured_tools = []
    captured_messages = []

    def stream_turn(messages, _stop_event, **kwargs):
        captured_messages.extend(messages)
        captured_tools.extend(kwargs["tools"])

        def generate():
            yield "复用已有解析"
            return {"role": "assistant", "content": "复用已有解析"}

        return generate()

    with patch.object(client, "_stream_turn", side_effect=stream_turn):
        text = "".join(
            client.agent_stream(
                [
                    {"role": "user", "content": "解析 `{}`".format(vi_path)},
                    memory,
                    {"role": "assistant", "content": "已解析"},
                    {"role": "user", "content": "继续解释 Demo.vi"},
                ],
                threading.Event(),
                registry,
            )
        )

    assert text == "复用已有解析"
    assert registry.executed == []
    assert captured_tools == []
    assert any(
        "本地工具记忆" in str(message.get("content", ""))
        for message in captured_messages
    )
    latest = next(
        message
        for message in reversed(captured_messages)
        if message.get("role") == "user"
    )
    assert "无需再次调用 inspect_vi" in str(latest["content"])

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
